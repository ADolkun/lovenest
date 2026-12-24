# Shared checks

A repository holds a copy of this folder in `.standards/`. Never edit the copy: `SHA256` there records it.

| File | What it does |
|---|---|
| `new_lines.py` | ruff `ALL`, pyrefly `strict` and the rules below, on the lines a branch adds or, with `[old_lines]`, on old ones too |
| `rules.toml` | what the strict run leaves off, each with its reason |
| `rules/`, `rule-tests/`, `sgconfig.yml` | ast-grep: suppressions without a reason or for a whole file, `ast-grep-ignore`, section banners, change markers |
| `pre-push.sh` | runs `check` before a push, and refuses a commit that is not checked out and not on the remote |

## Adopt it

1. Copy the folder in with the source repository's sync script. It refuses to overwrite a copy changed by hand.
2. Add `ast-grep-cli>=0.51` to the dev dependencies, beside `ruff` and `pyrefly`.
3. Keep the whole-tree checks off the copy: `extend-exclude = [".standards"]` under `[tool.ruff]`, and the same for any
   pyrefly, formatter or linter that would walk into it.
4. In `lefthook.yml`, and delete the repository's own push script:

   ```yaml
   check:
     jobs:
       - name: new-lines
         run: uv run --locked python .standards/new_lines.py
         fail_text: "Fix each line it names, or keep it with its code and a reason."
       - name: shared-copy
         run: cd .standards && shasum -a 256 -c --quiet SHA256
         fail_text: "Do not edit .standards/: change the source and sync it."
   pre-push:
     jobs:
       - name: check
         script: ../../.standards/pre-push.sh
         runner: sh
         use_stdin: true
   ```

   lefthook looks for a script under `.lefthook/pre-push/`, hence the path. A missing script fails the push.
   Where the tools live in a `tools/` project and the root has no `uv.lock`, the first job is
   `uv run --locked --project tools python .standards/new_lines.py`; `pre-push.sh` finds that layout by itself.
5. CI needs the history: `fetch-depth: 0` on the checkout, and a fork also fetches its upstream.
6. A suppression written for the strict run can read as unused in the whole-tree run (`RUF100`): `lint.external` there
   names every whole ruff family that run does not select (`"ANN"`), not one code at a time; a family it selects only in
   part still lists its missing codes one by one. With `[old_lines]` a family may be named by its prefix, because
   the strict run then reports unused suppressions itself.
7. Where a whole-tree limit is lower than the strict run's (ruff allows 5 arguments by default), the two runs contradict
   each other on a `noqa`: set the same limits in the repository's config.
8. A repository that sets pyrefly's `strict-callable-subtyping = false` needs an `[[off]]` for what that allowed.

## `.standards.toml`

Optional, at the repository's root. An unknown key is an error.

```toml
base = "origin/develop"        # the default branch, when it is not origin/HEAD or origin/main
upstream = "upstream/main"     # a fork: lines the upstream has do not count

[[off]]
rules = ["S311"]               # ruff codes or prefixes, pyrefly names, the ast-grep ids without -py/-js
paths = ["evals/**"]           # without it, everywhere; ["*"] as the rule skips the files and needs `paths`
reason = "Eval sampling is seeded so that a run repeats."

[old_lines]                    # old lines count too
may_miss = ["ANN", "implicit-any-parameter"]   # delete a rule when the old code meets it; [] is the goal
```

`base` and `upstream` name remote branches. `[old_lines]` has this one key; its names are written as in `[[off]]`, and
one that no installed tool knows is an error, and so is one named more than once. A ruff prefix takes all the letters
of a code, and maybe some digits (`PLR`, `PLR09`; not `PL`); a pyrefly name covers only itself (`implicit-any` is not
`implicit-any-parameter`). An `[[off]]` is for old and new lines; `may_miss` only for old ones.

JavaScript and TypeScript get the comment and suppression rules in `rules/` only; the whole-tree linter in `check`
covers the rest.

## What the strict run takes from the repository

Both tools run without the repository's configuration: `ruff --isolated`, and a pyrefly configuration the script
writes. They get these keys and no other, from the nearest project folder of each file:

- ruff: `line-length`, `target-version` (else `requires-python`), `per-file-target-version`, `src`,
  `lint.isort.known-first-party`, and `lint.flake8-tidy-imports`' two ban lists. `extend` is not followed.
- pyrefly: `python-version`, the interpreter and `site-package-path` keys, `search-path`, `enabled-ignores` when it is
  `[]`, and the `errors` a repository switches on. Without an interpreter key it uses the nearest `.venv`.
  Off Linux it runs a second time for Linux unless the configuration names a `python-platform`, which is then kept: what
  only that run finds says `on Linux`, bar `unreachable`, `unused-ignore` and `missing-import`, which Linux CI reports,
  and an `unused-ignore` that run does not have is dropped.

The limits are fixed: pep257 docstrings, complexity 16, 10 arguments, 10 returns, 18 branches, 80 statements. The rules
that limit size (`[old_lines]` in `rules.toml`) count on new lines only, in every repository. An opt-out the strict run
should honour goes into an `[[off]]`.

## What counts as new

A new line is one the working tree has and the merge base with the default branch does not, so uncommitted and untracked
lines count. In CI's merge commit that is the pull request's lines. On the default branch itself they are the lines
origin's copy of it does not have: unpushed commits and uncommitted lines. With an `upstream`, a line it already has is
not new. Code moved into another file counts as new; a renamed file does not. A finding on a new line counts unless an
`[[off]]` or a suppression covers it; on an old line it counts only with `[old_lines]`, for a rule that is not on
`may_miss`, and in a fork only in a file that the merge base with the upstream does not have, under its name or the one
it was renamed from. A finding is on a new line when the line it starts on is new, so an argument added inside an old
call can go unreported when the tool reports the call's first line: keep rules such as `S602` in the whole-tree list
without `[old_lines]`, and in a fork also with it, for the shared files. Some findings on an old line are treated as
new: unsorted imports when the block holds a new line; and, in any file with new lines, a switch for a whole file or
block (`# ruff: noqa`, `/* eslint-disable */` and their kin), however old it is, and a pyrefly `missing-import`. A
one-line suppression that was already there still covers its line, or the next, when that line changes.

## What is looked at

The `.py`, `.pyi`, TypeScript and JavaScript files that git lists, tracked and untracked but not ignored or deleted: the
changed ones, or with `[old_lines]` all of them. Each is judged by each tool for its kind (ruff, pyrefly and ast-grep
for Python, ast-grep for the rest), or left out by a named setting (an `[[off]]` with `["*"]` and paths, the unchanged
files of this copy, a link to a checked file). An empty file holds nothing to judge. Anything else fails the run, among
it a file whose lines the tools would count differently from git.

Exit status 1 is a finding. 2 means something could not be checked: no merge base, a tool that is missing or crashed or
gave no readable output, or a file that a tool did not look at.
