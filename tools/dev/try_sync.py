"""Tries bank syncing in the running app: an empty database, a made-up SimpleFIN bridge, one situation after another.

    uv run --locked --project tools python tools/dev/try_sync.py [SITUATION...] [--checkout DIR]

Starts its own PostgreSQL and Redis containers and the API on free ports, connects the bridge's two banks in a new
workspace per situation, changes what the bridge answers, syncs and prints what the app then says. Everything it
started ends with it. `--checkout` runs the backend of another worktree, such as the commit before a fix.
To try a change, add its situation to SITUATIONS; a new kind of fault is a new field of Situation that the bridge acts on.
The scheduler, the worker and the frontend are not started.

Exit 0: every answer as expected, or exactly the fault of an open issue. 1: another answer. 2: no answer, because the
app did not start or a step other than the sync failed.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import shutil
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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NoReturn, cast, override

ROOT = Path(__file__).resolve().parents[2]
CONTOSO, NORTHWIND = "Contoso Credit Union", "Northwind Bank"
CHECKING, CARD = "Everyday Checking", "Travel Card"
LOGINS = {CONTOSO: "MBR-1", NORTHWIND: "MBR-2"}
ACCOUNTS = {"acc-contoso": (CHECKING, CONTOSO), "acc-northwind": (CARD, NORTHWIND)}
# How long an install or migration, a start, and a Docker command or an ending may take before the run gives up.
STEP_SECONDS, START_SECONDS, ANSWER_SECONDS = 300, 60, 15
BRIDGE_LOGIN = "made-up:login"
DAY = 86400


@dataclass(frozen=True)
class Situation:
    """What the bridge does once both banks are connected, and what the app should then say."""

    about: str
    expect: Mapping[str, object]
    # Both name banks of LOGINS: the sign-in it wants, and the reads of its accounts that answer 500.
    wants_sign_in: tuple[str, ...] = ()
    failing: tuple[str, ...] = ()
    # How many requests the bridge first answers with "not ready yet", and whether it is in maintenance.
    not_ready: int = 0
    maintenance: bool = False
    allowlist: bool = False
    # An open issue, and the whole wrong answer it is about: any other wrong answer is a new fault.
    issue: str = ""
    fault: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if unknown := {*self.wants_sign_in, *self.failing} - set(LOGINS):
            raise ValueError(f"no bank {', '.join(sorted(unknown))}; there are {', '.join(LOGINS)}")


NOTHING_YET = Situation("both banks answer, and Contoso has no new purchase", {})
# Contoso reports a purchase after the connect, so the old balance and rows mean that the sync kept nothing new.
# `read` lists the accounts this sync counts as read in full: the next one starts from there.
CAFE, BOOKSHOP = "-20.00 Corner Cafe, 3 d ago", "-20.00 Bookshop, 1 d ago"
OLD = {
    "balances": {CHECKING: 100.0, CARD: 100.0},
    "rows": {CHECKING: [CAFE], CARD: [CAFE]},
}
NEW = {
    "balances": {CHECKING: 80.0, CARD: 100.0},
    "rows": {CHECKING: [BOOKSHOP, CAFE], CARD: [CAFE]},
}
SIGN_IN = {
    "sync": 200,
    "status": "error",
    "reason": "reauthorize_at_provider",
    "detail": "action_required",
    "names": [NORTHWIND],
    "read": [CHECKING],
    **NEW,
}
FINE: Mapping[str, object] = {
    "sync": 200,
    "status": "active",
    "reason": None,
    "detail": None,
    "names": [],
    "read": [CHECKING, CARD],
    **NEW,
}
UNAVAILABLE: Mapping[str, object] = {
    "sync": 502,
    "status": "sync_error",
    "reason": "provider_unavailable",
    "names": [],
    "read": [],
    **OLD,
}
SITUATIONS = {
    "fine": Situation("both banks answer", FINE),
    "not-ready": Situation("the bridge is not ready twice, then answers", FINE, not_ready=2),
    "outage": Situation("the bridge stays not ready", {**UNAVAILABLE, "detail": "not_ready"}, not_ready=1000),
    "maintenance": Situation(
        "the bridge is in maintenance", {**UNAVAILABLE, "detail": "maintenance"}, maintenance=True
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
        # The issue leaves open which `reason` and `detail` are right, so its fix adds them here.
        {"sync": 200, "status": "sync_error", "names": [CARD], "read": [CHECKING], **NEW},
        failing=(NORTHWIND,),
        issue="issue 287",
        fault={
            "sync": 500,
            "status": "sync_error",
            "reason": "provider_error",
            "detail": "HTTP 500",
            "names": [],
            "read": [],
            **OLD,
        },
    ),
}


class Bridge(ThreadingHTTPServer):
    """Answers in the shape of the real bridge.

    A login is `MX-MBR-2` beside the accounts and `MBR-2` in the error list, and a read of one account carries only its
    own login's error. Both are the real bridge's ways: the first hid a fault once, so keep them.
    """

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), BridgeRequest)
        self.claimed: set[str] = set()
        self.situation = NOTHING_YET
        # The requests for data since the situation began.
        self.asked = 0

    def begin(self, situation: Situation) -> None:
        self.situation, self.asked = situation, 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def rows(self, account: str, since: int, until: int) -> list[dict[str, object]]:
        now = int(time.time())
        rows = [("1", "Corner Cafe", now - 3 * DAY)]
        if self.situation is not NOTHING_YET and ACCOUNTS[account][1] == CONTOSO:
            rows.append(("2", "Bookshop", now - DAY))
        return [
            {
                "id": f"t-{account}-{number}",
                "amount": "-20.00",
                "description": description,
                "transacted_at": posted,
                "posted": posted,
                "pending": False,
            }
            for number, description, posted in rows
            if since <= posted < until
        ]

    def listing(self, query: Mapping[str, list[str]]) -> dict[str, object]:
        now = int(time.time())
        wanted = query.get("account", [])
        since, until = int(query.get("start-date", ["0"])[0]), int(query.get("end-date", [str(now + DAY)])[0])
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
                    "balance": "80.00" if self.situation is not NOTHING_YET and bank == CONTOSO else "100.00",
                    "balance-date": now - 20 * DAY if bank in self.situation.wants_sign_in else now,
                    "transactions": self.rows(key, since, until),
                }
                for key, (name, bank) in shown.items()
            ],
        }


class BridgeRequest(BaseHTTPRequestHandler):
    @property
    def bridge(self) -> Bridge:
        return cast("Bridge", self.server)

    def answer(self, status: int, body: str = "", location: str = "") -> None:
        data = body.encode()
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def too_early(self) -> bool:
        self.bridge.asked += 1
        return self.bridge.asked <= self.bridge.situation.not_ready

    def do_POST(self) -> None:
        if self.path in self.bridge.claimed:
            self.answer(403)
            return
        self.bridge.claimed.add(self.path)
        self.answer(200, self.bridge.url.replace("://", f"://{BRIDGE_LOGIN}@") + "/simplefin")

    def do_GET(self) -> None:
        asked = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(asked.query)
        if self.headers["Authorization"] != "Basic " + base64.b64encode(BRIDGE_LOGIN.encode()).decode():
            self.answer(403)
        elif asked.path != "/simplefin/accounts":
            self.answer(404)
        elif self.bridge.situation.maintenance:
            self.answer(303, location=f"{self.bridge.url}/maintenance")
        elif self.too_early():
            self.answer(307, json.dumps({"x-api-message": ["Response not ready yet."]}), location=self.path)
        elif any(ACCOUNTS[key][1] in self.bridge.situation.failing for key in query.get("account", [])):
            self.answer(500)
        else:
            self.answer(200, json.dumps(self.bridge.listing(query)))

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
        except OSError as error:
            stop(f"{method} {path} got no answer: {error}")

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


def stop(why: str) -> NoReturn:
    print(why, file=sys.stderr)
    sys.exit(2)


def attempt(app: App, bridge: Bridge, name: str, situation: Situation) -> dict[str, object]:
    """Connect while all is well, let the situation begin, sync once."""
    bridge.begin(NOTHING_YET)
    app.enter_new_workspace(name)
    connect: dict[str, object] = {
        "provider": "simplefin",
        "code": base64.b64encode(f"{bridge.url}/claim/{secrets.token_hex(8)}".encode()).decode(),
    }
    if situation.allowlist:
        connect["account_allowlist"] = list(ACCOUNTS)
    connection_id = app.must("POST", "/api/connections/oauth/callback", connect)["id"]
    before = read_until(app, connection_id)

    bridge.begin(situation)
    status, answer = app.ask("POST", f"/api/connections/{connection_id}/sync")
    if status >= 400:
        print(f"  sync answered {status}: {answer}")
    connection = the_connection(app, connection_id)
    failure = connection["last_sync_failure"] or {}
    accounts = {item["id"]: item for item in app.must("GET", "/api/accounts")}
    rows: dict[str, list[str]] = {item["name"]: [] for item in accounts.values()}
    for row in app.must("GET", "/api/transactions?limit=500")["items"]:
        rows[accounts[row["account_id"]]["name"]].append(told(row))
    return {
        "sync": status,
        "status": connection["status"],
        "reason": failure.get("code"),
        "detail": failure.get("detail"),
        "names": failure.get("names", []),
        "read": sorted(
            accounts[key]["name"] for key, at in read_until(app, connection_id).items() if at and at != before.get(key)
        ),
        "balances": {item["name"]: item["current_balance"] for item in accounts.values()},
        "rows": {name: sorted(found) for name, found in rows.items()},
    }


def the_connection(app: App, connection_id: str) -> dict[str, Any]:
    return next(item for item in app.must("GET", "/api/connections") if item["id"] == connection_id)


def read_until(app: App, connection_id: str) -> dict[str, str | None]:
    """The checkpoint of each account: up to when the app takes its bank data as complete."""
    return {link["account_id"]: link["last_synced_at"] for link in the_connection(app, connection_id)["account_links"]}


def told(row: Mapping[str, Any]) -> str:
    sign = "-" if row["type"] == "debit" else "+"
    days = (datetime.now(UTC).date() - date.fromisoformat(row["date"])).days
    return f"{sign}{row['amount']} {row['description']}, {days} d ago"


def judge(situation: Situation, answer: Mapping[str, object]) -> tuple[bool, str]:
    if all(answer[key] == right for key, right in situation.expect.items()):
        return True, "as expected" + (f"; {situation.issue} looks fixed, so drop it here" if situation.issue else "")
    if situation.issue and answer == situation.fault:
        return True, f"KNOWN FAULT, {situation.issue}"
    return False, "NOT AS EXPECTED"


def run(app: App, bridge: Bridge, name: str, situation: Situation) -> bool:
    print(f"\n{name}: {situation.about}")
    began = time.monotonic()
    answer = attempt(app, bridge, name, situation)
    took = time.monotonic() - began
    for key, value in answer.items():
        right = situation.expect.get(key, value)
        print(f"  {key:9}{json.dumps(value)}" + ("" if value == right else f"   expected {json.dumps(right)}"))
    good, verdict = judge(situation, answer)
    print(f"  {verdict} ({took:.1f} s)", flush=True)
    return good


@contextmanager
def child(
    *command: str, log: Path, cwd: Path = ROOT, env: Mapping[str, str] | None = None
) -> Generator[subprocess.Popen[bytes]]:
    """Run a command that ends at the end of its input: when this program is done with it, or dies in any way at all."""
    with (
        log.open("a", encoding="utf-8") as out,
        # A session of its own, so that a Ctrl-C reaches this program alone, and the child only through the pipe.
        subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=out, stderr=out, cwd=cwd, env=env, start_new_session=True
        ) as process,
    ):
        try:
            yield process
        finally:
            try:
                process.communicate(timeout=ANSWER_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                print(f"`{' '.join(command[:6])}` did not end by itself; look for what it left", file=sys.stderr)


def wait_until(ready: Callable[[], str], process: subprocess.Popen[bytes], what: str, log: Path) -> str:
    deadline = time.monotonic() + START_SECONDS
    while not (found := ready()):
        if process.poll() is not None or time.monotonic() > deadline:
            stop(f"{what} did not start; see {log}")
        time.sleep(0.1)
    return found


def docker(*args: str) -> str:
    """What the command says, or nothing when it fails or a stuck Docker leaves it without an answer."""
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False, timeout=ANSWER_SECONDS)  # noqa: S607 -- docker from PATH
    except subprocess.TimeoutExpired:
        return ""
    return "" if done.returncode else done.stdout.strip()


@contextmanager
def container(name: str, port: int, server: str, *args: str, ready: tuple[str, ...], log: Path) -> Generator[str]:
    """A container of our own, gone with its data at the end; yields the address of its port on this machine."""
    inside = ("sh", "-c", 'docker-entrypoint.sh "$0" & cat', server)
    command = ("docker", "run", "-i", "--rm", "--name", name, "-p", f"127.0.0.1::{port}", *args, *inside)
    with child(*command, log=log) as process:
        wait_until(lambda: docker("exec", name, *ready), process, name, log)
        yield wait_until(lambda: docker("port", name, str(port)), process, name, log)


@contextmanager
def api(backend: Path, env: dict[str, str], log: Path) -> Generator[App]:
    """The checkout's API on a free port, its database migrated first."""
    python = str(backend / ".venv/bin/python")
    for step in (["uv", "sync", "--locked"], [python, "-m", "alembic", "upgrade", "head"]):
        try:
            with log.open("a", encoding="utf-8") as out:
                subprocess.run(step, cwd=backend, env=env, stdout=out, stderr=out, check=True, timeout=STEP_SECONDS)
        except subprocess.SubprocessError as error:
            stop(f"{error}; see {log}")
    # The API takes the shell's place, and what waits for the end of the input ends it.
    until_input_ends = 'exec 3<&0; (cat <&3; kill -9 $$) & exec "$0" "$@" </dev/null'
    # Port 0 lets the system pick; uvicorn then says which one it got.
    serve = (python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "0")
    with child("/bin/sh", "-c", until_input_ends, *serve, log=log, cwd=backend, env=env) as process:
        before_it = "Uvicorn running on "

        def address() -> str:
            _, _, after = log.read_text(encoding="utf-8").partition(before_it)
            return after.split()[0] if after else ""

        yield App(wait_until(address, process, "the API", log))


@contextmanager
def running(checkout: Path, log: Path) -> Generator[App]:
    ours = f"try-sync-{os.getpid()}"
    password = "made-up"  # noqa: S105 -- the throwaway database's
    settings = ("--tmpfs", "/var/lib/postgresql", "-e", f"POSTGRES_PASSWORD={password}", "pgvector/pgvector:pg18")
    # Over TCP: the image first runs a passing server that answers on the socket only.
    ready = ("pg_isready", "-h", "127.0.0.1")
    with (
        container(f"{ours}-db", 5432, "postgres", *settings, ready=ready, log=log) as database,
        container(
            f"{ours}-redis", 6379, "redis-server", "redis:8-alpine", ready=("redis-cli", "ping"), log=log
        ) as redis,
    ):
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
    if not shutil.which("docker"):
        stop("docker is not on PATH")
    if not (checkout / "backend").is_dir():
        stop(f"{checkout} has no backend/")
    # The app reads this file by itself, and it may hold a real provider's key.
    if (checkout / "backend/.env").exists():
        stop(f"{checkout}/backend/.env would reach the app; run this in a worktree without one")

    log = Path(tempfile.mkdtemp(prefix="try-sync-")) / "app.log"
    bridge = Bridge()
    threading.Thread(target=bridge.serve_forever, daemon=True).start()
    began = time.monotonic()
    with running(checkout, log) as app:
        app.sign_up()
        print(f"The app runs {checkout} after {time.monotonic() - began:.1f} s; its log: {log}", flush=True)
        names = args.situations or list(SITUATIONS)
        good = [run(app, bridge, name, SITUATIONS[name]) for name in names]
    print(f"\nStopped after {time.monotonic() - began:.1f} s.")
    return 0 if all(good) else 1


if __name__ == "__main__":
    sys.exit(main())
