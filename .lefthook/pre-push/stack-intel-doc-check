#!/bin/sh
# Written by stack-intel init: run uvx stack-intel@latest init to update it. Once edited, init keeps your edits and updates only its stack-intel commands.
# SC1007: `a= b=` empties both. SC2015: in `a && b || c`, c removes the file whichever step failed.
# SC2030, SC2031: the background refresh sets variables for the next run, in a subshell of its own.
# shellcheck disable=SC1007,SC2015,SC2030,SC2031
(
  command -v uvx >/dev/null 2>&1 || {
    echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'; exit 0
  }
  _si_d="$STACK_INTEL_CACHE_DIR"
  [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"
  _si_m="$_si_d/latest-3.14"
  _si_r=
  _si_v= _si_how=
  { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null
  case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
    _si_v=
    false
    ;;
  esac && "$@" --version >/dev/null 2>&1 || {
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
      rm -f "$_si_m.$$"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && "$@" --version >/dev/null 2>&1
  } || {
    if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi; exit 0
  }
  ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
    printf '%s\n' "$_si_e" >&2
    false
    ;;
  esac; } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
    printf '%s\n' "$_si_e" >&2
    false
    ;;
  esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
    rm -f "$_si_m.$$"
    false
  }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &)
  [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
  _si_out=$("$@" doc-check --pushed 2>&1)
  _si_rc=$?
  case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "* | 2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"* | 2:*"stack-intel: .stack-intel/config.toml: cannot read the config"* | 2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*)
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || {
      rm -f "$_si_m.$$.fg"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && {
      [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
      _si_out=$("$@" doc-check --pushed 2>&1)
      _si_rc=$?
    }; else
      printf '%s\n' "$_si_out"
      echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"; exit 0
    fi
    ;;
  esac
  case $_si_rc:$_si_out in 2:*"unrecognized arguments: --pushed"*)
    _si_out=$("$@" doc-check 2>&1)
    _si_rc=$?
    ;;
  esac
  [ $_si_rc -eq 0 ] && {
    printf '%s\n' "$_si_out" | sed -n '/^doc-check: checked the work tree/p'; exit 0
  }
  printf '%s\n' "$_si_out"
  case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*)
    echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; exit 0
    ;;
  esac; exit $_si_rc
)
_si_docs=$?
(
  command -v uvx >/dev/null 2>&1 || {
    echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'; exit 0
  }
  _si_d="$STACK_INTEL_CACHE_DIR"
  [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"
  _si_m="$_si_d/latest-3.14"
  _si_r=
  _si_v= _si_how=
  { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null
  case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
    _si_v=
    false
    ;;
  esac && "$@" --version >/dev/null 2>&1 || {
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
      rm -f "$_si_m.$$"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && "$@" --version >/dev/null 2>&1
  } || {
    if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi; exit 0
  }
  ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
    printf '%s\n' "$_si_e" >&2
    false
    ;;
  esac; } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
    printf '%s\n' "$_si_e" >&2
    false
    ;;
  esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
    rm -f "$_si_m.$$"
    false
  }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &)
  [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
  _si_out=$("$@" route-check --pushed 2>&1)
  _si_rc=$?
  case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "* | 2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"* | 2:*"stack-intel: .stack-intel/config.toml: cannot read the config"* | 2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*)
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || {
      rm -f "$_si_m.$$.fg"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && {
      [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
      _si_out=$("$@" route-check --pushed 2>&1)
      _si_rc=$?
    }; else
      printf '%s\n' "$_si_out"
      echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"; exit 0
    fi
    ;;
  esac
  case $_si_rc:$_si_out in 2:*"invalid choice: 'route-check'"*)
    echo "stack-intel: $_si_v has no route-check; skipped"; exit 0
    ;;
  esac
  [ $_si_rc -eq 0 ] && exit 0
  printf '%s\n' "$_si_out"
  case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*)
    echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; exit 0
    ;;
  esac; exit $_si_rc
) || exit $?
exit $_si_docs
