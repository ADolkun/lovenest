"""Hold the lines a branch adds, and with `[old_lines]` the old ones too, to the strict rule sets.

New lines are those the working tree adds since the merge base with the default branch, so uncommitted and untracked
ones count. On the default branch itself they are those origin's copy of it does not have: unpushed commits and
uncommitted lines. Where no remote branch is known, as before a first push, every line is new. With an upstream (a fork), lines the upstream already has are left out, and without `base` the
upstream is the base: every line it lacks stays new.

With `[old_lines]` in .standards.toml old lines are judged too, in every file git lists; in a fork only in files the
upstream does not have. A rule on `may_miss` there, or in rules.toml, still counts on new lines only. Without an
upstream, what the repository's own ruff and pyrefly configuration then switches off is off here too.

Run it with the repository's own Python, which holds ruff, pyrefly and ast-grep-cli:

    uv run --locked python .standards/new_lines.py [--base REF] [--json]

The Python, TypeScript, JavaScript and Rust files looked at are the changed ones, or with `[old_lines]` all of them. Each is
judged by each tool for its kind, left out by a named setting, or makes the run fail. JavaScript, TypeScript and Rust get the
ast-grep rules only.

A new file in JavaScript is a finding too, under the rule `new-javascript`, which only an [[off]] switches off.

Exit 0: nothing found. 1: findings. 2: something could not be checked.
"""

from __future__ import annotations

import argparse
import codecs
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

HERE = Path(__file__).resolve().parent
REPO_CONFIG = ".standards.toml"
PYTHON = (".py", ".pyi")
JAVASCRIPT = (".js", ".jsx", ".mjs", ".cjs")
SCRIPT = (".ts", ".tsx", ".mts", ".cts", *JAVASCRIPT)
RUST = (".rs",)
KNOWN_KEYS = {"base": str, "upstream": str, "off": list, "old_lines": dict}
HUNK = re.compile(rb"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
# ast-grep honours its ignore comments, even for the rule that refuses them; it scans copies with them disarmed.
IGNORE_COMMENT, DISARMED = b"ast-grep-ignore", b"ast-grep~ignore"
# Both tools run without the repository's configuration; of it they get these keys and no other.
RUFF_KEYS = (
    "line-length",
    "target-version",
    "per-file-target-version",
    "src",
    "lint.isort.known-first-party",
    # Without these two a `noqa` for them reads as unused. A module on the second list is also exempt from PLC0415.
    "lint.flake8-tidy-imports.banned-api",
    "lint.flake8-tidy-imports.banned-module-level-imports",
)
PYREFLY_KEYS = (
    "python-version",
    "python-interpreter",
    "python-interpreter-path",
    "site-package-path",
    "search-path",
    "python-platform",
    "python_platform",
)
# Fixed limits, so that ruff's lower defaults do not tighten the strict run.
RUFF_SETTINGS = (
    'lint.pydocstyle.convention="pep257"',
    "lint.mccabe.max-complexity=16",
    "lint.pylint.max-args=10",
    "lint.pylint.max-returns=10",
    "lint.pylint.max-branches=18",
    "lint.pylint.max-statements=80",
    # rules.toml leaves line length off, and a repository may too: its old `noqa: E501` must not read as unused.
    'lint.external=["E501"]',
)
PYREFLY_ERRORS = ("not-required-key-access", "redundant-cast", "unreachable")
# What only the Linux run has of these is left to CI on Linux: that run skips blocks, and its platform's packages
# need not be installed here.
LINUX_LEFT_TO_CI = ("unreachable", "unused-ignore", "missing-import")
JSON_FILES = ("--output-format", "json", "--")
# A repository's copy of this folder, which its hash file checks.
COPY = ".standards/"


class UncheckedError(Exception):
    pass


@dataclass(frozen=True)
class Finding:
    tool: str
    rule: str
    path: str
    line: int
    end: int
    message: str


def names(name: str, tool: str, rule: str) -> bool:
    """Whether `name`, as [[off]] and `may_miss` write it, covers a tool's rule."""
    # A ruff prefix: "D" is D103 and not DOC201.
    return name == rule or (tool == "ruff" and rule.startswith(name) and rule[len(name) :].isdigit())


def bare_id(rule_id: str) -> str:
    """An ast-grep id without the language it is written for."""
    return re.sub(r"-(py|js|rs)$", "", rule_id)


@cache
def glob_matches(path: str, pattern: str) -> bool:
    """`*` and `?` stay inside a folder, `**` crosses folders. pathlib has this only from Python 3.13."""
    parts = re.split(r"(\*\*/|\*\*|\*|\?)", pattern)
    wild = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    return re.fullmatch("".join(wild.get(part, re.escape(part)) for part in parts), path) is not None


@dataclass(frozen=True)
class Off:
    rules: tuple[str, ...]
    paths: tuple[str, ...]

    def covers(self, path: str) -> bool:
        return not self.paths or any(glob_matches(path, pattern) for pattern in self.paths)

    def silences(self, finding: Finding) -> bool:
        return self.covers(finding.path) and any(
            rule == "*" or names(rule, finding.tool, finding.rule) for rule in self.rules
        )


@dataclass(frozen=True)
class Config:
    base: str | None
    upstream: str | None
    off: list[Off]
    # The rules that old lines may miss; None when old lines do not count.
    may_miss: tuple[str, ...] | None

    @property
    def old_only(self) -> tuple[str, ...] | None:
        """What the repository's configuration cannot switch off for new lines; None where it switches off nothing."""
        return None if self.upstream else self.may_miss


def load_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        msg = f"cannot read {path.resolve()}: {error}"
        raise UncheckedError(msg) from error


def read_off(entries: object, source: str) -> list[Off]:
    found: list[Off] = []
    if not isinstance(entries, list):
        msg = f"{source}: `off` is a list of [[off]] tables"
        raise UncheckedError(msg)
    for entry in cast("list[dict[str, object]]", entries):
        rules, paths, reason = entry.get("rules"), entry.get("paths", []), entry.get("reason")
        if set(entry) - {"rules", "paths", "reason"} or not rules or not isinstance(rules, list):
            msg = f"{source}: each [[off]] has `rules`, `reason` and maybe `paths`, not {sorted(entry)}"
            raise UncheckedError(msg)
        if "*" in rules and not paths:
            msg = f'{source}: rules ["*"] without `paths` would switch the whole check off'
            raise UncheckedError(msg)
        if not isinstance(reason, str) or not reason.strip() or not isinstance(paths, list):
            msg = f"{source}: the [[off]] for {rules} needs a `reason`, and `paths` is a list"
            raise UncheckedError(msg)
        found.append(Off(tuple(map(str, cast("list[object]", rules))), tuple(map(str, cast("list[object]", paths)))))
    return found


def read_may_miss(table: dict[str, object], source: str) -> list[str]:
    rules = table.get("may_miss")
    if set(table) != {"may_miss"} or not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
        msg = f"{source}: [old_lines] has one key, `may_miss`, a list of rule names"
        raise UncheckedError(msg)
    return cast("list[str]", rules)


def ast_grep_ids() -> set[str]:
    return {
        bare_id(found)
        for file in (HERE / "rules").glob("*.yml")
        for found in re.findall(r"^id: (\S+)", file.read_text(encoding="utf-8"), re.MULTILINE)
    }


@cache
def ruff_codes() -> tuple[str, ...]:
    done = run([tool("ruff", "ruff"), "rule", "--all", "--output-format", "json"], "ruff")
    rows = cast("list[dict[str, Any]]", read_json(done, "ruff"))
    return tuple(row["code"] for row in rows if row["code"] and "Removed" not in row["status"])


def refuse_unknown(rules: list[str]) -> None:
    """A name that no installed tool can report would stay on `may_miss` for good."""
    problems: list[str] = []
    if repeated := sorted({rule for rule in rules if rules.count(rule) > 1}):
        problems.append(f"`may_miss` names {', '.join(map(repr, repeated))} more than once: name each rule once")
    codes, ids = ruff_codes(), ast_grep_ids()
    once = dict.fromkeys(rules)
    rest = [rule for rule in once if rule not in ids and not any(names(rule, "ruff", code) for code in codes)]
    if rest:
        # pyrefly lists no rules, but refuses a configuration that names one it does not have.
        with tempfile.TemporaryDirectory() as temporary:
            generated, empty = Path(temporary, "pyrefly.toml"), Path(temporary, "empty.py")
            generated.write_text("\n".join(["[errors]", *(f'{json.dumps(rule)} = "error"' for rule in rest)]), "utf-8")
            empty.touch()
            done = run([tool("pyrefly", "pyrefly"), "check", "-c", str(generated), str(empty)], "pyrefly")
        if done.returncode:
            # pyrefly stops at the first name it does not know, and lists all those it does.
            listed = re.search(r"unknown variant `[^`]*`, expected one of (.*)", done.stdout + done.stderr)
            known = set(re.findall(r"`([^`]*)`", listed[1])) if listed else set[str]()
            unknown = ", ".join(repr(rule) for rule in rest if rule not in known)
            why = f"`may_miss` names a rule that no tool knows: {unknown}" if listed else done.stderr.strip()[-2000:]
            problems.append(why)
    if problems:
        msg = f"{REPO_CONFIG}: {'; '.join(problems)}"
        raise UncheckedError(msg)


def load_config(root: Path) -> Config:
    ours = load_toml(HERE / "rules.toml")
    shared = read_off(ours.get("off", []), "rules.toml")
    repo = load_toml(root / REPO_CONFIG) if (root / REPO_CONFIG).exists() else {}
    for key, value in repo.items():
        if key not in KNOWN_KEYS or not isinstance(value, KNOWN_KEYS[key]):
            msg = f"{REPO_CONFIG}: unknown key or wrong type `{key}`; the keys are {', '.join(KNOWN_KEYS)}"
            raise UncheckedError(msg)
    for key in ("base", "upstream"):
        # A local ref such as HEAD would leave nothing new.
        if key in repo and not commit_exists(f"refs/remotes/{repo[key]}"):
            msg = (
                f"{REPO_CONFIG}: `{key}` = {repo[key]!r} is not a remote branch here, such as origin/main. "
                "Fetch it first (actions/checkout: `fetch-depth: 0`)"
            )
            raise UncheckedError(msg)
    off = shared + read_off(repo.get("off", []), REPO_CONFIG)
    may_miss = None
    if "old_lines" in repo:
        asked = read_may_miss(repo["old_lines"], REPO_CONFIG)
        refuse_unknown(asked)
        may_miss = (*read_may_miss(ours.get("old_lines", {}), "rules.toml"), *asked)
    return Config(base=repo.get("base"), upstream=repo.get("upstream"), off=off, may_miss=may_miss)


def git_bytes(*args: str) -> bytes:
    command = ["git", "-c", "core.quotePath=false", *args]
    done = subprocess.run(command, capture_output=True, check=False)
    if done.returncode:
        msg = f"git {' '.join(args)} failed: {done.stderr.decode(errors='replace').strip()}"
        raise UncheckedError(msg)
    return done.stdout


def git_names(*args: str) -> list[str]:
    return [os.fsdecode(part) for part in git_bytes(*args).split(b"\0") if part]


def commit_exists(ref: str) -> bool:
    command = ["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def merge_base(ref: str) -> str:
    # With a merge under way, what it brings in is not this branch's work either.
    heads = ["HEAD", "MERGE_HEAD"] if commit_exists("MERGE_HEAD") else ["HEAD"]
    try:
        return git_bytes("merge-base", ref, *heads).decode().strip()
    except UncheckedError as error:
        shallow = git_bytes("rev-parse", "--is-shallow-repository").strip() == b"true"
        why = "this clone is shallow: fetch the history (actions/checkout: `fetch-depth: 0`)" if shallow else str(error)
        msg = f"no merge base with {ref}: {why}"
        raise UncheckedError(msg) from error


def base_ref(asked: str | None) -> str:
    for ref in [asked] if asked else ["origin/HEAD", "origin/main"]:
        if commit_exists(ref):
            return ref
    msg = (
        f"no default branch: {asked or 'neither origin/HEAD nor origin/main'} is not a commit here. "
        f"Fetch it (actions/checkout: `fetch-depth: 0`) or set `base` in {REPO_CONFIG}"
    )
    raise UncheckedError(msg)


def empty_tree() -> str:
    return git_bytes("hash-object", "-t", "tree", os.devnull).decode().strip()


def base_commit(asked: str | None) -> str:
    """What new lines are counted from; where no remote branch is known nothing was ever sent, so every line is new."""
    if not asked and not git_bytes("for-each-ref", "refs/remotes"):
        return empty_tree()
    return merge_base(base_ref(asked))


def family(path: str) -> str | None:
    name = path.lower()
    kinds = {"python": PYTHON, "script": SCRIPT, "rust": RUST}
    return next((kind for kind, endings in kinds.items() if name.endswith(endings)), None)


def renames_since(rev: str) -> dict[str, str | None]:
    """Each file the working tree changes since `rev`, with its old name when it was renamed or copied."""
    fields = iter(git_names("diff", "--name-status", "-z", "-M", "--no-ext-diff", rev, "--"))
    changed: dict[str, str | None] = {}
    for status in fields:
        old = next(fields) if status[0] in "RC" else None
        path = next(fields)
        if status[0] != "D":
            changed[path] = old
    return changed


def hunk_lines(rev: str, path: str, old: str | None) -> set[int]:
    paths = [f":(literal){name}" for name in (old, path) if name]
    # --text: an attribute or a NUL byte must not turn a source file into one without lines. Histogram: git's default
    # calls more moved lines new, and `diff.algorithm` in the user's configuration would change the result.
    options = ("-U0", "-M", "--text", "--diff-algorithm=histogram", "--inter-hunk-context=0")
    options += ("--no-color", "--no-ext-diff", "--no-textconv")
    lines: set[int] = set()
    for match in HUNK.finditer(git_bytes("diff", *options, rev, "--", *paths)):
        start, count = int(match[1]), int(match[2] or 1)
        lines.update(range(start, start + count))
    return lines


def every_line(path: str) -> set[int]:
    if not Path(path).is_file():
        return set()
    data = Path(path).read_bytes()
    return set(range(1, data.count(b"\n") + bool(data and not data.endswith(b"\n")) + 1))


def added_since(rev: str, wanted: Callable[[str], bool]) -> dict[str, set[int]]:
    """Every wanted file git lists as changed, with its new lines, which may be none."""
    added: dict[str, set[int]] = {}
    for path, old in renames_since(rev).items():
        if wanted(path):
            # A file moved in from a name nothing here checks is all new.
            moved_in = old and family(old) != family(path)
            added[path] = every_line(path) if moved_in else hunk_lines(rev, path, old)
    for path in git_names("ls-files", "--others", "--exclude-standard", "-z"):
        if wanted(path):
            added[path] = every_line(path)
    return added


def shared_copy() -> set[str]:
    """The files of .standards/ that are as their hash file records them."""
    hashes = Path(COPY, "SHA256")
    if not hashes.is_file():
        return set()
    lines = hashes.read_text(encoding="utf-8", errors="replace").splitlines()
    return {
        COPY + name
        for value, _, name in (line.partition("  ") for line in lines)
        if Path(COPY, name).is_file() and hashlib.sha256(Path(COPY, name).read_bytes()).hexdigest() == value
    }


def new_lines(base: str, upstream: str | None) -> tuple[dict[str, set[int]], dict[str, set[int]] | None]:
    """The new lines of each file changed since `base`, and in a fork also all of its lines that the upstream lacks."""
    copied = shared_copy()

    def checked(path: str) -> bool:
        return family(path) is not None and path not in copied

    added = added_since(base, checked)
    if not upstream:
        return added, None
    ours = added_since(merge_base(upstream), added.__contains__) if added else {}
    return {path: lines & ours.get(path, set()) for path, lines in added.items()}, ours


def new_javascript(base: str, upstream: str | None, files: Iterable[str]) -> list[Finding]:
    """The JavaScript among `files` that was in no JavaScript file before, on the base or in the upstream."""
    revs = [base, merge_base(upstream)] if upstream else [base]
    had = {path for one in revs for path in git_names("ls-tree", "-r", "-z", "--name-only", one)}
    moved = renames_since(base)
    message = (
        "A new file in JavaScript: write it in TypeScript (`.ts`, `.tsx`; `.mts` or `.cts` for `.mjs` or `.cjs`). "
        "Where a tool reads only JavaScript, the file is generated or vendored, or a fork keeps its upstream's "
        f"language, add an [[off]] for `new-javascript` with its path and that reason to {REPO_CONFIG}."
    )
    found: list[Finding] = []
    for path in files:
        before = [path, old] if (old := moved.get(path)) else [path]
        if path.lower().endswith(JAVASCRIPT) and not any(n in had and n.lower().endswith(JAVASCRIPT) for n in before):
            found.append(Finding("new-lines", "new-javascript", path, 1, 1, message))
    return found


def old_files(upstream: str | None) -> set[str]:
    """The files whose old lines count: all that git lists, or in a fork those the upstream does not have."""
    listed = set(git_names("ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    listed -= set(git_names("ls-files", "-z", "--deleted")) | shared_copy()
    found = {path for path in listed if family(path) is not None}
    if upstream:
        rev = merge_base(upstream)
        theirs = set(git_names("ls-tree", "-r", "-z", "--name-only", rev))
        renamed = renames_since(rev)
        found = {path for path in found if path not in theirs and renamed.get(path) not in theirs}
    return found


def tool(name: str, package: str) -> str:
    path = Path(sys.executable).parent / name
    if not path.is_file():
        msg = f"{name} is not installed beside {sys.executable}: add {package} to the dev dependencies, run `uv sync`"
        raise UncheckedError(msg)
    return str(path)


def run(command: list[str], name: str, cwd: str | Path = ".") -> subprocess.CompletedProcess[str]:
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", check=False)
    except OSError as error:
        msg = f"{name} did not start: {error}"
        raise UncheckedError(msg) from error
    if done.returncode not in (0, 1):
        msg = f"{name} failed with exit {done.returncode}: {(done.stderr or done.stdout).strip()[-2000:]}"
        raise UncheckedError(msg)
    return done


def read_json(done: subprocess.CompletedProcess[str], name: str) -> object:
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError as error:
        msg = f"{name} gave no readable output (exit {done.returncode}): {(done.stderr or done.stdout).strip()[-2000:]}"
        raise UncheckedError(msg) from error


def all_or_none(count: int, files: list[str]) -> set[str]:
    """For a tool that says how many files it looked at and not which."""
    return set(files) if count >= len(files) else set()


@cache
def root_folder() -> str:
    """The repository's root, which `main` makes the working folder before anything asks."""
    return os.path.realpath(".")


@cache
def relative(path: str, cwd: str | Path = ".") -> str:
    return Path(os.path.relpath(os.path.realpath(Path(root_folder(), cwd, path)), root_folder())).as_posix()


def toml(value: object) -> str:
    if isinstance(value, dict):
        table = cast("dict[str, object]", value)
        return "{" + ", ".join(f"{json.dumps(key)} = {toml(item)}" for key, item in table.items()) + "}"
    return json.dumps(value)


def tool_config(folder: Path, name: str) -> dict[str, Any] | None:
    for file in (folder / f".{name}.toml", folder / f"{name}.toml", folder / "pyproject.toml"):
        if file.is_file():
            data = load_toml(file)
            if file.name != "pyproject.toml":
                return data
            # To pyrefly any pyproject.toml marks a project; to ruff only one with its table.
            return data.get("tool", {}).get(name, {} if name == "pyrefly" else None)
    return None


def projects(files: list[str], name: str) -> dict[Path, tuple[dict[str, Any], list[str]]]:
    """The files by the nearest folder that configures the tool for them, with that configuration."""
    found: dict[Path, tuple[dict[str, Any], list[str]]] = {}
    for file in files:
        near = ((folder, config) for folder in Path(file).parents if (config := tool_config(folder, name)) is not None)
        unset: tuple[Path, dict[str, Any]] = (Path(), {})
        folder, config = next(near, unset)
        found.setdefault(folder, (config, []))[1].append(file)
    return found


def taken(config: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key in keys:
        value: Any = config
        for part in key.split("."):
            value = cast("dict[str, Any]", value).get(part) if isinstance(value, dict) else None
        if value is not None:
            found[key] = value
    return found


def python_floor(folder: Path) -> str | None:
    for file in (parent / "pyproject.toml" for parent in (folder, *folder.parents)):
        spec = load_toml(file).get("project", {}).get("requires-python") if file.is_file() else None
        if spec and (version := re.search(r"(?:>=|~=|==)\s*(\d)\.(\d+)", spec)):
            return f"py{version[1]}{version[2]}"
    return None


def selects(selector: str, code: str) -> bool:
    """A selector as ruff's configuration reads it, where "PL" reaches further than a name in [[off]]."""
    return (selector == "PL" and code.startswith("PL")) or names(selector, "ruff", code)


def ruff_opt_outs(config: dict[str, Any], old_only: tuple[str, ...]) -> tuple[list[str], dict[str, list[str]]]:
    """`lint.ignore` and `lint.per-file-ignores`, spelled out where a selector reaches a rule that stays on."""
    lint = config | config.get("lint", {})
    ignore, per_file = lint.get("ignore", []), lint.get("per-file-ignores", {})
    if any("ALL" in selectors for selectors in (ignore, *per_file.values())):
        msg = (
            'ruff\'s configuration switches "ALL" off, which would leave the strict run nothing there: name the codes, '
            f'or for a folder nobody judges add an [[off]] with ["*"], its paths and a reason to {REPO_CONFIG}'
        )
        raise UncheckedError(msg)
    # ruff still reads some old names ("U" as "UP"), which would reach past a rule that stays on.
    written = dict.fromkeys(s for selectors in (ignore, *per_file.values()) for s in selectors)
    if gone := [s for s in written if not any(selects(s, code) for code in ruff_codes())]:
        msg = f"ruff's configuration switches off {', '.join(gone)}, which matches no current code: name current codes"
        raise UncheckedError(msg)
    on = {code for code in ruff_codes() if any(names(rule, "ruff", code) for rule in old_only)}

    def spelled(selectors: list[str]) -> list[str]:
        found: list[str] = []
        for selector in selectors:
            if any(selects(selector, code) for code in on):
                found += [code for code in ruff_codes() if selects(selector, code) and code not in on]
            else:
                found.append(selector)
        return found

    return spelled(ignore), {path: spelled(selectors) for path, selectors in per_file.items()}


def ruff(files: list[str], old_only: tuple[str, ...] | None = None) -> tuple[list[Finding], set[str]]:
    binary = tool("ruff", "ruff")
    found: list[Finding] = []
    seen: set[str] = set()
    for folder, (config, group) in projects(files, "ruff").items():
        chosen = taken(config, RUFF_KEYS)
        if "target-version" not in chosen and (floor := python_floor(folder)):
            chosen["target-version"] = floor
        rules = ["--select", "ALL"]
        if old_only is not None:
            ignore, chosen["lint.per-file-ignores"] = ruff_opt_outs(config, old_only)
            # On the command line, since `--select` there drops an `ignore` given with `--config`.
            rules += ["--ignore", ",".join(ignore)] if ignore else []
        settings = [*RUFF_SETTINGS, *(f"{key}={toml(value)}" for key, value in chosen.items())]
        options = ["--isolated", *(part for setting in settings for part in ("--config", setting))]
        paths = [os.path.relpath(file, folder) for file in group]
        listed = run([binary, "check", "--show-files", *options, "--", *paths], "ruff", folder)
        seen |= {relative(line, folder) for line in listed.stdout.splitlines()}
        command = [binary, "check", "--no-cache", "--no-fix", *rules, *options, *JSON_FILES, *paths]
        done = run(command, "ruff", folder)
        for row in cast("list[dict[str, Any]]", read_json(done, "ruff")):
            rule, path = row["code"], relative(row["filename"], folder)
            if rule in (None, "invalid-syntax", "E902"):
                msg = f"ruff could not read {path}: {row['message']}"
                raise UncheckedError(msg)
            line, end = row["location"]["row"], row["end_location"]["row"]
            found.append(Finding("ruff", rule, path, line, end, row["message"]))
    return found, seen


def pyrefly_config(folder: Path, config: dict[str, Any], old_only: tuple[str, ...] | None = None) -> str:
    """A whole configuration of our own, so that nothing else in the repository's can reach pyrefly."""
    root = folder.resolve()
    chosen = taken(config, PYREFLY_KEYS)
    search = [str(root / path) for path in chosen.get("search-path", [])]
    chosen["search-path"] = [*search, str(root), str(root / "src")]
    if "site-package-path" in chosen:
        chosen["site-package-path"] = [str(root / path) for path in chosen["site-package-path"]]
    interpreter = next((key for key in ("python-interpreter-path", "python-interpreter") if key in chosen), None)
    if interpreter:
        chosen[interpreter] = str(root / chosen[interpreter])
    else:
        venvs = (parent.resolve() / ".venv/bin/python" for parent in (folder, *folder.parents))
        chosen["python-interpreter-path"] = str(next((path for path in venvs if path.is_file()), sys.executable))
    # An empty list is stricter than ours: no suppression is honoured at all.
    nothing: list[str] = []
    chosen["enabled-ignores"] = nothing if config.get("enabled-ignores") == [] else ["pyrefly"]

    def kept(errors: dict[str, object]) -> dict[str, object]:
        """What is switched on, and with `old_only` also what is switched off."""
        return {
            name: level
            for name, level in errors.items()
            if old_only is not None or level is True or level in ("error", "warn")
        }

    # By name, since a kind switched off takes its sub-kinds with it unless they are named.
    ids = ast_grep_ids()
    stay_on = dict.fromkeys((rule for rule in old_only or () if rule.islower() and rule not in ids), "error")
    errors = kept(config.get("errors", {})) | stay_on | dict.fromkeys(PYREFLY_ERRORS, "error")
    lines = ['preset = "strict"', *(f"{key} = {toml(value)}" for key, value in chosen.items()), "[errors]"]
    lines += [f"{name} = {toml(level)}" for name, level in errors.items()]
    for part in config.get("sub-config", []) if old_only is not None else []:
        # pyrefly matches a file outside the generated configuration's folder only by its resolved absolute path.
        lines += ["[[sub-config]]", f"matches = {toml(str(root / part['matches']))}"]
        if "strict-callable-subtyping" in part:
            lines.append(f"strict-callable-subtyping = {toml(part['strict-callable-subtyping'])}")
        lines.append(f"errors = {toml(kept(part.get('errors', {})) | stay_on)}")
    return "\n".join([*lines, ""])


def pyrefly_report(command: list[str], group: list[str]) -> tuple[list[dict[str, Any]], set[str]]:
    done = run(command, "pyrefly")
    report = cast("dict[str, Any]", read_json(done, "pyrefly"))
    modules = re.search(r"([\d,]+) modules? \(", done.stderr)
    return report["errors"], all_or_none(int(modules[1].replace(",", "")) if modules else 0, group)


def place(row: dict[str, Any]) -> tuple[object, ...]:
    return tuple(row[key] for key in ("path", "name", "line", "column", "stop_line", "stop_column"))


def with_linux(host: list[dict[str, Any]], linux: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """This machine's findings, less each unused-ignore that Linux needs, then those that only Linux has."""
    unused_there = {place(row) for row in linux if row["name"] == "unused-ignore"}
    kept = [row for row in host if row["name"] != "unused-ignore" or place(row) in unused_there]
    # One range can hold two findings of a name, which only the message tells apart.
    here = {(place(row), row["concise_description"]) for row in host}
    return kept + [
        row | {"concise_description": f"on Linux: {row['concise_description']}"}
        for row in linux
        if row["name"] not in LINUX_LEFT_TO_CI and (place(row), row["concise_description"]) not in here
    ]


def pyrefly(files: list[str], old_only: tuple[str, ...] | None = None) -> tuple[list[Finding], set[str]]:
    binary = tool("pyrefly", "pyrefly")
    found: list[Finding] = []
    seen: set[str] = set()
    for folder, (config, group) in projects(files, "pyrefly").items():
        # CI runs on Linux, where a name that only this machine's platform has is missing.
        named = "python-platform" in config or "python_platform" in config
        platforms: list[tuple[str, ...]] = [()]
        if sys.platform != "linux" and not named:
            platforms.append(("--python-platform", "linux"))
        with tempfile.TemporaryDirectory() as temporary, ThreadPoolExecutor() as pool:
            generated = Path(temporary, "pyrefly.toml")
            generated.write_text(pyrefly_config(folder, config, old_only), encoding="utf-8")
            options = ("-c", str(generated), "--min-severity=warn", "--summary=full", *JSON_FILES)
            commands = [[binary, "check", *platform, *options, *group] for platform in platforms]
            reports = list(pool.map(pyrefly_report, commands, [group] * len(commands)))
        rows, looked_at = reports[0]
        for linux_rows, linux_looked_at in reports[1:]:
            rows, looked_at = with_linux(rows, linux_rows), looked_at & linux_looked_at
        seen |= looked_at
        for row in rows:
            if row["name"] == "parse-error":
                msg = f"pyrefly could not read {row['path']}: {row['description']}"
                raise UncheckedError(msg)
            path, message = relative(row["path"]), row["concise_description"]
            if row["name"] == "missing-import":
                message += ". Add its folder to pyrefly's `search-path`, install the environment, or add an [[off]]."
            found.append(Finding("pyrefly", row["name"], path, row["line"], row["stop_line"], message))
    return found, seen


def ast_grep(files: list[str]) -> tuple[list[Finding], set[str]]:
    binary = tool("ast-grep", "ast-grep-cli")
    with tempfile.TemporaryDirectory() as mirror:
        for file in files:
            copy = Path(mirror, file)
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(Path(file).read_bytes().replace(IGNORE_COMMENT, DISARMED))
        done = run(
            [binary, "scan", "-c", str(HERE / "sgconfig.yml"), "--json=compact", "--inspect", "entity", "--", *files],
            "ast-grep",
            mirror,
        )
    seen = {
        Path(path).as_posix() for path in re.findall(r"^sg: entity\|file\|(.+?): language=", done.stderr, re.MULTILINE)
    }
    # ast-grep does not list a file with nothing in it.
    seen |= {file for file in files if not Path(file).stat().st_size}
    found = [
        Finding(
            "ast-grep",
            bare_id(row["ruleId"]),
            Path(row["file"]).as_posix(),
            row["range"]["start"]["line"] + 1,
            row["range"]["end"]["line"] + 1,
            row["message"],
        )
        for row in cast("list[dict[str, Any]]", read_json(done, "ast-grep"))
    ]
    return found, seen


def unreadable(path: str) -> str | None:
    """Why the tools would read other lines, or other code, than git does."""
    data = Path(path).read_bytes()
    if re.search(rb"\r(?!\n)", data):
        return "a carriage return without a line feed, which some tools count as a line and git does not"
    if family(path) == "python":
        for line in data.split(b"\n")[:2]:
            cookie = re.match(rb"[ \t\f]*#.*?coding[:=][ \t]*([-_.a-zA-Z0-9]+)", line)
            if cookie:
                try:
                    encoding = codecs.lookup(cookie[1].decode()).name
                except LookupError:
                    encoding = cookie[1].decode()
                if encoding not in ("utf-8", "ascii"):
                    return f"a `coding: {encoding}` line, and the tools read UTF-8"
    return None


def left_out_by(path: str, config: Config) -> str | None:
    """The named setting that keeps a file from being judged."""
    if any("*" in off.rules and off.covers(path) for off in config.off):
        return "by [[off]]"
    if Path(path).is_symlink():
        target = Path(path).resolve()
        root = Path.cwd().resolve()
        if target.is_file() and target.is_relative_to(root) and family(target.name):
            return "as links to a checked file"
        msg = f"{path}: a link to what this check does not read"
        raise UncheckedError(msg)
    return None


def is_new(finding: Finding, lines: set[int], ours: set[int] | None) -> bool:
    # From wherever it stands, a file-wide switch hides new lines, and a module pyrefly cannot find makes what comes
    # from it `Any`.
    if finding.rule in ("file-suppression", "missing-import"):
        return bool(lines)
    # isort reports the first line of the import block, which is often an old one. A fork does not sort a block that
    # its upstream had a hand in.
    if finding.rule == "I001":
        block = set(range(finding.line, finding.end + 1))
        return bool(block & lines) and (ours is None or block <= ours)
    # A finding counts where it starts, so that editing inside an old block does not adopt the block's findings.
    return finding.line in lines


def check(
    added: dict[str, set[int]], config: Config, old: frozenset[str], ours: dict[str, set[int]] | None
) -> tuple[list[Finding], list[str], str]:
    """Judges the files of `added`: their new lines, and every line of those in `old`."""
    problems: list[str] = []
    judged: list[str] = []
    left: dict[str, int] = {}
    for path in sorted(added):
        try:
            why = left_out_by(path, config)
        except UncheckedError as error:
            problems.append(str(error))
            continue
        if why:
            left[why] = left.get(why, 0) + 1
        elif not Path(path).is_file():
            problems.append(f"{path}: git lists it and it is not a file here")
        elif reason := unreadable(path):
            problems.append(f"{path}: {reason}")
        else:
            judged.append(path)
    python = [path for path in judged if family(path) == "python"]
    jobs: dict[str, tuple[list[str], Callable[[list[str]], tuple[list[Finding], set[str]]]]] = {}
    if python:
        jobs |= {
            "ruff": (python, partial(ruff, old_only=config.old_only)),
            "pyrefly": (python, partial(pyrefly, old_only=config.old_only)),
        }
    if judged:
        jobs["ast-grep"] = (judged, ast_grep)
    found: list[Finding] = []
    with ThreadPoolExecutor() as pool:
        futures = {name: (files, pool.submit(job, files)) for name, (files, job) in jobs.items()}
        for name, (files, future) in futures.items():
            try:
                results, seen = future.result()
            except UncheckedError as error:
                problems.append(str(error))
                continue
            found += results
            if missed := [path for path in files if path not in seen]:
                problems.append(f"{name} did not look at {len(missed)} of {len(files)} files: {', '.join(missed)}")

    def counts(finding: Finding) -> bool:
        if any(off.silences(finding) for off in config.off):
            return False
        forks_own = None if ours is None else ours.get(finding.path, set())
        if is_new(finding, added.get(finding.path, set()), forks_own):
            return True
        missable = config.may_miss or ()
        return finding.path in old and not any(names(rule, finding.tool, finding.rule) for rule in missable)

    kept = [finding for finding in found if counts(finding)]
    lines = [len(every_line(path)) if path in old else len(added[path]) for path in judged]
    counted = f"{sum(lines)} {'new lines' if config.may_miss is None else 'lines'} in {sum(map(bool, lines))} files"
    summary = counted if config.may_miss is None else f"{counted}, old lines included"
    summary += "".join(f"; {count} left out {why}" for why, count in sorted(left.items()))
    return sorted(kept, key=lambda f: (f.path, f.line, f.rule)), problems, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="the ref new lines are counted from; wins over .standards.toml")
    parser.add_argument("--json", action="store_true", help="print the findings as JSON")
    args = parser.parse_args(argv)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        os.environ.pop(name, None)
    found: list[Finding] = []
    summary = "nothing checked"
    opt_out = f"add an [[off]] with its reason to {REPO_CONFIG}"
    try:
        os.chdir(os.fsdecode(git_bytes("rev-parse", "--show-toplevel").rstrip(b"\r\n")))
        config = load_config(Path.cwd())
        if config.old_only is not None:
            opt_out = (
                f"switch it off in the ruff or pyrefly configuration, the reason above it; an ast-grep rule: {opt_out}"
            )
        base = base_commit(args.base or config.base or config.upstream)
        added, ours = new_lines(base, config.upstream)
        javascript = new_javascript(base, config.upstream, added)
        old = frozenset[str]() if config.may_miss is None else frozenset(old_files(config.upstream))
        for path in old:
            added.setdefault(path, set())
        found, problems, summary = check(added, config, old, ours)
        if base == empty_tree():
            summary += "; every line counts, as no remote branch is known"
        found += [finding for finding in javascript if not any(off.silences(finding) for off in config.off)]
        found.sort(key=lambda f: (f.path, f.line, f.rule))
    except UncheckedError as error:
        problems = [str(error)]
    if args.json:
        sys.stdout.write(json.dumps([asdict(f) for f in found]) + "\n")
    else:
        sys.stdout.writelines(f"{f.path}:{f.line}: {f.rule}: {f.message}\n" for f in found)
    notes = [f"new-lines: cannot check: {problem}" for problem in problems]
    notes.append(f"new-lines: {len(found)} findings on {summary}")
    if found:
        notes.append(
            "Fix each one. To keep one, put its code and the reason on that line (`# noqa: CODE -- why`; "
            "`# pyrefly: ignore[name] -- why`, unless `enabled-ignores` is `[]` here), or, for a whole kind, "
            f"{opt_out}."
        )
    if any(finding.rule == "new-javascript" for finding in found):
        notes.append(f"`new-javascript` has no line to comment on: only an [[off]] in {REPO_CONFIG} keeps such a file.")
    sys.stderr.writelines(f"{note}\n" for note in notes)
    return 2 if problems else 1 if found else 0


if __name__ == "__main__":
    try:
        status = main()
    except Exception as error:
        # A crash would exit 1, which reads as findings.
        traceback.print_exc()
        raise SystemExit(2) from error
    sys.exit(status)
