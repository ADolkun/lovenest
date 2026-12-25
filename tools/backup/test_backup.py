"""Nightly backup checks on a scratch folder, with a fake `docker` and `osascript`.

Run with `python3 -I tools/backup/test_backup.py`. No Docker daemon, real backup folder or
notification is reached.
"""

from __future__ import annotations

import datetime as dt
import gzip
import os
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from typing import override

SCRIPT = Path(__file__).resolve().with_name("backup.sh")
BASH = "/bin/bash"
FOOTER = "--\n-- PostgreSQL database dump complete\n--\n\n\\unrestrict abc123\n\n"
DUMP = f"CREATE TABLE t (id int);\n{FOOTER}"
EXTRAS = (
    ".env",
    "app.py",
    "tax_engine.py",
    "index.html",
    "Dockerfile",
    "docker-compose.extras.yml",
    "requirements.txt",
)

# Each call takes the first line of `plan`; the last line stays for every later call.
FAKE_DOCKER = """#!/bin/sh
echo "$*" >>"$FAKE/docker.calls"
case "$*" in
  *" backend tar "*)
    mode=$(head -n 1 "$FAKE/files-plan")
    if [ "$(wc -l <"$FAKE/files-plan")" -gt 1 ]; then
      tail -n +2 "$FAKE/files-plan" >"$FAKE/files-plan.next" && mv "$FAKE/files-plan.next" "$FAKE/files-plan"
    fi
    # As GNU tar writes it: macOS tar would pad its own gzip output with zeros.
    pack() { tar cf - -C "$FAKE/data" attachments agent_knowledge | gzip; }
    case $mode in
      ok) cat >>"$FAKE/docker.stdin"; pack ;;
      cut) pack | head -c 40 ;;
      broken) pack; exit 1 ;;
      silent) ;;
      hang) exec sleep 300 ;;
      named) echo 'tar: attachments/ws/invented-name.pdf: Cannot open: Permission denied' >&2; pack; exit 2 ;;
      *) echo 'service "backend" is not running' >&2; exit 1 ;;
    esac
    exit
    ;;
esac
mode=$(head -n 1 "$FAKE/plan")
if [ "$(wc -l <"$FAKE/plan")" -gt 1 ]; then
  tail -n +2 "$FAKE/plan" >"$FAKE/plan.next" && mv "$FAKE/plan.next" "$FAKE/plan"
fi
case $mode in
  ok) cat >>"$FAKE/docker.stdin"; cat "$FAKE/dump.sql" ;;
  cut) echo 'CREATE TABLE t (id int);' ;;
  broken) echo 'CREATE TABLE t (id int);'; cat "$FAKE/dump.sql"; exit 1 ;;
  hang) echo 'CREATE TABLE t (id int);'; exec sleep 300 ;;
  *) echo 'service "db" is not running' >&2; exit 1 ;;
esac
"""
FAKE_OSASCRIPT = """#!/bin/sh
echo "$*" >>"$FAKE/notifications"
"""


def clock(minutes_ahead: int) -> str:
    return (dt.datetime.now().astimezone() + dt.timedelta(minutes=minutes_ahead)).strftime("%H:%M")


class BackupTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.fake = root / "fake"
        self.app = root / "app"
        self.extras = root / "extras"
        self.backups = root / "backups"
        for folder in (self.fake / "bin", self.app / "secrets", self.extras):
            folder.mkdir(parents=True)
        for name, body in (("docker", FAKE_DOCKER), ("osascript", FAKE_OSASCRIPT)):
            tool = self.fake / "bin" / name
            tool.write_text(body)
            tool.chmod(0o755)
        (self.fake / "dump.sql").write_text(DUMP)
        for folder in ("attachments/ws", "agent_knowledge"):
            (self.fake / "data" / folder).mkdir(parents=True)
        (self.fake / "data" / "attachments" / "ws" / "receipt.txt").write_text("invented\n")
        self.files_plan("ok")
        for path in (
            self.app / ".env",
            self.app / "docker-compose.prod.yml",
            self.app / "secrets" / "key",
            *(self.extras / name for name in EXTRAS),
        ):
            path.write_text("invented\n")
        self.plan("ok")

    def plan(self, *modes: str) -> None:
        (self.fake / "plan").write_text("".join(f"{mode}\n" for mode in modes))

    def files_plan(self, *modes: str) -> None:
        (self.fake / "files-plan").write_text("".join(f"{mode}\n" for mode in modes))

    def files(self) -> list[str]:
        return sorted(path.name for path in self.backups.glob("securo-files-*"))

    def env(self, **more: str) -> dict[str, str]:
        return {
            "PATH": f"{self.fake / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.fake),
            "FAKE": str(self.fake),
            "LOVENEST_DIR": str(self.app),
            "LOVENEST_EXTRAS_DIR": str(self.extras),
            "LOVENEST_BACKUP_DIR": str(self.backups),
            "LOVENEST_BACKUP_RETRY_SECONDS": "1",
            "LOVENEST_BACKUP_UNTIL": clock(12 * 60),
            **more,
        }

    def run_backup(self, **more: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(SCRIPT)],
            env=self.env(**more),
            capture_output=True,
            text=True,
            input="typed at a terminal\n",
            timeout=60,
            check=False,
        )

    def start_backup(self, **more: str) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [BASH, str(SCRIPT)],
            env=self.env(**more),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(process.wait)
        self.addCleanup(self.kill, process)
        return process

    @staticmethod
    def kill(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)

    def wait_for(self, path: Path) -> None:
        deadline = time.monotonic() + 20
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f"{path.name} never appeared")
            time.sleep(0.05)

    def dumps(self) -> list[str]:
        return sorted(path.name for path in self.backups.glob("securo-db-*"))

    def log(self) -> list[str]:
        return (self.backups / "backup.log").read_text().splitlines()

    def notifications(self) -> list[str]:
        path = self.fake / "notifications"
        return path.read_text().splitlines() if path.exists() else []

    def seed(self, name: str, text: str = DUMP, *, age_hours: int = 1) -> Path:
        self.backups.mkdir(exist_ok=True)
        path = self.backups / name
        path.write_bytes(gzip.compress(text.encode()))
        then = time.time() - age_hours * 3600
        os.utime(path, (then, then))
        return path

    def run_to_give_up(self) -> subprocess.CompletedProcess[str]:
        """One attempt: the next one would fall after the scheduled time."""
        return self.run_backup(LOVENEST_BACKUP_UNTIL=clock(2), LOVENEST_BACKUP_RETRY_SECONDS="600")

    def test_waits_for_the_database_then_keeps_one_private_dump(self) -> None:
        self.plan("down", "down", "ok")
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, self.log())
        [name] = self.dumps()
        self.assertRegex(name, r"^securo-db-\d{8}-\d{6}\.sql\.gz$")
        self.assertEqual(gzip.decompress((self.backups / name).read_bytes()).decode(), DUMP)
        self.assertIn(" done", self.log()[-1])
        self.assertEqual(stat.S_IMODE(self.backups.stat().st_mode), 0o700)
        for path in self.backups.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
        self.assertEqual(list(self.backups.glob(".*.part")), [])

    def test_uploaded_files_are_archived_right_after_the_dump(self) -> None:
        self.assertEqual(self.run_backup().returncode, 0, self.log())
        [dump] = self.dumps()
        [files] = self.files()
        self.assertEqual(files, dump.replace("securo-db-", "securo-files-").replace(".sql.gz", ".tgz"))
        self.assertEqual(stat.S_IMODE((self.backups / files).stat().st_mode), 0o600)
        with tarfile.open(self.backups / files) as archive:
            self.assertIn("attachments/ws/receipt.txt", archive.getnames())
        calls = (self.fake / "docker.calls").read_text().splitlines()
        self.assertEqual(["pg_dump" in call for call in calls], [True, False])

    def test_no_uploaded_files_is_not_an_error(self) -> None:
        (self.fake / "data" / "attachments" / "ws" / "receipt.txt").unlink()
        (self.fake / "data" / "attachments" / "ws").rmdir()
        self.assertEqual(self.run_backup().returncode, 0, self.log())
        self.assertEqual(len(self.files()), 1)

    def test_waits_a_moment_for_the_backend_without_dumping_again(self) -> None:
        self.files_plan("down", "down", "ok")
        self.assertEqual(self.run_backup().returncode, 0, self.log())
        self.assertEqual((len(self.dumps()), len(self.files())), (1, 1))

    def test_a_failed_files_archive_keeps_the_dump_and_older_archives(self) -> None:
        for mode in ("down", "cut", "broken", "silent"):
            with self.subTest(mode=mode):
                old = [self.seed(f"securo-files-202601{day:02}-023000.tgz").name for day in range(1, 17)]
                self.files_plan(mode)
                for name in self.dumps():
                    (self.backups / name).unlink()
                result = self.run_backup()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ERROR", self.log()[-1])
                self.assertTrue(self.dumps())
                self.assertEqual(self.files(), old)
                self.assertEqual(list(self.backups.glob(".*.part")), [])

    def test_tar_errors_are_logged_without_file_names(self) -> None:
        self.files_plan("named")
        result = self.run_backup()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("invented-name", "\n".join(self.log()) + result.stderr)
        self.assertTrue(any("Permission denied" in line for line in self.log()))

    def test_a_hung_files_call_is_not_repeated(self) -> None:
        self.files_plan("hang")
        self.assertNotEqual(self.run_backup(LOVENEST_BACKUP_DUMP_LIMIT_SECONDS="1").returncode, 0)
        calls = (self.fake / "docker.calls").read_text().splitlines()
        self.assertEqual(sum("backend tar" in call for call in calls), 1)

    def test_old_files_archives_notify_once_a_day(self) -> None:
        archive = self.seed("securo-files-20260101-023000.tgz", age_hours=35)
        with tarfile.open(archive, "w:gz") as packed:
            packed.add(self.fake / "data" / "attachments", "attachments")
        os.utime(archive, (time.time() - 35 * 3600,) * 2)
        self.files_plan("down")
        self.run_backup()
        self.assertEqual(self.notifications(), [])
        os.utime(self.backups / "securo-files-20260101-023000.tgz", (0, 0))
        for _ in range(2):
            self.run_backup()
        [message] = self.notifications()
        self.assertIn("uploaded files", message)

    def test_files_archives_rotate_like_the_others(self) -> None:
        old = [self.seed(f"securo-files-202601{day:02}-023000.tgz").name for day in range(1, 17)]
        self.assertEqual(self.run_backup().returncode, 0, self.log())
        left = self.files()
        self.assertEqual(len(left), 14)
        self.assertEqual(left[:13], old[-13:])

    def test_docker_never_reads_the_callers_input(self) -> None:
        self.assertEqual(self.run_backup().returncode, 0, self.log())
        self.assertEqual((self.fake / "docker.stdin").read_text(), "")

    def freeze_clock(self, time_of_day: str) -> None:
        date = self.fake / "bin" / "date"
        date.write_text(f'#!/bin/sh\n[ "$1" = "+%H %M %S" ] && echo "{time_of_day}" && exit\nexec /bin/date "$@"\n')
        date.chmod(0o755)

    def test_a_run_starting_on_the_scheduled_second_waits_a_whole_day(self) -> None:
        self.freeze_clock("02 30 00")
        self.plan("down", "ok")
        self.assertEqual(self.run_backup(LOVENEST_BACKUP_UNTIL="02:30").returncode, 0, self.log())

    def test_a_hung_last_attempt_ends_before_the_next_night(self) -> None:
        # 65 seconds to go, more than run_backup's own limit of 60.
        self.freeze_clock("02 28 55")
        self.plan("hang")
        result = self.run_backup(LOVENEST_BACKUP_UNTIL="02:30")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR", self.log()[-1])

    def test_a_stamp_that_cannot_be_written_still_notifies_once(self) -> None:
        self.freeze_clock("02 28 55")
        (self.backups / ".notified").mkdir(parents=True)
        self.plan("down")
        self.run_backup(LOVENEST_BACKUP_UNTIL="02:30")
        self.assertGreater(len((self.fake / "docker.calls").read_text().splitlines()), 1)
        self.assertEqual(len(self.notifications()), 1)

    def test_gives_up_before_the_next_night_with_an_error_last(self) -> None:
        self.plan("down")
        result = self.run_to_give_up()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.dumps(), [])
        self.assertIn("ERROR", self.log()[-1])
        self.assertEqual(len(list(self.backups.glob("securo-config-*.tgz"))), 1)

    def test_a_failed_or_cut_dump_leaves_no_file(self) -> None:
        for mode in ("cut", "broken"):
            with self.subTest(mode=mode):
                self.plan(mode)
                result = self.run_to_give_up()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.dumps(), [])
                self.assertEqual(list(self.backups.glob(".*.part")), [])

    def test_a_dump_that_hangs_is_stopped_and_tried_again(self) -> None:
        self.plan("hang", "ok")
        result = self.run_backup(LOVENEST_BACKUP_DUMP_LIMIT_SECONDS="1")
        self.assertEqual(result.returncode, 0, self.log())
        self.assertEqual(len(self.dumps()), 1)

    def test_rotation_counts_only_sound_dumps_and_leaves_other_names(self) -> None:
        sound = [self.seed(f"securo-db-202601{day:02}-023000.sql.gz").name for day in range(1, 17)]
        empty = [self.seed(f"securo-db-202602{day:02}-023000.sql.gz", "").name for day in range(1, 11)]
        others = [
            self.seed(name).name
            for name in (
                "final-20250101T000000Z.dump",
                "switch-20250101.log",
                "pre-change-20250101.sql.gz",
                "securo-db-20250101-000000-pre-orbstack-move.sql.gz",
            )
        ]
        self.assertEqual(self.run_backup().returncode, 0, self.log())
        left = set(self.dumps())
        new = left - set(sound) - set(empty) - set(others)
        self.assertEqual(len(new), 1)
        self.assertEqual(left - new - set(others), set(sound[-13:]) | set(empty))
        for name in others:
            self.assertTrue((self.backups / name).exists(), name)

    def test_the_only_sound_dump_survives_any_number_of_failures(self) -> None:
        good = self.seed("securo-db-20260101-023000.sql.gz", age_hours=500)
        for day in range(1, 21):
            self.seed(f"securo-db-202602{day:02}-023000.sql.gz", "")
        self.plan("down")
        self.run_to_give_up()
        self.assertTrue(good.exists())

    def test_a_second_copy_ends_at_once(self) -> None:
        self.plan("down")
        first = self.start_backup()
        self.wait_for(self.fake / "docker.calls")
        started = time.monotonic()
        second = self.run_backup()
        self.assertLess(time.monotonic() - started, 10)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("another backup is running", second.stderr)
        self.assertIsNone(first.poll())
        self.plan("ok")
        self.assertEqual(first.wait(timeout=30), 0)
        self.assertEqual(self.run_backup().returncode, 0, "the lock stayed held")

    def test_a_stopped_run_logs_an_error_and_leaves_no_part(self) -> None:
        self.plan("down")
        first = self.start_backup(LOVENEST_BACKUP_RETRY_SECONDS="600")
        self.wait_for(self.fake / "docker.calls")
        time.sleep(1)
        first.terminate()
        self.assertNotEqual(first.wait(timeout=20), 0)
        self.assertIn("ERROR", self.log()[-1])
        self.assertEqual(list(self.backups.glob(".*.part")), [])
        self.plan("ok")
        self.assertEqual(self.run_backup().returncode, 0, "the lock stayed held")

    def test_old_backups_notify_once_a_day(self) -> None:
        self.seed("securo-db-20260101-023000.sql.gz", age_hours=37)
        self.seed("securo-db-20260102-023000.sql.gz", "", age_hours=1)
        damaged = self.seed("securo-db-20260103-023000.sql.gz")
        damaged.write_bytes(damaged.read_bytes()[:-4])
        self.plan("down", "down", "down")
        for _ in range(2):
            self.run_to_give_up()
        [message] = self.notifications()
        self.assertIn("display notification", message)
        self.assertIn("36 hours", message)

    def test_no_notification_while_a_dump_is_recent_or_succeeds(self) -> None:
        self.seed("securo-db-20260101-023000.sql.gz", age_hours=35)
        self.plan("down")
        self.run_to_give_up()
        os.utime(self.backups / "securo-db-20260101-023000.sql.gz", (0, 0))
        self.plan("ok")
        self.assertEqual(self.run_backup().returncode, 0)
        self.assertEqual(self.notifications(), [])

    def test_a_missing_file_is_an_error_and_drops_no_older_archive(self) -> None:
        self.backups.mkdir()
        old = [self.backups / f"extras-202601{day:02}-023000.tgz" for day in range(1, 17)]
        for path in old:
            path.write_bytes(b"old")
        (self.extras / "tax_engine.py").unlink()
        result = self.run_backup()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.dumps()), 1)
        self.assertIn("ERROR", self.log()[-1])
        self.assertTrue(any("ERROR" in line and "tax_engine.py" in line for line in self.log()))
        self.assertTrue(all(path.exists() for path in old))
        [new] = set(self.backups.glob("extras-*.tgz")) - set(old)
        with tarfile.open(new) as archive:
            # macOS tar stores extended attributes as `._name` entries.
            names = sorted(name for name in archive.getnames() if not name.startswith("._"))
        self.assertEqual(names, sorted(set(EXTRAS) - {"tax_engine.py"}))


if __name__ == "__main__":
    unittest.main()
