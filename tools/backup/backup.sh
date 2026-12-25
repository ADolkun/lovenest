#!/bin/bash
# Nightly backup: database dump, uploaded files, deployment config and the
# companion app's files.
# docs/self-hosting.md says how it is started and how to restore. Runs under
# macOS's bash 3.2.
set -uo pipefail
umask 077
# Appended, so that a caller's own docker comes first. launchd's PATH has none.
export PATH="$PATH:$HOME/.orbstack/bin:/usr/local/bin:/opt/homebrew/bin"

APP_DIR="${LOVENEST_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
EXTRAS_DIR="${LOVENEST_EXTRAS_DIR:-$(dirname "$APP_DIR")/lovenest-extras}"
BACKUP_DIR="${LOVENEST_BACKUP_DIR:-$APP_DIR/backups}"
# The next scheduled run. A run still waiting then would swallow it.
UNTIL="${LOVENEST_BACKUP_UNTIL:-02:30}"
RETRY_SECONDS="${LOVENEST_BACKUP_RETRY_SECONDS:-600}"
DUMP_LIMIT_SECONDS="${LOVENEST_BACKUP_DUMP_LIMIT_SECONDS:-1800}"
COMPOSE=docker-compose.prod.yml
KEEP=14
STALE_MINUTES=$((36 * 60))
LOG="$BACKUP_DIR/backup.log"
D8='[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
D6='[0-9][0-9][0-9][0-9][0-9][0-9]'
part=
sleeper=
notified_on=

log() {
  printf '[%s] %s\n' "$(date)" "$*" >>"$LOG"
  if [ -t 2 ]; then printf '%s\n' "$*" >&2; fi
}

# Only the exact names this script writes, so a file someone saved by hand is
# never counted or removed.
newest_first() {
  local f
  for f in "$BACKUP_DIR"/$1-$D8-$D6.$2; do
    if [ -f "$f" ]; then printf '%s\n' "$f"; fi
  done | sort -r
}

sound() {
  local end
  end=$(gzip -dc <"$1" 2>/dev/null | tail -n 8) || return 1
  grep -qxF -- '-- PostgreSQL database dump complete' <<<"$end"
}

rotate_dumps() {
  local f kept=0
  newest_first securo-db sql.gz | while IFS= read -r f; do
    sound "$f" || continue
    kept=$((kept + 1))
    if [ "$kept" -gt "$KEEP" ]; then rm -f -- "$f"; fi
  done
}

rotate_archives() {
  local f
  newest_first "$1" tgz | tail -n +$((KEEP + 1)) | while IFS= read -r f; do rm -f -- "$f"; done
}

# archive NAME FOLDER FILE...
# A missing file is an error, but the others are still archived. Older archives
# then stay: they may be the last ones that hold it.
archive() {
  local name=$1 dir=$2 f complete=1
  local present=()
  shift 2
  for f in "$@"; do
    if [ -e "$dir/$f" ]; then
      present+=("$f")
    else
      log "ERROR: $name archive: $dir/$f is missing"
      complete=0
    fi
  done
  [ ${#present[@]} -gt 0 ] || return 1
  part="$BACKUP_DIR/.$name-$TS.tgz.part"
  if ! tar czf "$part" -C "$dir" "${present[@]}" 2>>"$LOG" || ! mv -f "$part" "$BACKUP_DIR/$name-$TS.tgz"; then
    rm -f "$part"
    log "ERROR: $name archive failed"
    return 1
  fi
  [ "$complete" -eq 1 ] || return 1
  rotate_archives "$name"
}

# Docker can hang instead of failing, and a hung run would block every later one.
limited() {
  perl -e '
    my $limit = shift;
    my $pid = fork // die "fork: $!\n";
    if (!$pid) { setpgrp; exec @ARGV or die "$ARGV[0]: $!\n" }
    my $stop = sub { kill "TERM", -$pid; sleep 5; kill "KILL", -$pid };
    local $SIG{ALRM} = sub { warn "no answer after $limit seconds, stopped\n"; $stop->() };
    local @SIG{qw(INT TERM HUP)} = ($stop) x 3;
    alarm $limit;
    1 while waitpid($pid, 0) < 0 && $!{EINTR};
    exit($? & 127 ? 1 : $? >> 8);
  ' "$@"
}

# How long one docker call may take: never far past the deadline.
call_limit() {
  local limit=$((deadline - SECONDS))
  if [ "$limit" -lt 30 ]; then limit=30; fi
  if [ "$limit" -gt "$DUMP_LIMIT_SECONDS" ]; then limit=$DUMP_LIMIT_SECONDS; fi
  echo "$limit"
}

# Leaves a dump under its final name, or nothing. Sets why on failure.
dump_database() {
  local final errors
  dumped=$(date +%Y%m%d-%H%M%S)
  final="$BACKUP_DIR/securo-db-$dumped.sql.gz"
  part="$BACKUP_DIR/.${final##*/}.part"
  errors="$BACKUP_DIR/.errors.part"
  # -T still hands stdin on, and limited's process group may not read a terminal.
  if ! limited "$(call_limit)" docker compose -f "$COMPOSE" exec -T db \
    pg_dump -U postgres --clean --if-exists securo </dev/null 2>"$errors" | gzip >"$part"; then
    why="pg_dump failed: $(tail -n 3 "$errors" | tr '\n' ' ')"
  elif ! sound "$part"; then
    why="the dump is cut short"
  elif ! mv -f "$part" "$final"; then
    why="the dump could not be renamed"
  else
    cat "$errors" >>"$LOG"
    log "db dump ok, $(($(wc -c <"$final"))) bytes"
    rm -f "$errors"
    return 0
  fi
  rm -f "$part" "$errors"
  return 1
}

sound_files() {
  local listing
  listing=$(gzip -dc <"$1" 2>/dev/null | tar tf - 2>/dev/null) || return 1
  grep -qxF 'attachments/' <<<"$listing"
}

# tar's messages name the file, and uploads keep the names people gave them.
without_names() { sed 's/^tar: .*: /tar: /' "$1"; }

# Read through the running backend, so no volume has to be known. Named with the
# time of the dump whose rows point at these files. Sets why on failure.
copy_files() {
  local final="$BACKUP_DIR/securo-files-$dumped.tgz" errors="$BACKUP_DIR/.errors.part"
  part="$BACKUP_DIR/.${final##*/}.part"
  if ! limited "$(call_limit)" docker compose -f "$COMPOSE" exec -T backend \
    tar czf - -C /app/data attachments agent_knowledge </dev/null 2>"$errors" >"$part"; then
    why="tar failed: $(without_names "$errors" | tail -n 3 | tr '\n' ' ')"
  elif ! sound_files "$part"; then
    why="the archive is cut short"
  elif ! mv -f "$part" "$final"; then
    why="the archive could not be renamed"
  else
    without_names "$errors" >>"$LOG"
    log "files archive ok, $(($(wc -c <"$final"))) bytes"
    rm -f "$errors"
    return 0
  fi
  rm -f "$part" "$errors"
  return 1
}

# A backend still starting after the database needs a moment. No more than that,
# and no second try after a hang: with a good dump in hand, the run must not hold
# the lock all day.
archive_files() {
  local try delay=$((RETRY_SECONDS < 30 ? RETRY_SECONDS : 30))
  for try in 1 2 3 4 5; do
    if copy_files; then
      rotate_archives securo-files
      return 0
    fi
    [[ $why != *'no answer after'* ]] && [ "$try" -lt 5 ] && [ $((SECONDS + delay)) -lt "$deadline" ] || break
    pause "$delay"
  done
  log "ERROR: files archive failed: $why"
  notify_if_stale securo-files tgz sound_files 'No good backup of the uploaded files for more than 36 hours. See backups/backup.log.'
  return 1
}

# In the background so that a signal is handled at once; 9>&- keeps the lock
# from outliving this script in a leftover sleep.
pause() {
  sleep "$1" 9>&- &
  sleeper=$!
  wait "$sleeper"
  sleeper=
}

# notify_if_stale NAME EXT CHECK MESSAGE: says MESSAGE when the newest file of
# the set that passes CHECK is too old. One notification a day, whichever set.
notify_if_stale() {
  local f stamp="$BACKUP_DIR/.notified" today
  while IFS= read -r f; do
    "$3" "$f" || continue
    [ -z "$(find "$f" -mmin -"$STALE_MINUTES")" ] || return 0
    break
  done < <(newest_first "$1" "$2")
  today=$(date +%F)
  # notified_on also holds it when the stamp cannot be written, as on a full disk.
  [ "$notified_on" != "$today" ] && [ "$(cat "$stamp" 2>/dev/null)" != "$today" ] || return 0
  if osascript -e "display notification \"$4\" with title \"Lovenest backup\"" 2>>"$LOG"; then
    notified_on=$today
    printf '%s\n' "$today" >"$stamp"
    log "notified: $4"
  else
    log "ERROR: the notification could not be shown"
  fi
}

seconds_until_next_run() {
  local h m s left
  read -r h m s <<<"$(date '+%H %M %S')"
  left=$((10#${UNTIL%:*} * 3600 + 10#${UNTIL#*:} * 60 - 10#$h * 3600 - 10#$m * 60 - 10#$s))
  # 1 to 86400: a run that starts on the scheduled second has the whole day.
  echo "$(((left + 86399) % 86400 + 1))"
}

cleanup() {
  if [ -n "$sleeper" ]; then kill "$sleeper" 2>/dev/null; fi
  if [ -n "$part" ]; then rm -f "$part" "$BACKUP_DIR/.errors.part"; fi
}

stopped() {
  log "ERROR: backup $TS stopped by a signal before it finished"
  exit 1
}

main() {
  local status=0 deadline why said=

  if ! mkdir -p "$BACKUP_DIR" || ! chmod 700 "$BACKUP_DIR"; then
    echo "backup: cannot use $BACKUP_DIR" >&2
    exit 1
  fi
  # A kernel lock, so none is left behind by a killed run or a restart.
  exec 9>>"$BACKUP_DIR/.lock"
  if ! perl -MFcntl=:flock -e 'open my $lock, ">&=", 9 or die; exit !flock($lock, LOCK_EX | LOCK_NB)'; then
    echo "backup: another backup is running; this one did nothing. See $LOG" >&2
    exit 75
  fi
  touch "$LOG" && chmod 600 "$LOG" || exit 1

  TS=$(date +%Y%m%d-%H%M%S)
  trap cleanup EXIT
  trap stopped HUP INT TERM
  rm -f "$BACKUP_DIR"/.{securo-db,securo-files,securo-config,extras,errors}*.part
  log "backup $TS start"
  cd "$APP_DIR" || {
    log "ERROR: no folder $APP_DIR"
    exit 1
  }

  archive securo-config "$APP_DIR" .env "$COMPOSE" secrets || status=1
  archive extras "$EXTRAS_DIR" .env app.py tax_engine.py index.html Dockerfile docker-compose.extras.yml \
    requirements.txt || status=1

  # A minute early: stopping a hung dump takes a few seconds, and a run still
  # going at the next scheduled time would swallow that one.
  deadline=$((SECONDS + $(seconds_until_next_run) - 60))
  until dump_database; do
    notify_if_stale securo-db sql.gz sound \
      'No good database backup for more than 36 hours. Open OrbStack and start Lovenest, or see backups/backup.log.'
    if [ $((SECONDS + RETRY_SECONDS)) -ge "$deadline" ]; then
      log "ERROR: backup $TS gave up, no database dump before the $UNTIL run. Last: $why"
      exit 1
    fi
    if [ "$why" != "$said" ]; then
      log "ERROR: $why. Trying again every $RETRY_SECONDS seconds until $UNTIL"
      said=$why
    fi
    pause "$RETRY_SECONDS"
  done
  archive_files || status=1
  rotate_dumps

  if [ "$status" -ne 0 ]; then
    log "ERROR: backup $TS has the database dump, but an archive failed (see above)"
    exit 1
  fi
  log "backup $TS done"
}

main "$@"
