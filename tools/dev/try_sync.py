"""Tries bank syncing in the running app: an empty database, a made-up SimpleFIN bridge, one situation after another.

    uv run --locked --project tools python tools/dev/try_sync.py [SITUATION...] [--checkout DIR]

Starts its own PostgreSQL and Redis containers and the API on free ports, connects the bridge's two banks in a new
workspace per situation, changes what the bridge answers, syncs and prints what the app then says. Everything it
started is stopped at the end. `--checkout` runs the backend of another worktree, such as the commit before a fix.
To try a change, add its situation to SITUATIONS. The scheduler, the worker and the frontend are not started.

Exit 0: every answer as expected, or wrong in the way its `known` issue says. 1: another answer. 2: the app did not run.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NoReturn, cast, override

ROOT = Path(__file__).resolve().parents[2]
CONTOSO, NORTHWIND = "Contoso Credit Union", "Northwind Bank"
CHECKING, CARD = "Everyday Checking", "Travel Card"
LOGINS = {CONTOSO: "MBR-1", NORTHWIND: "MBR-2"}
ACCOUNTS = {"acc-contoso": (CHECKING, CONTOSO), "acc-northwind": (CARD, NORTHWIND)}
START_SECONDS = 60
ENDINGS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@dataclass(frozen=True)
class Situation:
    """What the bridge does once both banks are connected, and what the app should then say."""

    about: str
    expect: Mapping[str, object]
    wants_sign_in: tuple[str, ...] = ()
    failing: tuple[str, ...] = ()
    allowlist: bool = False
    known: str = ""


# Contoso's balance rises from 100 to 120 after the connect, so 120 means that the sync kept the new data.
FRESH = {CHECKING: 120.0, CARD: 100.0}
SIGN_IN = {
    "sync": 200,
    "card": "error",
    "reason": "reauthorize_at_provider",
    "names": [NORTHWIND],
    "balances": FRESH,
}
SITUATIONS = {
    "fine": Situation(
        "both banks answer",
        {"sync": 200, "card": "active", "reason": None, "names": [], "balances": FRESH},
    ),
    "sign-in": Situation(
        f"{NORTHWIND} wants a new sign-in",
        SIGN_IN,
        wants_sign_in=(NORTHWIND,),
    ),
    "sign-in-allowlist": Situation(
        f"{NORTHWIND} wants a new sign-in, and the connection has an account allowlist",
        SIGN_IN,
        wants_sign_in=(NORTHWIND,),
        allowlist=True,
    ),
    "read-fails": Situation(
        f"the read of {NORTHWIND}'s account answers 500",
        {"sync": 200, "balances": FRESH},
        failing=("acc-northwind",),
        known="issue 287",
    ),
}


class Bridge(ThreadingHTTPServer):
    """Answers in the shape of the real bridge.

    A login is `MX-MBR-2` beside the accounts and `MBR-2` in the error list, and a read of one account carries only its
    own login's error. Both are the real bridge's ways: the first hid a fault once, so keep them.
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), BridgeRequest)
        self.situation = Situation("", {})
        self.contoso_balance = "100.00"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def listing(self, wanted: list[str]) -> dict[str, object]:
        now = int(time.time())
        three_days_ago = now - 3 * 86400
        shown = {key: value for key, value in ACCOUNTS.items() if not wanted or key in wanted}
        return {
            "errlist": [
                {
                    "code": "con.auth",
                    "conn_id": LOGINS[bank],
                    "msg": f"Connection to {bank} may need attention. Auth required",
                }
                for bank in self.situation.wants_sign_in
                if any(bank == of for _, of in shown.values())
            ],
            "connections": [{"conn_id": f"MX-{login}", "name": bank} for bank, login in LOGINS.items()],
            "accounts": [
                {
                    "id": key,
                    "name": name,
                    "conn_id": f"MX-{LOGINS[bank]}",
                    "currency": "USD",
                    "balance": self.contoso_balance if bank == CONTOSO else "100.00",
                    "balance-date": now,
                    "transactions": [
                        {
                            "id": f"t-{key}",
                            "amount": "-20.00",
                            "description": "Corner Cafe",
                            "transacted_at": three_days_ago,
                            "posted": three_days_ago,
                            "pending": False,
                        },
                    ],
                }
                for key, (name, bank) in shown.items()
            ],
        }


class BridgeRequest(BaseHTTPRequestHandler):
    @property
    def bridge(self) -> Bridge:
        return cast("Bridge", self.server)

    def answer(self, status: int, body: str = "") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        self.answer(200, self.bridge.url.replace("://", "://u:p@") + "/simplefin")

    def do_GET(self) -> None:
        wanted = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("account", [])
        if set(wanted) & set(self.bridge.situation.failing):
            self.answer(500)
        else:
            self.answer(200, json.dumps(self.bridge.listing(wanted)))

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class App:
    """The API, as the one signed-in user."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.headers: dict[str, str] = {}

    def ask(self, method: str, path: str, body: object = None, *, form: bool = False) -> tuple[int, Any]:
        data = None
        headers = dict(self.headers)
        if isinstance(body, dict) and form:
            data = urllib.parse.urlencode(body).encode()
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data, headers, method=method)  # noqa: S310 -- our own http URL
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:  # noqa: S310 -- our own http URL
                return reply.status, json.loads(reply.read() or b"null")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode(errors="replace")

    def must(self, method: str, path: str, body: object = None, *, form: bool = False) -> Any:  # noqa: ANN401 -- JSON, as the route gives it
        status, answer = self.ask(method, path, body, form=form)
        if status >= 400:
            stop(f"{method} {path} answered {status}: {answer}")
        return answer

    def sign_up(self) -> None:
        email, password = "sam@example.com", "Made-up-pass-1234!"
        self.must("POST", "/api/auth/register", {"email": email, "password": password})
        token = self.must("POST", "/api/auth/login", {"username": email, "password": password}, form=True)
        self.headers["Authorization"] = f"Bearer {token['access_token']}"

    def enter_new_workspace(self, name: str) -> None:
        self.headers.pop("X-Workspace-Id", None)
        workspace = self.must("POST", "/api/workspaces", {"name": name, "self_membership": True})
        self.headers["X-Workspace-Id"] = workspace["id"]


def end(number: int, _frame: object) -> NoReturn:
    """Leave as an exit, so that what was started is stopped. `uv run` passes a signal on, so it can come twice."""
    for each in ENDINGS:
        signal.signal(each, signal.SIG_IGN)
    sys.exit(128 + number)


def stop(why: str) -> NoReturn:
    print(why, file=sys.stderr)
    sys.exit(2)


def attempt(app: App, bridge: Bridge, name: str, situation: Situation) -> dict[str, object]:
    """Connect while all is well, let the situation begin, sync once."""
    bridge.situation, bridge.contoso_balance = Situation("", {}), "100.00"
    app.enter_new_workspace(name)
    connect: dict[str, object] = {
        "provider": "simplefin",
        "code": base64.b64encode(f"{bridge.url}/claim".encode()).decode(),
    }
    if situation.allowlist:
        connect["account_allowlist"] = list(ACCOUNTS)
    connection = app.must("POST", "/api/connections/oauth/callback", connect)

    bridge.situation, bridge.contoso_balance = situation, "120.00"
    status, answer = app.ask("POST", f"/api/connections/{connection['id']}/sync")
    if status >= 400:
        print(f"  sync answered {status}: {answer}")
    card = next(item for item in app.must("GET", "/api/connections") if item["id"] == connection["id"])
    failure = card["last_sync_failure"] or {}
    return {
        "sync": status,
        "card": card["status"],
        "reason": failure.get("code"),
        "names": failure.get("names", []),
        "balances": {item["name"]: item["current_balance"] for item in app.must("GET", "/api/accounts")},
    }


def run(app: App, bridge: Bridge, name: str, situation: Situation) -> bool:
    print(f"\n{name}: {situation.about}")
    began = time.monotonic()
    answer = attempt(app, bridge, name, situation)
    took = time.monotonic() - began
    for key, value in answer.items():
        right = situation.expect.get(key, value)
        print(f"  {key:9}{json.dumps(value)}" + ("" if value == right else f"   expected {json.dumps(right)}"))
    wrong = any(answer[key] != right for key, right in situation.expect.items())
    if not wrong:
        verdict = (
            f"as expected; {situation.known} looks fixed, so drop its `known`" if situation.known else "as expected"
        )
    else:
        verdict = f"KNOWN FAULT, {situation.known}" if situation.known else "NOT AS EXPECTED"
    print(f"  {verdict} ({took:.1f} s)")
    return not wrong or bool(situation.known)


def wait_until(ready: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + START_SECONDS
    while not ready():
        if time.monotonic() > deadline:
            stop(f"{what} did not start within {START_SECONDS} s")
        time.sleep(0.1)


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)  # noqa: S607 -- docker from PATH


@contextmanager
def container(name: str, port: int, *args: str) -> Generator[str]:
    """A container of our own, gone with its data at the end; yields the address of its port on this machine."""
    try:
        started = docker("run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1::{port}", *args)
        if started.returncode:
            stop(f"docker could not start {name}: {started.stderr.strip()}")
        yield docker("port", name, str(port)).stdout.strip()
    finally:
        docker("rm", "-f", "-v", name)


@contextmanager
def api(backend: Path, env: dict[str, str], log: Path) -> Generator[App]:
    """The checkout's API on a free port, its database migrated first."""
    python = backend / ".venv/bin/python"
    with log.open("w", encoding="utf-8") as out:
        for step in (["uv", "sync", "--locked"], [str(python), "-m", "alembic", "upgrade", "head"]):
            if subprocess.run(step, cwd=backend, env=env, stdout=out, stderr=out, check=False).returncode:
                stop(f"`{' '.join(step)}` failed in {backend}; see {log}")
        # Port 0 lets the system pick; uvicorn then says which one it got.
        server = subprocess.Popen(
            [str(python), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0"],
            cwd=backend,
            env=env,
            stdout=out,
            stderr=out,
        )
        try:
            told = "Uvicorn running on "

            def listening() -> bool:
                if server.poll() is not None:
                    stop(f"the API ended while starting; see {log}")
                return told in log.read_text(encoding="utf-8")

            wait_until(listening, f"the API (see {log})")
            yield App(log.read_text(encoding="utf-8").split(told, 1)[1].split()[0])
        finally:
            server.kill()
            server.wait()


@contextmanager
def running(checkout: Path, log: Path) -> Generator[App]:
    ours = f"try-sync-{os.getpid()}"
    password = "made-up"  # noqa: S105 -- the throwaway database's
    postgres = ("--tmpfs", "/var/lib/postgresql", "-e", f"POSTGRES_PASSWORD={password}", "pgvector/pgvector:pg18")
    with (
        container(f"{ours}-db", 5432, *postgres) as database,
        container(f"{ours}-redis", 6379, "redis:8-alpine") as redis,
    ):
        # Over TCP: the image first runs a passing server that answers on the socket only.
        ready = ("exec", f"{ours}-db", "pg_isready", "-q", "-h", "127.0.0.1")
        wait_until(lambda: docker(*ready).returncode == 0, "PostgreSQL")
        # Nothing else of this shell's reaches the app: a DATABASE_URL or a real provider's key may be among it.
        env = {key: value for key, value in os.environ.items() if key in {"PATH", "HOME", "UV_CACHE_DIR"}}
        env |= {
            "DATABASE_URL": f"postgresql+asyncpg://postgres:{password}@{database}/postgres",
            "REDIS_URL": f"redis://{redis}/0",
            "SECRET_KEY": "made-up-for-this-run-and-no-other",
            "SIMPLEFIN_ENABLED": "true",
            "STORAGE_LOCAL_PATH": str(log.parent / "attachments"),
        }
        with api(checkout / "backend", env, log) as app:
            yield app


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Tries bank syncing in the running app with a made-up SimpleFIN bridge."
    )
    parser.add_argument("situations", nargs="*", metavar="SITUATION", help=f"default all: {', '.join(SITUATIONS)}")
    parser.add_argument("--checkout", type=Path, default=ROOT, help="run this worktree's backend instead")
    args = parser.parse_args()
    if unknown := set(args.situations) - set(SITUATIONS):
        parser.error(f"no situation {', '.join(sorted(unknown))}; there are {', '.join(SITUATIONS)}")
    checkout: Path = args.checkout.resolve()
    # The app reads a .env by itself, and the checkout that deploys holds the live one, with real keys.
    if real := [path for path in (checkout / ".env", checkout / "backend/.env") if path.exists()]:
        stop(f"{real[0]} would reach the app; run this in a worktree without one")

    for number in ENDINGS:
        signal.signal(number, end)
    log = Path(tempfile.mkdtemp(prefix="try-sync-")) / "app.log"
    bridge = Bridge()
    threading.Thread(target=bridge.serve_forever, daemon=True).start()
    began = time.monotonic()
    with running(checkout, log) as app:
        app.sign_up()
        print(f"The app runs {checkout} after {time.monotonic() - began:.1f} s; its log: {log}")
        names = args.situations or list(SITUATIONS)
        good = [run(app, bridge, name, SITUATIONS[name]) for name in names]
    print(f"\nStopped after {time.monotonic() - began:.1f} s.")
    return 0 if all(good) else 1


if __name__ == "__main__":
    sys.exit(main())
