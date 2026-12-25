# Shared checks

A repository holds a copy of this folder in `.standards/`. Never edit the copy: `SHA256` there records it.

| File | What it does |
|---|---|
| `new_lines.py` | ruff `ALL`, pyrefly `strict` and the rules below, on the lines a branch adds or, with `[old_lines]`, on old ones too; no new JavaScript file |
| `rules.toml` | what the strict run leaves off, each with its reason |
| `lefthook.yml` | the jobs every repository has, for a new one to extend |
| `rules/`, `rule-tests/`, `sgconfig.yml` | ast-grep, for Python, TypeScript, JavaScript and Rust: suppressions without a reason or for a whole file, `ast-grep-ignore`, section banners, change markers |
| `pre-push.sh` | runs `check` before a push, and refuses a commit that is not checked out and not on the remote |

## Adopt it

For a repository that holds code; `new_project.py` starts new projects only.

1. Copy the folder in with the source repository's sync script. It refuses to overwrite a copy changed by hand.
2. Add `ast-grep-cli>=0.51` to the dev dependencies, beside `ruff` and `pyrefly`.
3. Keep the whole-tree checks off the copy: `extend-exclude = [".standards"]` under `[tool.ruff]`, and the same for any
   pyrefly, formatter or linter that would walk into it.
4. Link the push script where lefthook looks for one, and commit the link:

   ```sh
   mkdir -p .lefthook/pre-push && ln -s ../../.standards/pre-push.sh .lefthook/pre-push/standards.sh
   ```

5. In `lefthook.yml`, and delete the repository's own push script:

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
         script: standards.sh
         runner: sh
         use_stdin: true
   ```

   Copy the `commit-msg` job of this folder's `lefthook.yml` into it too; [below](#when-the-copy-changes) says how
   beside a hook that is there already.

   Never name the script by a path such as `../../.standards/pre-push.sh`: lefthook also looks under
   `.lefthook-local/pre-push/`, reaches the same file from there, and runs it twice. A missing script or a broken link
   fails the push. A personal script must never be `.lefthook-local/pre-push/standards.sh`: lefthook would run it in
   the missing one's place, and the push would pass with no check.
   Where the tools live in a `tools/` project and the root has no `uv.lock`, the first job is
   `uv run --locked --project tools python .standards/new_lines.py`; `pre-push.sh` finds that layout by itself.
6. CI needs the history: `fetch-depth: 0` on the checkout, which also fetches a fork's mirror.
7. A suppression of a rule that the whole-tree run leaves off reads as unused there (`RUF100`): name that rule in
   `lint.external`. With `select = ["ALL"]` that is the size limits, `["C901", "PLR09"]`; with a narrower `select` also
   each family it leaves out (`"ANN"`). Line length (`E501`) is off: add it to `lint.ignore`, its reason above it, and
   to `lint.external`, or each old `noqa: E501` is then refused as unused (`RUF100`). The strict run never reports one.
8. Where a whole-tree limit is lower than the strict run's (ruff allows 5 arguments by default), the two runs contradict
   each other on a `noqa`: set the same limits in the repository's config.
9. After the merge, run `uv run --locked lefthook install` in every clone, or
   `uv run --locked --project tools lefthook install` where the tools live in a `tools/` project.

A new repository need not write the shared jobs itself: its `lefthook.yml` says `extends: [.standards/lefthook.yml]`,
keeps `lefthook: uv run --locked lefthook` and adds the jobs of its languages. The shared jobs also need:

- `lefthook` and `zizmor` among the dev dependencies;
- `gitleaks` on `PATH`, in CI too, where the workflow has to install it;
- a workflow or `dependabot.yml` under `.github`, or `workflows` fails with "no audit was performed";
- `stack-intel init`, or `docs` fails;
- the push script's link from step 4.

To limit heavy runs on a machine, set `git config --global standards.heavy-run-command <script>`: the push script runs `check` as `python3 -I <script> --wait 60 --or-run -- <command>` where `python3 -I <script> --list` succeeds, and unwrapped otherwise.

To check commit messages on a machine, set `git config --global standards.commit-msg-check <executable>`: it is run
with `--commit-msg <file>`. Without `HOME` in its environment (and without `GIT_CONFIG_GLOBAL`), git cannot find that
config: `git config --global` exits 128 and the commit is refused.

A project that `new_project.py` made keeps ruff's shared opt-outs between `# standards:begin` and `# standards:end`
lines in `pyproject.toml`. The sync rewrites them from `rules.toml`, `--check` and the drift report name stale ones
and damaged blocks, and the project's own opt-outs go below the end line. Keep an entry of your own under each
end line: `uv add` puts a new table above a trailing comment.

In a job of the same name there, the keys the shared job sets still win and the others are merged in. So `comments`
under `pre-commit` can take an `exclude` for vendored files, and `skip: true` switches a shared job off. A repository
with its own list stays as it is.

## When the copy changes

Sync the copy from the source repository with `uv run scripts/sync_gate.py <repository>` (with `--check` it only
compares, and names what differs), then run `check`. What a change asks of the repository beyond that:

- Line length (`E501`) is off here but not in the repository's own ruff: step 7 above.
- New JavaScript files are refused: see below for what stays and how to except a path. Files that are there already need
  no `[[off]]`, except in a fork without `base`, where each one the upstream lacks does. Otherwise an `[[off]]` matters
  only for files still to come, so name their folder by a glob with the extension (`src/helper/*.cjs`), and a new file
  of another JavaScript kind there is still refused.
- The commit message is checked: a repository with its own list of jobs adds the `commit-msg` job of `lefthook.yml`
  here, as it is. Where it has a `commit-msg` hook already, that hook's jobs stay and this one goes under its `jobs:`:
  a second `commit-msg:` key stops lefthook, and two jobs of one name both run. After the merge, run
  `uv run --locked lefthook install` in every existing clone, with `--project tools` after `--locked` where the tools
  live there: with `no_auto_install` the new hook never appears by itself.

## `.standards.toml`

Optional, at the repository's root. An unknown key is an error.

```toml
base = "origin/develop"        # the default branch, when it is not origin/HEAD or origin/main
upstream = "origin/main"       # a fork: the mirror of its upstream; lines it has do not count, and it is the base

[[off]]
rules = ["S311"]               # ruff codes or prefixes, pyrefly names, the ast-grep ids without -py/-js/-rs
paths = ["evals/**"]           # without it, everywhere; ["*"] as the rule skips the files and needs `paths`
reason = "Eval sampling is seeded so that a run repeats."

[old_lines]                    # old lines count too
may_miss = ["ANN", "implicit-any-parameter"]   # delete a rule when the old code meets it; [] is the goal
```

`base` and `upstream` name remote branches. `[old_lines]` has this one key; its names are written as in `[[off]]`, and
one that no installed tool knows is an error, and so is one named more than once. A ruff prefix takes all the letters
of a code, and maybe some digits (`PLR`, `PLR09`; not `PL`); a pyrefly name covers only itself (`implicit-any` is not
`implicit-any-parameter`). An `[[off]]` is for old and new lines; `may_miss` only for old ones.

JavaScript, TypeScript and Rust get the comment and suppression rules in `rules/` only; the whole-tree linter in
`check` covers the rest.

## Where an exception goes

One place. With `[old_lines]` the repository's own ruff and pyrefly configuration is the list, each opt-out with its
reason in a comment above it. The strict run takes over ruff's `lint.ignore` and `lint.per-file-ignores`, and pyrefly's
`errors` and each `[[sub-config]]`'s `errors` and `strict-callable-subtyping`. A narrower `select`, a weaker preset or an
excluded file does not reach it, the size limits and the rules on `may_miss` stay on for new lines, and `"ALL"`, or a
selector that matches no current code (`U`, `TCH`), in `lint.ignore` or `lint.per-file-ignores` fails the run.

An `[[off]]` is for what those files cannot say: an ast-grep rule, or a folder no tool judges (`["*"]`). In a fork the
configuration is the upstream's, and without `[old_lines]` it is not the full list yet, so there every opt-out is an
`[[off]]`.

## What the strict run takes from the repository

Both tools run without the repository's configuration: `ruff --isolated`, and a pyrefly configuration the script
writes. They get these keys, the opt-outs above, and no other, from the nearest project folder of each file:

- ruff: `line-length`, `target-version` (else `requires-python`), `per-file-target-version`, `src`,
  `lint.isort.known-first-party`, and `lint.flake8-tidy-imports`' two ban lists. `extend` is not followed.
- pyrefly: `python-version`, the interpreter and `site-package-path` keys, `search-path`, `enabled-ignores` when it is
  `[]`, and the `errors` a repository switches on. Without an interpreter key it uses the nearest `.venv`.
  Off Linux it runs a second time for Linux unless the configuration names a `python-platform`, which is then kept: what
  only that run finds says `on Linux`, bar `unreachable`, `unused-ignore` and `missing-import`, which Linux CI reports,
  and an `unused-ignore` that run does not have is dropped.

The limits are fixed: pep257 docstrings, complexity 16, 10 arguments, 10 returns, 18 branches, 80 statements. The rules
that limit size (`[old_lines]` in `rules.toml`) count on new lines only, in every repository.

## What counts as new

A new line is one the working tree has and the merge base with the default branch does not, so uncommitted and untracked
lines count. Lines are compared with git's histogram diff, whatever `diff.algorithm` says. In CI's merge commit the new
lines are the pull request's. On the default branch itself they are the lines
origin's copy of it does not have: unpushed commits and uncommitted lines. With an `upstream`, a line it already has is
not new, and without `base` the upstream is what lines are compared with. Where no remote branch is known at all, as
before a first push, every line is new. Code moved into another file counts as new; a
renamed file does not. A finding on a new line counts unless an `[[off]]` or a suppression covers it; on an old line it
counts only with `[old_lines]`, for a rule that is not on `may_miss`, and in a fork only in a file that the merge base
with the upstream does not have, under its name or the one it was renamed from. A finding is on a new line when the line
it starts on is new, so an argument added inside an old call can go unreported when the tool reports the call's first
line: keep rules such as `S602` in the whole-tree list without `[old_lines]`, and in a fork also with it, for the shared
files. Some findings on an old line are treated as new: unsorted imports when the block holds a new line (in a fork,
only when the upstream lacks every line of the block); and, in any file with new lines, a switch for a whole file or
block (`# ruff: noqa`, `/* eslint-disable */` and their kin), however old it is, and a pyrefly `missing-import`. A
one-line suppression that was already there still covers its line, or the next, when that line changes.

## New files in JavaScript

A new `.js`, `.jsx`, `.mjs` or `.cjs` file is a finding, `new-javascript`: write TypeScript. A file that is there
already stays, also when it is renamed to another JavaScript name; in a fork the upstream's files stay too. A fork
without `base` is compared with its upstream alone, so every JavaScript file that the upstream lacks counts as new and
needs an `[[off]]`. A file renamed with a plain `mv` counts as new until the rename is staged. Where
TypeScript does not work (a tool that reads only JavaScript, generated or vendored files, a fork that keeps its
upstream's language), name the path in an `[[off]]`, also with `[old_lines]`:

```toml
[[off]]
rules = ["new-javascript"]
paths = ["frontend/eslint-rules/**"]
reason = "The upstream's ESLint configuration is JavaScript and imports these."
```

Check that the repository's test jobs find a TypeScript test: a glob such as `*.test.mjs` skips `*.test.mts`.

## What is looked at

The `.py`, `.pyi`, `.rs`, TypeScript and JavaScript files that git lists, tracked and untracked but not ignored or deleted: the
changed ones, or with `[old_lines]` all of them. Each is judged by each tool for its kind (ruff, pyrefly and ast-grep
for Python, ast-grep for the rest), or left out by a named setting (an `[[off]]` with `["*"]` and paths, the unchanged
files of this copy, a link to a checked file). An empty file holds nothing to judge. Anything else fails the run, among
it a file whose lines the tools would count differently from git.

Exit status 1 is a finding. 2 means something could not be checked: no merge base, a tool that is missing or crashed or
gave no readable output, or a file that a tool did not look at.

## A fork

- `upstream` names the mirror, a branch of the fork that only ever fast-forwards to the upstream. A commit of your own
  on it would never be judged.
- Every line the mirror lacks is the fork's, in the upstream's files too, and counts as new for as long as it is there.
- Without the mirror the run fails: `git fetch origin main:refs/remotes/origin/main`. When the mirror lags, the
  upstream's newer lines count as the fork's: fast-forward it.
- Leave the upstream's configuration and manifests alone: opt-outs go into `[[off]]`, and the tools into a `tools/`
  project with its own lock.
- The strict run does not check formatting: a job of its own runs `ruff format --check` on the files only the fork has.
- Merge a sync from a branch of its own. GitHub deletes a merged pull request's branch, and that must not be the mirror.
