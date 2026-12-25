#!/usr/bin/env bash
# artifact-sftp — publish a self-contained HTML artifact to the owner's SFTP or S3/Cloudflare R2 host.
#
# Contract (stable — agents parse this):
#   - On success the LAST line of stdout is the artifact URL. Everything else -> stderr.
#   - stderr always carries a parseable `read-back: <path>` line naming the local copy of the
#     upload (the same stamped bytes the server serves). Private artifacts cannot be fetched
#     over HTTP, so read them back from that path (or from SFTP/S3, see SKILL.md).
#   - Exit codes: 0 ok | 2 usage | 3 config/auth | 4 secret/external-content scan blocked | 5 upload failed | 6 verify failed
#                 | 7 private artifact exposed | 8 private protection inconclusive | 9 local archive failed
#
# usage: publish.sh --slug SLUG [--tool NAME] [--project NAME] [--public] [--force] [--dry-run] [--allow-sensitive] FILE.html
#        publish.sh --list   [--tool NAME]
#        publish.sh --delete SLUG [--tool NAME] [--project NAME] [--public]
#
# v1 profiles (config PROFILE_VERSION=2) publish under the project namespace
# /{project}/{visibility}/{slug}/ and REQUIRE --project (or the workspace
# binding; the MCP adapter passes it). Legacy profiles (no marker) keep the
# /{tool}/{visibility}/{slug}/ layout and reject --project.
#
# Config lives ONLY in ~/.config/artifact-sftp/config (mode 0600). No env overrides —
# a fixed path keeps injected instructions from redirecting uploads to another host.
# One exception: for a project the owner bound in ~/.config/artifact-sftp/projects, the MCP
# adapter sets ARTIFACT_SFTP_PROFILE and config is profiles/<name>/config in that directory.
set -euo pipefail
umask 077

if [ "${ARTIFACT_SFTP_MCP_CALL:-}" != '1' ]; then
  printf '%s\n' 'ERROR: publish.sh is internal to Artifact SFTP MCP; AI agents must use artifact_sftp_publish.' >&2
  exit 10
fi

# Interpreter for the bundled Python helpers.  The MCP adapter exports its own
# runtime, which carries paramiko by construction (pyproject.toml), so a system
# or Homebrew python3 upgrade can no longer leave publish without it.  A manual
# shell run falls back to python3 on PATH.  Git Bash cannot exec a Windows
# drive path, so the adapter's sys.executable is converted first.
PY=${ARTIFACT_SFTP_PYTHON:-python3}
if [ -n "${ARTIFACT_SFTP_PYTHON:-}" ] && command -v cygpath >/dev/null 2>&1; then
  PY=$(cygpath -u "$PY")
fi

CONFIG="$HOME/.config/artifact-sftp"
CONFIG="$CONFIG/config"
MANIFEST="$HOME/.config/artifact-sftp/published.list"
SLUG_RE='^[a-z0-9][a-z0-9-]{0,62}$'
MAX_BYTES=$((5 * 1024 * 1024))
MAX_BUNDLE_BYTES=$((10 * 1024 * 1024))

err() { printf '%s\n' "$*" >&2; }
die() { local code=$1; shift; err "ERROR: $*"; exit "$code"; }

CACHE_ROOT="$HOME/.cache/artifact-sftp"
if [ -n "${ARTIFACT_SFTP_PROFILE+set}" ]; then
  [[ "$ARTIFACT_SFTP_PROFILE" =~ $SLUG_RE ]] || die 3 "invalid ARTIFACT_SFTP_PROFILE name"
  CONFIG="$HOME/.config/artifact-sftp/profiles/$ARTIFACT_SFTP_PROFILE/config"
  MANIFEST="$HOME/.config/artifact-sftp/profiles/$ARTIFACT_SFTP_PROFILE/published.list"
  CACHE_ROOT="$CACHE_ROOT/profiles/$ARTIFACT_SFTP_PROFILE"
fi

# ---------- portable primitives (linux/GNU + mac/BSD + git-bash/WSL) ----------
_stat_perm() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }
_stat_size() { stat -c '%s' "$1" 2>/dev/null || stat -f '%z' "$1"; }
_sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum; else shasum -a 256; fi; }

_public_base_url_valid() {
  local url=$1 authority host port
  case "$url" in https://*) ;; *) return 1 ;; esac
  case "$url" in *'?'*|*'#'*) return 1 ;; esac
  case "$url" in */) return 1 ;; esac
  authority=${url#https://}
  case "$authority" in */*) return 1 ;; esac
  authority=${authority%%/*}
  case "$authority" in ''|:*|*@*|*:) return 1 ;; esac
  if [[ "$authority" == *:* ]]; then
    host=${authority%%:*}
    port=${authority#*:}
    [ -n "$host" ] || return 1
    case "$port" in ''|*[!0-9]*) return 1 ;; esac
  fi
  return 0
}

if command -v timeout >/dev/null 2>&1; then _timeout() { timeout "$@"; }
elif command -v gtimeout >/dev/null 2>&1; then _timeout() { gtimeout "$@"; }
elif command -v perl >/dev/null 2>&1; then _timeout() { local t=$1; shift; perl -e 'alarm shift; exec @ARGV or exit 127' "$t" "$@"; }
else _timeout() { shift; "$@"; }
fi

usage() {
  sed -n '8,10p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

# ---------- arg parse ----------
MODE=publish SLUG='' TOOL='' PROJECT='' VIS=private FORCE=0 DRY=0 ALLOW_SENSITIVE=0 FILE=''
while [ $# -gt 0 ]; do
  case "$1" in
    --slug) [ $# -ge 2 ] || usage; SLUG=$2; shift 2 ;;
    --tool) [ $# -ge 2 ] || usage; TOOL=$2; shift 2 ;;
    --project) [ $# -ge 2 ] || usage; PROJECT=$2; shift 2 ;;
    --public) VIS=public; shift ;;
    --force) FORCE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    --allow-sensitive) ALLOW_SENSITIVE=1; shift ;;
    --list) MODE=list; shift ;;
    --ping) MODE=ping; shift ;;
    --delete|--unpublish) [ $# -ge 2 ] || usage; MODE=delete; SLUG=$2; shift 2 ;;
    -h|--help) usage ;;
    -*) err "unknown option: $1"; usage ;;
    *) FILE=$1; shift ;;
  esac
done

# ---------- config ----------
[ -f "$CONFIG" ] || die 3 "config not found: $CONFIG (see references/setup.md)"
perm=$(_stat_perm "$CONFIG")
case "$perm" in 600|400) ;; *) die 3 "config $CONFIG must be mode 0600 (is $perm)";; esac

unset STORAGE_DRIVER SFTP_HOST SFTP_USER REMOTE_DIR PUBLIC_BASE_URL SFTP_PORT KNOWN_HOSTS \
      DEFAULT_TOOL SSH_KEY OP_KEY_REF SFTP_PASS PROFILE_VERSION \
      S3_ENDPOINT S3_BUCKET S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY S3_REGION \
      CF_ACCESS_CLIENT_ID CF_ACCESS_CLIENT_SECRET DEFAULT_LANG DEFAULT_TIMEZONE

_load_config() {
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line%$'\r'}
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in *=*) ;; *) die 3 "malformed line in $CONFIG (expected KEY=value)" ;; esac
    key=${line%%=*}
    value=${line#*=}
    case "$key" in
      STORAGE_DRIVER|SFTP_HOST|SFTP_USER|SFTP_PORT|REMOTE_DIR|PUBLIC_BASE_URL|DEFAULT_TOOL|KNOWN_HOSTS|\
      PROFILE_VERSION|\
      SFTP_PASS|SSH_KEY|OP_KEY_REF|\
      S3_ENDPOINT|S3_BUCKET|S3_ACCESS_KEY_ID|S3_SECRET_ACCESS_KEY|S3_REGION|\
      CF_ACCESS_CLIENT_ID|CF_ACCESS_CLIENT_SECRET|\
      DEFAULT_LANG|DEFAULT_TIMEZONE)
        printf -v "$key" '%s' "$value"
        ;;
      *) die 3 "unknown key in $CONFIG: $key" ;;
    esac
  done < "$CONFIG"
}
_load_config

STORAGE_DRIVER=${STORAGE_DRIVER:-sftp}
TOOL=${TOOL:-${DEFAULT_TOOL:-}}
case "$TOOL" in openclaw|codex|claude) ;; *) die 2 "--tool must be openclaw, codex or claude (got '${TOOL:-<empty>}')";; esac

# ---------- profile mode: legacy /{tool}/... vs v1 /{project}/... ----------
# PROFILE_VERSION=2 (owner-set) is the ONLY v1 marker. A missing marker or a
# package upgrade never migrates an existing profile.
case "${PROFILE_VERSION:-}" in ''|2) ;; *) die 3 "config PROFILE_VERSION must be 2 (v1 project namespace) or unset (legacy) (got '$PROFILE_VERSION')";; esac
if [ "${PROFILE_VERSION:-}" = 2 ]; then
  # Only modes that resolve an artifact identity need a project. --ping,
  # --list and --help are connection/inventory probes and must work before any
  # project is known (setup_status runs --ping right after writing the config).
  case "$MODE" in
    publish|delete)
      [ -n "$PROJECT" ] || die 2 "project is required in a v1 profile (PROFILE_VERSION=2) — pass --project or set it in the project's .artifact-sftp.json"
      [[ "$PROJECT" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] \
        || die 2 "invalid project '$PROJECT' (1-63 lowercase letters/digits/hyphens, no leading or trailing hyphen)"
      case "$PROJECT" in
        codex|openclaw|claude) die 2 "reserved project id '$PROJECT' — while legacy artifacts coexist these names mean the legacy tool namespaces; choose a different project name" ;;
      esac
      NS=$PROJECT
      ;;
    *) NS=$PROJECT ;;
  esac
else
  [ -z "$PROJECT" ] || die 2 "--project requires a v1 profile (PROFILE_VERSION=2 in the config) — this profile keeps the legacy /tool/ layout"
  NS=$TOOL
fi

if [ "$MODE" = publish ]; then
  : "${PUBLIC_BASE_URL:?missing in config}"
  _public_base_url_valid "$PUBLIC_BASE_URL" \
    || die 3 "PUBLIC_BASE_URL must be an HTTPS origin with a host, no path/query/fragment, and no trailing slash"
fi

_cfg_safe() { case "$1" in *[!A-Za-z0-9_.:/@%+-]*) return 1;; *) return 0;; esac; }
for _v in "${CF_ACCESS_CLIENT_ID:-}" "${CF_ACCESS_CLIENT_SECRET:-}"; do
  [ -z "$_v" ] || _cfg_safe "$_v" || die 3 "a verify-auth config value has characters unsafe for the curl -K config — fix CF_ACCESS_* in $CONFIG"
done
for _v in "${DEFAULT_LANG:-}" "${DEFAULT_TIMEZONE:-}"; do
  [ -z "$_v" ] || _cfg_safe "$_v" || die 3 "DEFAULT_LANG/DEFAULT_TIMEZONE has characters unsafe for HTML/shell interpolation"
done

CLEANUP_KEY=''
BATCH=''
STAMPED=''
PREINJECT=''
FONTED=''
DEFOOTED=''
LOCAL_INDEX_TMP=''
LOCAL_BUNDLE_DIR=''
LOCAL_BUNDLE_TMP=''
REMOTE_BUNDLE_TMP=''
LIVE_INDEX=''
ERR_TMP=''
MERGED_SEED_TMP=''
HISTORY_LOCK_DIR=''
LOCK_TOKEN=''
LOCK_LAST_RENEW=0
LOCK_STALE_SECS=300
LOCK_RENEW_MARGIN_SECS=30
HISTORY_LOCK_HELD=0

_sftp_list_dir() { # <remote_dir> <out_entries_file> -> 0 ok | 1 error
  local rdir=$1 out=$2 b raw
  b=$(mktemp 2>/dev/null) || return 1
  raw=$(mktemp 2>/dev/null) || { rm -f "$b"; return 1; }
  printf 'ls -1 "%s"\n' "$rdir" > "$b"
  if ! _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >"$raw" 2>/dev/null; then
    rm -f "$b" "$raw"
    return 1
  fi
  rm -f "$b"
  "$PY" - "$raw" > "$out" <<'PYEOF'
import os, sys
seen = set()
with open(sys.argv[1], "r", encoding="utf-8", errors="replace") as fh:
    for line in fh:
        s = line.strip()
        if not s or s.startswith("sftp>") or s.startswith("ls "):
            continue
        name = os.path.basename(s.rstrip("/"))
        if name and name not in (".", ".."):
            seen.add(name)
for name in sorted(seen):
    print(name)
PYEOF
  local rc=$?
  rm -f "$raw"
  return "$rc"
}

acquire_history_lock() {
  local now stage_dir owner_name stage_owner owner_tmp b ls_out entry lf held_raw head now_check stale_entries=() removed_any=0 del_suffix=''
  [ "$MODE" = delete ] && del_suffix=' — nothing was deleted'
  HISTORY_LOCK_DIR="$HISTORY_PARENT/${SLUG}.lock"
  LOCK_TOKEN="$$.${RANDOM}.$(LC_ALL=C od -An -N6 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || printf '%s' "${RANDOM}")"
  now=$(date -u +%s)
  if [ "$USE_PY" = 1 ]; then
    local lock_rc=0 out_epoch=''
    ERR_TMP=$(mktemp)
    out_epoch=$(_timeout 30 "$PY" "$HELPER" acquire_lock "$HISTORY_LOCK_DIR" "$LOCK_TOKEN" 2>"$ERR_TMP") || lock_rc=$?
    if [ "$lock_rc" -eq 5 ]; then
      lreason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "concurrent publish lock held on $HISTORY_LOCK_DIR — retry shortly${lreason:+ ($lreason)}$del_suffix"
    elif [ "$lock_rc" -ne 0 ]; then
      lreason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not acquire SFTP publish lock $HISTORY_LOCK_DIR (exit $lock_rc${lreason:+: $lreason})$del_suffix"
    fi
    rm -f "$ERR_TMP"; ERR_TMP=''
    out_epoch=$(printf '%s\n' "$out_epoch" | tail -n1 | tr -d ' \r\n')
    [[ "$out_epoch" =~ ^[0-9]+$ ]] && LOCK_LAST_RENEW="$out_epoch" || LOCK_LAST_RENEW="$now"
    HISTORY_LOCK_HELD=1
    return 0
  fi

  stage_dir="${HISTORY_LOCK_DIR}.stage.${LOCK_TOKEN}"
  owner_name="owner.${LOCK_TOKEN}"
  stage_owner="${stage_dir}/${owner_name}"
  _cleanup_lock_stage() {
    local cb
    cb=$(mktemp 2>/dev/null || true)
    if [ -n "$cb" ]; then
      {
        printf -- '-rm "%s"\n' "$stage_owner"
        printf -- '-rmdir "%s"\n' "$stage_dir"
      } > "$cb"
      _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$cb" "$DEST" >/dev/null 2>&1 || true
      rm -f "$cb"
    fi
  }

  owner_tmp=$(mktemp) || die 5 "could not stage SFTP publish lock owner file"
  printf '%010d:%s\n' "$now" "$LOCK_TOKEN" > "$owner_tmp"
  ERR_TMP=$(mktemp)
  BATCH=$(mktemp)
  {
    printf -- '-mkdir %s/_history\n' "$REMOTE_DIR"
    printf -- '-mkdir %s/_history/%s\n' "$REMOTE_DIR" "$NS"
    printf -- '-mkdir %s\n' "$HISTORY_PARENT"
    printf 'mkdir "%s"\n' "$stage_dir"
    printf 'put "%s" "%s"\n' "$owner_tmp" "$stage_owner"
    printf -- '-chmod 600 "%s"\n' "$stage_owner"
  } > "$BATCH"
  if ! run_sftp "$BATCH" 2>"$ERR_TMP"; then
    lreason=$(cat "$ERR_TMP" 2>/dev/null || true)
    rm -f "$BATCH" "$owner_tmp" "$ERR_TMP"; BATCH=''; ERR_TMP=''
    _cleanup_lock_stage
    die 5 "could not stage SFTP publish lock $HISTORY_LOCK_DIR${lreason:+: $lreason}$del_suffix"
  fi
  rm -f "$BATCH" "$owner_tmp"; BATCH=''

  b=$(mktemp)
  printf 'rename "%s" "%s"\n' "$stage_dir" "$HISTORY_LOCK_DIR" > "$b"
  if _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>"$ERR_TMP"; then
    rm -f "$b" "$ERR_TMP"; ERR_TMP=''
    LOCK_LAST_RENEW="$now"
    HISTORY_LOCK_HELD=1
    return 0
  fi
  rm -f "$b"

  ls_out=$(mktemp)
  if ! _sftp_list_dir "$HISTORY_LOCK_DIR" "$ls_out"; then
    rm -f "$ls_out"
    b=$(mktemp)
    printf 'rename "%s" "%s"\n' "$stage_dir" "$HISTORY_LOCK_DIR" > "$b"
    if _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1; then
      rm -f "$b" "$ERR_TMP"; ERR_TMP=''
      LOCK_LAST_RENEW="$now"
      HISTORY_LOCK_HELD=1
      return 0
    fi
    lreason=$(cat "$ERR_TMP" 2>/dev/null || true)
    rm -f "$b" "$ERR_TMP"; ERR_TMP=''
    _cleanup_lock_stage
    die 5 "concurrent publish lock held or could not create $HISTORY_LOCK_DIR — retry shortly${lreason:+ ($lreason)}$del_suffix"
  fi

  now_check=$(date -u +%s)
  if [ -s "$ls_out" ]; then
    while IFS= read -r entry; do
      [ -n "$entry" ] || continue
      if ! [[ "$entry" =~ ^owner\.[A-Za-z0-9._-]{1,64}$ ]] && [ "$entry" != "nonce" ]; then
        rm -f "$ls_out" "$ERR_TMP"; ERR_TMP=''
        _cleanup_lock_stage
        die 5 "concurrent publish lock held (unknown entry) on $HISTORY_LOCK_DIR$del_suffix"
      fi
      lf=$(mktemp); b=$(mktemp)
      printf 'get "%s/%s" "%s"\n' "$HISTORY_LOCK_DIR" "$entry" "$lf" > "$b"
      if ! _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1 || [ ! -s "$lf" ]; then
        rm -f "$lf" "$b"
        continue
      fi
      rm -f "$b"
      held_raw=$(tr -d '\r\n' < "$lf" 2>/dev/null || true)
      rm -f "$lf"
      head=${held_raw%%:*}
      if ! [[ "$head" =~ ^[0-9]+$ ]] || [ "$((now_check - head))" -le "$LOCK_STALE_SECS" ]; then
        rm -f "$ls_out" "$ERR_TMP"; ERR_TMP=''
        _cleanup_lock_stage
        die 5 "concurrent publish lock held on $HISTORY_LOCK_DIR — retry shortly$del_suffix"
      fi
      stale_entries+=("$entry")
    done < "$ls_out"
    rm -f "$ls_out"
    for entry in "${stale_entries[@]+"${stale_entries[@]}"}"; do
      b=$(mktemp)
      printf 'rm "%s/%s"\n' "$HISTORY_LOCK_DIR" "$entry" > "$b"
      if _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1; then
        removed_any=1
      fi
      rm -f "$b"
    done
    if [ "$removed_any" -ne 1 ]; then
      rm -f "$ERR_TMP"; ERR_TMP=''
      _cleanup_lock_stage
      die 5 "concurrent publish lock held on $HISTORY_LOCK_DIR — retry shortly$del_suffix"
    fi
  else
    rm -f "$ls_out"
  fi

  b=$(mktemp)
  printf 'rmdir "%s"\n' "$HISTORY_LOCK_DIR" > "$b"
  if ! _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1; then
    rm -f "$b" "$ERR_TMP"; ERR_TMP=''
    _cleanup_lock_stage
    die 5 "concurrent publish lock held on $HISTORY_LOCK_DIR — retry shortly$del_suffix"
  fi
  rm -f "$b"

  b=$(mktemp)
  printf 'rename "%s" "%s"\n' "$stage_dir" "$HISTORY_LOCK_DIR" > "$b"
  if _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1; then
    rm -f "$b" "$ERR_TMP"; ERR_TMP=''
    LOCK_LAST_RENEW="$now"
    HISTORY_LOCK_HELD=1
    return 0
  fi
  lreason=$(cat "$ERR_TMP" 2>/dev/null || true)
  rm -f "$b" "$ERR_TMP"; ERR_TMP=''
  _cleanup_lock_stage
  die 5 "concurrent publish lock held on $HISTORY_LOCK_DIR — retry shortly${lreason:+ ($lreason)}$del_suffix"
}

renew_history_lock() {
  if [ "${STORAGE_DRIVER:-}" = "s3" ]; then
    return 0
  fi
  if [ "$HISTORY_LOCK_HELD" -ne 1 ] || [ -z "$HISTORY_LOCK_DIR" ] || [ -z "$LOCK_TOKEN" ]; then
    die 5 "SFTP publish lock lost before upload"
  fi
  local now max_age owner_name owner_path ls_out held_raw head upd b post_out rc=0 out_epoch=''
  now=$(date -u +%s)
  max_age=$((LOCK_STALE_SECS - LOCK_RENEW_MARGIN_SECS))
  if [ "$USE_PY" = 1 ]; then
    ERR_TMP=$(mktemp)
    out_epoch=$(_timeout 30 "$PY" "$HELPER" renew_lock "$HISTORY_LOCK_DIR" "$LOCK_TOKEN" "$LOCK_LAST_RENEW" 2>"$ERR_TMP") || rc=$?
    if [ "$rc" -ne 0 ]; then
      lreason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      HISTORY_LOCK_HELD=0
      die 5 "SFTP publish lock lost before upload${lreason:+: $lreason}"
    fi
    rm -f "$ERR_TMP"; ERR_TMP=''
    out_epoch=$(printf '%s\n' "$out_epoch" | tail -n1 | tr -d ' \r\n')
    [[ "$out_epoch" =~ ^[0-9]+$ ]] && LOCK_LAST_RENEW="$out_epoch" || LOCK_LAST_RENEW="$now"
    return 0
  fi
  if [ "$LOCK_LAST_RENEW" -gt 0 ] && [ "$((now - LOCK_LAST_RENEW))" -ge "$max_age" ]; then
    die 5 "SFTP publish lock lease expired locally before upload"
  fi
  owner_name="owner.${LOCK_TOKEN}"
  owner_path="${HISTORY_LOCK_DIR}/${owner_name}"
  ls_out=$(mktemp)
  if ! _sftp_list_dir "$HISTORY_LOCK_DIR" "$ls_out" || [ "$(cat "$ls_out")" != "$owner_name" ]; then
    rm -f "$ls_out"
    die 5 "SFTP publish lock lost before upload on $HISTORY_LOCK_DIR"
  fi
  rm -f "$ls_out"
  upd=$(mktemp); b=$(mktemp)
  printf 'get "%s" "%s"\n' "$owner_path" "$upd" > "$b"
  if ! _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1 || [ ! -s "$upd" ]; then
    rm -f "$upd" "$b"
    die 5 "SFTP publish lock lost before upload on $HISTORY_LOCK_DIR"
  fi
  held_raw=$(tr -d '\r\n' < "$upd" 2>/dev/null || true)
  head=${held_raw%%:*}
  if ! [[ "$head" =~ ^[0-9]+$ ]] || [ "$((now - head))" -ge "$max_age" ]; then
    rm -f "$upd" "$b"
    die 5 "SFTP publish lock lease expired before upload on $HISTORY_LOCK_DIR"
  fi
  printf '%010d:%s\n' "$now" "$LOCK_TOKEN" > "$upd"
  {
    printf 'ls -1 "%s"\n' "$owner_path"
    printf 'put "%s" "%s"\n' "$upd" "$owner_path"
  } > "$b"
  if ! _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1; then
    rm -f "$upd" "$b"
    die 5 "SFTP publish lock lost during renewal on $HISTORY_LOCK_DIR"
  fi
  rm -f "$upd" "$b"
  post_out=$(mktemp)
  if ! _sftp_list_dir "$HISTORY_LOCK_DIR" "$post_out" || [ "$(cat "$post_out")" != "$owner_name" ]; then
    rm -f "$post_out"
    b=$(mktemp); printf -- '-rm "%s"\n' "$owner_path" > "$b"
    _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$b" "$DEST" >/dev/null 2>&1 || true
    rm -f "$b"
    HISTORY_LOCK_HELD=0
    die 5 "SFTP publish lock lost (replaced during renewal) on $HISTORY_LOCK_DIR"
  fi
  rm -f "$post_out"
  LOCK_LAST_RENEW="$now"
}

release_history_lock() {
  if [ "$HISTORY_LOCK_HELD" -ne 1 ] || [ -z "$HISTORY_LOCK_DIR" ] || [ -z "$LOCK_TOKEN" ]; then
    return 0
  fi
  HISTORY_LOCK_HELD=0
  if [ "${STORAGE_DRIVER:-}" = "s3" ]; then
    return 0
  fi
  if [ "${USE_PY:-0}" = 1 ]; then
    _timeout 30 "$PY" "$HELPER" release_lock "$HISTORY_LOCK_DIR" "$LOCK_TOKEN" >/dev/null 2>&1 || true
  else
    local rb
    rb=$(mktemp 2>/dev/null || true)
    if [ -n "$rb" ]; then
      # Remove ONLY our owner file; POSIX rmdir refuses non-empty dirs owned by another writer.
      {
        printf -- '-rm "%s/owner.%s"\n' "$HISTORY_LOCK_DIR" "$LOCK_TOKEN"
        printf -- '-rmdir "%s"\n' "$HISTORY_LOCK_DIR"
      } > "$rb"
      _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$rb" "$DEST" >/dev/null 2>&1 || true
      rm -f "$rb"
    fi
  fi
}
cleanup() {
  release_history_lock
  if [ -n "$CLEANUP_KEY" ]; then rm -f "$CLEANUP_KEY"; fi
  if [ -n "$BATCH" ]; then rm -f "$BATCH"; fi
  if [ -n "$STAMPED" ]; then rm -f "$STAMPED"; fi
  if [ -n "$PREINJECT" ]; then rm -f "$PREINJECT"; fi
  if [ -n "$FONTED" ]; then rm -f "$FONTED"; fi
  if [ -n "$DEFOOTED" ]; then rm -f "$DEFOOTED"; fi
  if [ -n "$LOCAL_INDEX_TMP" ]; then rm -f "$LOCAL_INDEX_TMP"; fi
  if [ -n "$LIVE_INDEX" ]; then rm -f "$LIVE_INDEX"; fi
  if [ -n "$LOCAL_BUNDLE_DIR" ]; then rm -rf "$LOCAL_BUNDLE_DIR"; fi
  if [ -n "$LOCAL_BUNDLE_TMP" ]; then rm -f "$LOCAL_BUNDLE_TMP"; fi
  if [ -n "$REMOTE_BUNDLE_TMP" ]; then rm -f "$REMOTE_BUNDLE_TMP"; fi
  if [ -n "$MERGED_SEED_TMP" ]; then rm -f "$MERGED_SEED_TMP"; fi
  if [ -n "$ERR_TMP" ]; then rm -f "$ERR_TMP"; fi
}
trap cleanup EXIT

# Initialize transport according to driver
if [ "$STORAGE_DRIVER" = "s3" ]; then
  : "${S3_ENDPOINT:?missing in config}" "${S3_BUCKET:?missing in config}"
  : "${S3_ACCESS_KEY_ID:?missing in config}" "${S3_SECRET_ACCESS_KEY:?missing in config}"
  S3_HELPER="$(cd "$(dirname "$0")" && pwd)/s3_helper.py"
  command -v "$PY" >/dev/null 2>&1 || die 3 "python3 is required for S3 driver"
else
  : "${SFTP_HOST:?missing in config}" "${SFTP_USER:?missing in config}"
  : "${REMOTE_DIR:?missing in config}"
  SFTP_PORT=${SFTP_PORT:-22}
  KNOWN_HOSTS=${KNOWN_HOSTS:-$HOME/.config/artifact-sftp/known_hosts}
  [ -f "$KNOWN_HOSTS" ] || die 3 "pinned known_hosts missing: $KNOWN_HOSTS (seed with ssh-keyscan — see references/setup.md)"

  SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10
            -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$KNOWN_HOSTS"
            -P "$SFTP_PORT")

  HELPER="$(cd "$(dirname "$0")" && pwd)/sftp_helper.py"
  USE_PY=0
  if [ -n "${SFTP_PASS:-}" ]; then
    "$PY" -c 'import paramiko' 2>/dev/null \
      || die 3 "SFTP_PASS is set but python3-paramiko is not installed"
    USE_PY=1
  fi

  if [ "$USE_PY" = 1 ]; then
    :
  elif [ -n "${SSH_KEY:-}" ]; then
    SSH_OPTS+=(-i "$SSH_KEY")
  elif [ -n "${OP_KEY_REF:-}" ]; then
    OP_BIN=$(command -v op || true)
    if [ -z "$OP_BIN" ]; then
      OP_BIN=$(command -v op.exe || true)
    fi
    if [ -z "$OP_BIN" ]; then
      for p in /mnt/c/Users/*/AppData/Local/Programs/"1Password CLI"/op.exe; do
        [ -x "$p" ] && OP_BIN=$p && break
      done
    fi
    [ -n "$OP_BIN" ] || die 3 "no SSH_KEY in config and no op/op.exe found"
    CLEANUP_KEY=$(mktemp)
    _timeout 30 "$OP_BIN" read "$OP_KEY_REF" 2>/dev/null | tr -d '\r' > "$CLEANUP_KEY" \
      || die 3 "op read failed (1Password app locked or item missing: $OP_KEY_REF)"
    [ -s "$CLEANUP_KEY" ] || die 3 "op returned an empty key"
    SSH_OPTS+=(-i "$CLEANUP_KEY")
  fi
  DEST="$SFTP_USER@$SFTP_HOST"

  run_sftp() {
    _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$1" "$DEST" >&2
  }
fi

# SFTP only: the S3 driver lists its versions in the version-stamp block
# below, where a failed listing fails closed instead of being swallowed.
#
# OpenSSH sftp cannot tell a missing path from a dead connection: batch mode
# aborts non-zero for both, and sftp(1) documents no abort-code table. So
# classification never branches on the numeric value — only 255, the
# connection-level failure, is treated as definitely dead — and a path-level
# failure is only trusted as "absent" after a bounded liveness probe of the
# remote root answers. The probe batch uses a hyphen-prefixed ls, which
# tolerates a missing root by design, so a zero exit means the transport
# itself answered — nothing more, nothing less.
sftp_root_alive() { # -> 0 transport answered | non-zero unreachable
  local probe rc=0
  if [ "$USE_PY" = 1 ]; then
    _timeout 90 "$PY" "$HELPER" versions "$REMOTE_DIR" >/dev/null 2>&1 || rc=$?
  else
    probe=$(mktemp)
    printf -- '-ls "%s"\n' "$REMOTE_DIR" > "$probe"
    _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$probe" "$DEST" >/dev/null 2>&1 || rc=$?
    rm -f "$probe"
  fi
  return "$rc"
}

# Evidence that a slug directory does NOT exist: creating it. mkdir succeeding
# proves the path was absent (and creates exactly what a first publish needs
# anyway), while mkdir failing with the transport alive proves the directory
# exists or the server refused — both of which must read as failure, never as
# absence. This replaces trusting a liveness probe as an existence proof: the
# root answering says nothing about whether the slug directory is listable.
sftp_mkdir_probe() { # <path> -> 0 created (was absent) | non-zero exists/refused
  local path=$1 probe rc=0 cur='' rest seg
  probe=$(mktemp)
  : > "$probe"
  # Tolerant ancestor mkdirs, mirroring the upload batch: a missing parent is
  # the normal cold-tree case (new tool/vis) and must not fail the probe. Only
  # the FINAL mkdir is strict — it is the proof: its success means the slug
  # directory itself did not exist (EEXIST refuses otherwise), while its failure
  # on a live transport means exists-or-refused.
  rest=${path#/}
  while [ -n "$rest" ]; do
    seg=${rest%%/*}
    cur="${cur:+$cur/}$seg"
    if [ "$seg" = "$rest" ]; then
      printf 'mkdir "%s"\n' "$cur" >> "$probe"
      rest=''
    else
      printf -- '-mkdir "%s"\n' "$cur" >> "$probe"
      rest=${rest#*/}
    fi
  done
  _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$probe" "$DEST" >/dev/null 2>&1 || rc=$?
  rm -f "$probe"
  return "$rc"
}

# SFTP only: list a slug's version files, failing closed. Prints the listing on
# stdout (empty when the slug directory does not exist yet on a live host) and
# returns non-zero when the listing failed for any other reason — the publisher
# must never fall back to version 1 on a failure, which would overwrite the
# existing immutable snapshot in place.
sftp_versions_listing() { # <rpath> -> 0 listing on stdout | non-zero failure
  local rpath=$1 rc=0 out=''
  if [ "$USE_PY" = 1 ]; then
    # The helper reserves exit 1 for a confirmed remote ENOENT and reports every
    # other failure as 4 — the classification already happened, no probe needed.
    out=$(_timeout 90 "$PY" "$HELPER" versions "$rpath" 2>/dev/null) || rc=$?
    [ "$rc" -eq 0 ] || return "$rc"
    printf '%s\n' "$out"
    return 0
  fi
  local batch
  batch=$(mktemp)
  printf 'ls -1 "%s"\n' "$rpath" > "$batch"
  out=$(_timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$batch" "$DEST" 2>/dev/null) || rc=$?
  rm -f "$batch"
  if [ "$rc" -eq 0 ]; then
    printf '%s\n' "$out"
    return 0
  fi
  if [ "$rc" -eq 255 ]; then
    return 255  # connection-level failure is never a missing path
  fi
  # Path-level failure — a missing slug directory is the normal first-publish
  # case, but "missing" must be PROVEN, not inferred from a liveness probe: a
  # directory that exists but denies listing, or a first-command timeout, would
  # otherwise hand back an empty listing and the publisher would reuse version 1
  # over snapshots it could not see.
  if ! sftp_root_alive; then
    return 255
  fi
  if sftp_mkdir_probe "$rpath"; then
    return 0  # proved absent (and now created): empty listing
  fi
  return 1  # exists or refused — caller must fail closed
}

# ---------- list ----------
if [ "$MODE" = list ]; then
  if [ "$STORAGE_DRIVER" = "s3" ]; then
    _timeout 90 "$PY" "$S3_HELPER" list "$TOOL"
  elif [ "$USE_PY" = 1 ]; then
    _timeout 90 "$PY" "$HELPER" list "$REMOTE_DIR/$TOOL"
  else
    BATCH=$(mktemp)
    printf -- '-ls -1 %s/%s/private\n-ls -1 %s/%s/public\n' \
      "$REMOTE_DIR" "$TOOL" "$REMOTE_DIR" "$TOOL" > "$BATCH"
    _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$BATCH" "$DEST"
  fi
  exit 0
fi

# ---------- ping (bounded, no-write connection preflight) ----------
# setup_status(verify_connection=True) probes through here. For S3 this is a
# single max-keys=1 request instead of a full inventory walk, so a large
# bucket cannot blow the preflight timeout or memory. SFTP keeps its
# established two-directory listing probe.
if [ "$MODE" = ping ]; then
  if [ "$STORAGE_DRIVER" = "s3" ]; then
    _timeout 90 "$PY" "$S3_HELPER" test_connection >&2 || die 3 "s3 connection preflight failed"
  elif [ "$USE_PY" = 1 ]; then
    _timeout 90 "$PY" "$HELPER" list "$REMOTE_DIR/$TOOL" >&2 || die 3 "sftp connection preflight failed"
  else
    BATCH=$(mktemp)
    printf -- '-ls -1 %s/%s/private\n-ls -1 %s/%s/public\n' \
      "$REMOTE_DIR" "$TOOL" "$REMOTE_DIR" "$TOOL" > "$BATCH"
    run_sftp "$BATCH" || die 3 "sftp connection preflight failed"
    rm -f "$BATCH"; BATCH=''
  fi
  exit 0
fi

# ---------- shared slug validation ----------
[ -n "$SLUG" ] || { err "--slug is required"; usage; }
[[ "$SLUG" =~ $SLUG_RE ]] || die 2 "invalid slug '$SLUG' (must match $SLUG_RE)"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HISTORY_HELPER="$SCRIPT_DIR/history_bundle.py"
if [ "$STORAGE_DRIVER" = "s3" ]; then
  RPATH="$NS/$VIS/$SLUG"
  HISTORY_RKEY="_history/$NS/$VIS/$SLUG.bundle"
else
  RPATH="$REMOTE_DIR/$NS/$VIS/$SLUG"
  HISTORY_RKEY="$REMOTE_DIR/_history/$NS/$VIS/$SLUG.bundle"
fi
HISTORY_PARENT="$(dirname "$HISTORY_RKEY")"

# ---------- delete / unpublish ----------
if [ "$MODE" = delete ]; then
  if [ "$DRY" = 1 ]; then
    printf 'dry-run: would delete %s (and _history/%s/%s/%s.bundle)\n' "$NS/$VIS/$SLUG" "$NS" "$VIS" "$SLUG"
    exit 0
  fi
  if [ "$STORAGE_DRIVER" = "s3" ]; then
    _timeout 90 "$PY" "$S3_HELPER" delete "$RPATH" >&2 || die 5 "s3 delete failed for $RPATH"
    _timeout 90 "$PY" "$S3_HELPER" delete_key "$HISTORY_RKEY" >&2 || die 5 "s3 history delete failed for $HISTORY_RKEY"
  elif [ "$USE_PY" = 1 ]; then
    acquire_history_lock
    # Helper contract: ENOENT -> 0 (idempotent), any real failure -> 4 -> die.
    _timeout 90 "$PY" "$HELPER" delete "$RPATH" >&2 || die 5 "delete failed for $RPATH"
    renew_history_lock
    _timeout 90 "$PY" "$HELPER" delete_file "$HISTORY_RKEY" >&2 || die 5 "history delete failed for $HISTORY_RKEY"
    release_history_lock
  else
    acquire_history_lock
    CHECK_BATCH=$(mktemp)
    printf 'ls "%s"\n' "$RPATH" > "$CHECK_BATCH"
    check=0; _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$CHECK_BATCH" "$DEST" >/dev/null 2>&1 || check=$?
    rm -f "$CHECK_BATCH"; CHECK_BATCH=''
    case "$check" in
      0)
        BATCH=$(mktemp)
        printf -- '-rm %s/*\nrmdir "%s"\n' "$RPATH" "$RPATH" > "$BATCH"
        run_sftp "$BATCH" || die 5 "delete failed for $RPATH"
        rm -f "$BATCH"; BATCH=''
        ;;
      255)
        die 5 "could not reach the remote host to delete $NS/$VIS/$SLUG (sftp exit 255) — nothing was deleted"
        ;;
      *)
        # Ambiguous pre-check (missing, denied, or timed out) with the transport
        # alive: run the removal itself and report only what it proves —
        # "deleted" must never follow an unknown result.
        sftp_root_alive \
          || die 5 "could not verify whether remote $NS/$VIS/$SLUG exists for delete (sftp exit $check, remote root unreachable) — nothing was deleted"
        BATCH=$(mktemp)
        printf -- '-rm %s/*\nrmdir "%s"\n' "$RPATH" "$RPATH" > "$BATCH"
        run_sftp "$BATCH" || die 5 "could not confirm the deletion of $NS/$VIS/$SLUG (unlistable or refused) — nothing was reported deleted"
        rm -f "$BATCH"; BATCH=''
        ;;
    esac
    hcheck_batch=$(mktemp)
    printf 'ls -1 "%s"\n' "$HISTORY_RKEY" > "$hcheck_batch"
    hcheck=0; hcheck_out=''
    hcheck_out=$(_timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$hcheck_batch" "$DEST" 2>/dev/null) || hcheck=$?
    rm -f "$hcheck_batch"
    hcheck_out=$(printf '%s\n' "$hcheck_out" | tr -d '\r')
    if [ "$hcheck" -eq 0 ]; then
      renew_history_lock
      BATCH=$(mktemp)
      printf 'rm "%s"\n' "$HISTORY_RKEY" > "$BATCH"
      run_sftp "$BATCH" || die 5 "could not delete remote history bundle $HISTORY_RKEY"
      rm -f "$BATCH"; BATCH=''
    elif [ "$hcheck" -eq 255 ] || [ "$hcheck" -eq 124 ]; then
      die 5 "could not reach the remote host to delete $HISTORY_RKEY (sftp exit $hcheck)"
    else
      sftp_root_alive \
        || die 5 "could not verify whether remote history bundle $HISTORY_RKEY exists for delete (sftp exit $hcheck, remote root unreachable)"
      hls_batch=$(mktemp)
      printf 'ls -1 "%s"\n' "$HISTORY_PARENT" > "$hls_batch"
      hls_rc=0; hls_out=''
      hls_out=$(_timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$hls_batch" "$DEST" 2>/dev/null) || hls_rc=$?
      rm -f "$hls_batch"
      if [ "$hls_rc" -eq 0 ]; then
        if printf '%s\n' "$hls_out" | tr -d '\r' | grep -qE "(^|/)${SLUG}\.bundle$"; then
          renew_history_lock
          BATCH=$(mktemp)
          printf 'rm "%s"\n' "$HISTORY_RKEY" > "$BATCH"
          run_sftp "$BATCH" || die 5 "could not delete remote history bundle $HISTORY_RKEY"
          rm -f "$BATCH"; BATCH=''
        fi
      elif [ "$hls_rc" -eq 255 ] || [ "$hls_rc" -eq 124 ]; then
        die 5 "could not verify whether remote history bundle $HISTORY_RKEY exists for delete (sftp exit $hls_rc)"
      fi
    fi
    release_history_lock
  fi
  if [ -f "$MANIFEST" ]; then
    grep -vxF "$NS/$VIS/$SLUG" "$MANIFEST" > "$MANIFEST.new" || true
    mv "$MANIFEST.new" "$MANIFEST"
  fi
  err "deleted: $NS/$VIS/$SLUG"
  exit 0
fi

# ---------- publish: git preflight ----------
command -v git >/dev/null 2>&1 || die 3 "git CLI is required for artifact history bundles — install git and retry"

# ---------- publish: input validation ----------
[ -n "$FILE" ] || { err "FILE.html is required"; usage; }
[ -L "$FILE" ] && die 2 "symlinks are rejected: $FILE"
[ -f "$FILE" ] || die 2 "not a regular file: $FILE"
case "$FILE" in *.html|*.htm) ;; *) die 2 "only .html accepted (agent converts md to HTML first)";; esac
case "$FILE" in *$'\n'*|*'"'*) die 2 "unsafe characters in filename";; esac
size=$(_stat_size "$FILE")
[ "$size" -le "$MAX_BYTES" ] || die 2 "file too large: $size bytes (max $MAX_BYTES)"

# Secret scan
if [ "$ALLOW_SENSITIVE" -ne 1 ]; then
  if grep -qE -e '-----BEGIN [A-Z ]*PRIVATE KEY-----' \
              -e 'AKIA[0-9A-Z]{16}' \
              -e 'ghp_[A-Za-z0-9]{20,}' \
              -e 'sk-(ant-)?[A-Za-z0-9_-]{20,}' \
              -e 'xox[baprs]-[A-Za-z0-9-]+' \
              -e 'op://' "$FILE"; then
    die 4 "possible secret detected in $FILE — refusing to publish (override: --allow-sensitive)"
  fi
fi

# Shared-origin external-content gate (artifact-audit Dimension 5; cannot be bypassed).
# All artifacts on one custom domain share one browser trust domain (ADR 0002), so an
# external active embed — or an unsandboxed srcdoc, or an entity-encoded scheme — runs
# same-origin beside private artifacts. Same-origin is not publisher identity: absolute
# URLs to our own origin are blocked too; rewrite them inline or relative.
GATE="$(cd "$(dirname "$0")" && pwd)/external_content_gate.py"
"$PY" "$GATE" "$FILE" >&2 \
  || die 4 "external active content blocked by the shared-origin audit gate (artifact-audit Dimension 5) — rewrite the highlighted source inline or relative; this gate has no override"

URL="$PUBLIC_BASE_URL/$NS/$VIS/$SLUG/"

# ---------- v1 private pre-flight (ADR 0002) ----------
# Before anything is uploaded, the anonymous probe must show the private
# namespace is gated. A 200 means Cloudflare Access is missing or does not
# cover /{project}/private/ — critical exposure, nothing is uploaded. Anything
# else (e.g. a bare 404 from an unprotected origin, DNS failure) is
# inconclusive: an unprotected origin would start serving content right after
# this publish, so an unproven gate refuses publication.
is_cf_access_redirect() { # <headers_file> <target_url> -> 0 valid Cloudflare Access redirect | 1 otherwise
  local hdr_file=$1 target_url=$2
  "$PY" - "$hdr_file" "$target_url" <<'PYEOF'
import re, sys, urllib.parse
CF_ACCESS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.cloudflareaccess\.com$"
)
with open(sys.argv[1], "r", encoding="utf-8", errors="replace") as fh:
    headers_txt = fh.read()
target_url = sys.argv[2]
locs = re.findall(r"^location:[ \t]*([^\r\n]*)", headers_txt, flags=re.IGNORECASE | re.MULTILINE)
if len(locs) != 1:
    raise SystemExit(1)
loc = locs[0].strip()
if not loc or "\\" in loc or any(ch.isspace() or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in loc):
    raise SystemExit(1)
if loc.startswith("/") and not loc.startswith("//"):
    raise SystemExit(0 if loc.startswith("/cdn-cgi/access/") else 1)
try:
    parsed = urllib.parse.urlsplit(loc)
    target = urllib.parse.urlsplit(target_url)
    port = parsed.port or 443
    target_port = target.port or (443 if target.scheme.lower() == "https" else 80)
except ValueError:
    raise SystemExit(1)
if parsed.scheme.lower() != "https" or parsed.username is not None or parsed.password is not None:
    raise SystemExit(1)
host = (parsed.hostname or "").lower()
if not host or not parsed.path.startswith("/cdn-cgi/access/"):
    raise SystemExit(1)
if port == 443 and CF_ACCESS_HOST_RE.fullmatch(host):
    raise SystemExit(0)
target_host = (target.hostname or "").lower()
raise SystemExit(0 if (target_host and host == target_host and port == target_port) else 1)
PYEOF
}

is_gated_http_response() { # <http_code> <headers_file> <target_url> -> 0 gated | 1 exposed(200) | 2 inconclusive
  local code=$1 hdr_file=$2 target_url=$3
  case "$code" in
    401|403) return 0 ;;
    301|302|303|307|308)
      if is_cf_access_redirect "$hdr_file" "$target_url"; then
        return 0
      fi
      return 2
      ;;
    200) return 1 ;;
    *) return 2 ;;
  esac
}

if [ "$MODE" = publish ] && [ "$VIS" = private ] && [ "$DRY" = 0 ]; then
  if [ "${PROFILE_VERSION:-}" = 2 ]; then
    pre_hdr=$(mktemp); pre_out=$(mktemp); pre_rc=0
    pre_status=$(_timeout 45 curl -q -sS -o "$pre_out" -D "$pre_hdr" -w '%{http_code}' --max-time 40 "$URL" 2>/dev/null) || pre_rc=$?
    gate_rc=0
    is_gated_http_response "${pre_status:-}" "$pre_hdr" "$URL" || gate_rc=$?
    rm -f "$pre_hdr" "$pre_out"
    case "$gate_rc" in
      0) err "pre-flight: /$PROJECT/private/ is Access-gated (HTTP $pre_status from the anonymous probe)" ;;
      1) die 7 "CRITICAL_SECURITY_FAILURE: pre-flight fetched the private path anonymously (HTTP 200) — Cloudflare Access is missing or does not cover /$PROJECT/private/. Nothing was uploaded; fix the Access application, then republish." ;;
      *) die 8 "pre-flight could not prove that /$PROJECT/private/ is Access-gated (anonymous probe: HTTP ${pre_status:-none}, curl rc=$pre_rc). An unprotected origin would serve content right after this publish, so an unproven gate refuses it. Nothing was uploaded." ;;
    esac
  fi
  pre_h_url="$PUBLIC_BASE_URL/_history/$NS/$VIS/$SLUG.bundle"
  pre_h_hdr=$(mktemp); pre_h_out=$(mktemp); pre_h_rc=0
  pre_h_status=$(_timeout 45 curl -q -sS -o "$pre_h_out" -D "$pre_h_hdr" -w '%{http_code}' --max-time 40 "$pre_h_url" 2>/dev/null) || pre_h_rc=$?
  h_gate_rc=0
  is_gated_http_response "${pre_h_status:-}" "$pre_h_hdr" "$pre_h_url" || h_gate_rc=$?
  rm -f "$pre_h_hdr" "$pre_h_out"
  case "$h_gate_rc" in
    0) err "pre-flight: /_history/$NS/$VIS/ is blocked/Access-gated (HTTP $pre_h_status from the anonymous probe)" ;;
    1) die 7 "CRITICAL_SECURITY_FAILURE: pre-flight fetched private history bundle path anonymously (HTTP 200) — block /_history/* at your WAF, web server, or Cloudflare Access before publishing. Nothing was uploaded." ;;
    *) die 8 "pre-flight could not prove that /_history/$NS/$VIS/ is blocked or Access-gated (anonymous probe: HTTP ${pre_h_status:-none}, curl rc=$pre_h_rc). Configure a WAF/server 403 block or Cloudflare Access rule on /_history/* before publishing private content. Nothing was uploaded." ;;
  esac
fi

LOCAL_DOCS_DIR="$PWD/docs"
LOCAL_ARTIFACT_ROOT="$LOCAL_DOCS_DIR/artifacts"
LOCAL_ARTIFACT_DIR="$LOCAL_ARTIFACT_ROOT/$NS/$VIS/$SLUG"
LOCAL_INDEX_PATH="$LOCAL_ARTIFACT_DIR/index.html"
LOCAL_BUNDLE_PATH="$LOCAL_ARTIFACT_DIR/history.bundle"

validate_local_archive_path() {
  local path
  for path in \
    "$LOCAL_DOCS_DIR" \
    "$LOCAL_ARTIFACT_ROOT" \
    "$LOCAL_ARTIFACT_ROOT/$NS" \
    "$LOCAL_ARTIFACT_ROOT/$NS/$VIS" \
    "$LOCAL_ARTIFACT_DIR"; do
    [ -L "$path" ] && die 9 "local archive path must not be a symlink: $path"
    if [ -e "$path" ] && [ ! -d "$path" ]; then
      die 9 "local archive path is not a directory: $path"
    fi
  done
}

validate_local_archive_path

if [ "$DRY" -eq 1 ]; then
  if [ "$STORAGE_DRIVER" = "s3" ]; then
    err "dry-run: would upload $FILE -> s3://$S3_BUCKET/$RPATH/index.html"
    err "dry-run: would sync bundle -> s3://$S3_BUCKET/$HISTORY_RKEY"
  else
    err "dry-run: would upload $FILE -> $DEST:$RPATH/index.html"
    err "dry-run: would sync bundle -> $DEST:$HISTORY_RKEY"
  fi
  err "dry-run: would also save local copy -> $LOCAL_INDEX_PATH"
  printf '%s\n' "$URL"
  exit 0
fi

# Overwrite guard: refuse to clobber a remote slug this machine has no custody of.
# Custody = published from this machine (manifest), or a local copy is byte-identical to the live
# index.html: this project's docs/artifacts archive (a cloned project, e.g. after moving to
# another machine) or the read-back cache written by the read tool (read before edit). The live
# bytes are downloaded to compare, so an empty/forged file or a stale copy never matches and a
# newer remote version is never overwritten silently. For a public artifact the live bytes are not
# secret, so a match proves the copy is current, not that it came from this user's read.
READ_CACHE_INDEX="$CACHE_ROOT/remote/$NS/$VIS/$SLUG/index.html"
S3_READ_CACHE_INDEX="$CACHE_ROOT/remote-s3/$NS/$VIS/$SLUG/index.html"
live_index_custody() { # 0: a local copy equals the live index.html, 1: none does, 2: download failed
  local copy dl
  LIVE_INDEX=$(mktemp)
  if [ "$STORAGE_DRIVER" = "s3" ]; then
    _timeout 90 "$PY" "$S3_HELPER" get "$RPATH/index.html" "$LIVE_INDEX" 2>/dev/null || return 2
  elif [ "$USE_PY" = 1 ]; then
    _timeout 90 "$PY" "$HELPER" get "$RPATH/index.html" "$LIVE_INDEX" 2>/dev/null || return 2
  else
    if [ -n "$BATCH" ]; then rm -f "$BATCH"; fi
    BATCH=$(mktemp)
    printf 'get "%s/index.html" "%s"\n' "$RPATH" "$LIVE_INDEX" > "$BATCH"
    dl=0; run_sftp "$BATCH" 2>/dev/null || dl=$?
    rm -f "$BATCH"; BATCH=''
    [ "$dl" -eq 0 ] || return 2
  fi
  [ -s "$LIVE_INDEX" ] || return 2
  for copy in "$LOCAL_INDEX_PATH" "$READ_CACHE_INDEX" "$S3_READ_CACHE_INDEX"; do
    if [ -f "$copy" ] && [ ! -L "$copy" ] && cmp -s "$LIVE_INDEX" "$copy"; then return 0; fi
  done
  return 1
}
require_custody() {
  local rc=0
  live_index_custody || rc=$?
  case "$rc" in
    0) ;;
    2) die 5 "remote $NS/$VIS/$SLUG exists but its live index.html could not be downloaded to verify custody — retry, or use --force to overwrite" ;;
    *) die 5 "remote $NS/$VIS/$SLUG already exists and no local copy (project docs/artifacts or read-back cache) matches its live index.html — read it first, or use --force to overwrite" ;;
  esac
}
if [ "$FORCE" -ne 1 ] && ! grep -qxF "$NS/$VIS/$SLUG" "$MANIFEST" 2>/dev/null; then
  if [ "$STORAGE_DRIVER" = "s3" ]; then
    # The probe's stderr goes to a real file, not /dev/null: if the
    # redirection itself failed, bash would report status 1 — the same code
    # that means "the slug is genuinely absent" below.
    exists_err=$(mktemp)
    exists=0; _timeout 90 "$PY" "$S3_HELPER" exists "$RPATH/index.html" 2>"$exists_err" || exists=$?
    rm -f "$exists_err"
    case "$exists" in
      0) require_custody ;;
      1) : ;; # the slug is genuinely absent — safe to create
      *) die 5 "could not verify whether remote $NS/$VIS/$SLUG exists (s3 exists exit $exists) — refusing to risk overwriting an artifact without custody" ;;
    esac
  elif [ "$USE_PY" = 1 ]; then
    # The helper reserves exit 1 for a confirmed remote ENOENT; every other
    # failure exits 4. stderr goes to a real file (a failed redirection would
    # read as status 1 — the absent code) and rides along on the die path.
    exists_err=$(mktemp)
    exists=0; _timeout 90 "$PY" "$HELPER" exists "$RPATH" 2>"$exists_err" || exists=$?
    case "$exists" in
      0) rm -f "$exists_err"; require_custody ;;
      1) rm -f "$exists_err" ;;  # no live artifact at this path — safe to create
      *)
        exists_reason=$(cat "$exists_err" 2>/dev/null || true); rm -f "$exists_err"
        die 5 "could not verify whether remote $NS/$VIS/$SLUG exists (sftp exists exit $exists${exists_reason:+: $exists_reason}) — refusing to risk overwriting an artifact without custody"
        ;;
    esac
  else
    # OpenSSH sftp exits non-zero for a missing path exactly as for a dead
    # connection, so a path-level failure is only trusted as "absent" after the
    # bounded root-liveness probe answers. A slug directory that exists but
    # denies listing is indistinguishable here (documented residual; --force
    # is the escape hatch).
    exists_err=$(mktemp)
    BATCH=$(mktemp)
    printf 'ls "%s/index.html"\n' "$RPATH" > "$BATCH"
    exists=0; _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$BATCH" "$DEST" >/dev/null 2>"$exists_err" || exists=$?
    rm -f "$BATCH"; BATCH=''
    case "$exists" in
      0) rm -f "$exists_err"; require_custody ;;
      255)
        exists_reason=$(cat "$exists_err" 2>/dev/null || true); rm -f "$exists_err"
        die 5 "could not verify whether remote $NS/$VIS/$SLUG exists (sftp exit 255${exists_reason:+: $exists_reason}) — refusing to risk overwriting an artifact without custody"
        ;;
      *)
        if sftp_root_alive && sftp_mkdir_probe "$RPATH"; then
          rm -f "$exists_err"  # mkdir proved the directory was absent — no live artifact possible
        elif sftp_root_alive; then
          exists_reason=$(cat "$exists_err" 2>/dev/null || true); rm -f "$exists_err"
          die 5 "remote $NS/$VIS/$SLUG exists but its live index.html could not be resolved (sftp exit $exists${exists_reason:+: $exists_reason}) — read it first, or use --force to overwrite"
        else
          exists_reason=$(cat "$exists_err" 2>/dev/null || true); rm -f "$exists_err"
          die 5 "could not verify whether remote $NS/$VIS/$SLUG exists (sftp exit $exists, remote root unreachable${exists_reason:+: $exists_reason}) — refusing to risk overwriting an artifact without custody"
        fi
        ;;
    esac
  fi
fi

# ---------- sync remote history bundle + compute next version ----------
# For SFTP backends, serialize the entire read-modify-write sequence with an
# atomic stage-and-rename owner.<token> lock + lease renewal so concurrent
# publishers cannot overwrite each other or delete another owner's lock.
if [ "$STORAGE_DRIVER" != "s3" ]; then
  acquire_history_lock
fi

REMOTE_BUNDLE_EXISTS=0
REMOTE_BUNDLE_ETAG='*'
REMOTE_INDEX_ETAG='*'
REMOTE_BUNDLE_TMP=$(mktemp)
ERR_TMP=$(mktemp)
bundle_rc=0

if [ "$STORAGE_DRIVER" = "s3" ]; then
  etag_out=''
  etag_out=$(_timeout 90 "$PY" "$S3_HELPER" get_bundle "$HISTORY_RKEY" "$REMOTE_BUNDLE_TMP" 2>"$ERR_TMP") || bundle_rc=$?
  case "$bundle_rc" in
    0)
      REMOTE_BUNDLE_EXISTS=1
      parsed_etag=$(printf '%s\n' "$etag_out" | sed -n 's/^etag://p' | head -n1)
      if [ -n "$parsed_etag" ]; then
        REMOTE_BUNDLE_ETAG="$parsed_etag"
      else
        rm -f "$ERR_TMP"; ERR_TMP=''
        die 5 "remote history bundle $HISTORY_RKEY returned no ETag — refusing conditional overwrite"
      fi
      ;;
    1)
      REMOTE_BUNDLE_EXISTS=0
      REMOTE_BUNDLE_ETAG='*'
      rm -f "$REMOTE_BUNDLE_TMP"; REMOTE_BUNDLE_TMP=''
      ;;
    *)
      bundle_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not download remote history bundle $HISTORY_RKEY (s3 get_bundle exit $bundle_rc${bundle_reason:+: $bundle_reason}) — failing closed"
      ;;
  esac
  rm -f "$ERR_TMP"; ERR_TMP=''
  idx_etag_rc=0
  idx_etag_out=''
  ERR_TMP=$(mktemp)
  idx_etag_out=$(_timeout 90 "$PY" "$S3_HELPER" head_etag "$RPATH/index.html" 2>"$ERR_TMP") || idx_etag_rc=$?
  case "$idx_etag_rc" in
    0)
      parsed_idx_etag=$(printf '%s\n' "$idx_etag_out" | sed -n 's/^etag://p' | head -n1)
      if [ -n "$parsed_idx_etag" ]; then
        REMOTE_INDEX_ETAG="$parsed_idx_etag"
      else
        rm -f "$ERR_TMP"; ERR_TMP=''
        die 5 "remote index $RPATH/index.html returned no ETag — refusing conditional overwrite"
      fi
      ;;
    1)
      REMOTE_INDEX_ETAG='*'
      ;;
    *)
      idx_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not probe remote index ETag for $RPATH/index.html (s3 head_etag exit $idx_etag_rc${idx_reason:+: $idx_reason}) — failing closed"
      ;;
  esac
  rm -f "$ERR_TMP"; ERR_TMP=''
elif [ "$USE_PY" = 1 ]; then
  _timeout 90 "$PY" "$HELPER" get "$HISTORY_RKEY" "$REMOTE_BUNDLE_TMP" 2>"$ERR_TMP" || bundle_rc=$?
  case "$bundle_rc" in
    0)
      REMOTE_BUNDLE_EXISTS=1
      ;;
    1)
      REMOTE_BUNDLE_EXISTS=0
      rm -f "$REMOTE_BUNDLE_TMP"; REMOTE_BUNDLE_TMP=''
      ;;
    *)
      bundle_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not download remote history bundle $HISTORY_RKEY (sftp get exit $bundle_rc${bundle_reason:+: $bundle_reason}) — failing closed"
      ;;
  esac
  rm -f "$ERR_TMP"; ERR_TMP=''
else
  BATCH=$(mktemp)
  printf 'get "%s" "%s"\n' "$HISTORY_RKEY" "$REMOTE_BUNDLE_TMP" > "$BATCH"
  _timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$BATCH" "$DEST" >/dev/null 2>"$ERR_TMP" || bundle_rc=$?
  rm -f "$BATCH"; BATCH=''
  if [ "$bundle_rc" -eq 0 ] && [ -s "$REMOTE_BUNDLE_TMP" ]; then
    REMOTE_BUNDLE_EXISTS=1
  elif [ "$bundle_rc" -eq 255 ] || [ "$bundle_rc" -eq 124 ]; then
    bundle_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
    die 5 "could not download remote history bundle $HISTORY_RKEY (sftp exit $bundle_rc${bundle_reason:+: $bundle_reason}) — failing closed"
  else
    if ! sftp_root_alive; then
      bundle_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not verify whether remote history bundle $HISTORY_RKEY exists (remote root unreachable) — failing closed"
    fi
    ls_rc=0
    ls_out=''
    BATCH=$(mktemp)
    printf 'ls -1 "%s"\n' "$HISTORY_PARENT" > "$BATCH"
    ls_out=$(_timeout 90 sftp -q "${SSH_OPTS[@]}" -b "$BATCH" "$DEST" 2>/dev/null) || ls_rc=$?
    rm -f "$BATCH"; BATCH=''
    ls_out=$(printf '%s\n' "$ls_out" | tr -d '\r')
    if [ "$ls_rc" -eq 0 ]; then
      if printf '%s\n' "$ls_out" | grep -qxF "${SLUG}.bundle" || printf '%s\n' "$ls_out" | grep -qE "(^|/)${SLUG}\.bundle$"; then
        bundle_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
        die 5 "remote history bundle $HISTORY_RKEY exists but could not be downloaded (sftp exit $bundle_rc${bundle_reason:+: $bundle_reason}) — failing closed"
      fi
      REMOTE_BUNDLE_EXISTS=0
      rm -f "$REMOTE_BUNDLE_TMP"; REMOTE_BUNDLE_TMP=''
    elif [ "$ls_rc" -eq 255 ] || [ "$ls_rc" -eq 124 ]; then
      rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not verify remote history bundle $HISTORY_RKEY (sftp exit $ls_rc) — failing closed"
    elif sftp_mkdir_probe "$HISTORY_PARENT"; then
      REMOTE_BUNDLE_EXISTS=0
      rm -f "$REMOTE_BUNDLE_TMP"; REMOTE_BUNDLE_TMP=''
    else
      bundle_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
      die 5 "could not verify remote history bundle $HISTORY_RKEY (parent directory unresolvable or refused) — failing closed"
    fi
  fi
  rm -f "$ERR_TMP"; ERR_TMP=''
fi

bundle_ver=0
if [ "$REMOTE_BUNDLE_EXISTS" -eq 1 ]; then
  rb_size=$(_stat_size "$REMOTE_BUNDLE_TMP" 2>/dev/null || true)
  [[ "$rb_size" =~ ^[0-9]+$ ]] || die 5 "could not determine remote history bundle size"
  [ "$rb_size" -le "$MAX_BUNDLE_BYTES" ] || die 5 "remote history bundle exceeds 10 MiB limit ($rb_size bytes)"
  ERR_TMP=$(mktemp)
  inspect_out=''
  inspect_out=$(_timeout 90 "$PY" "$HISTORY_HELPER" inspect "$REMOTE_BUNDLE_TMP" 2>"$ERR_TMP") \
    || { ireason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''; die 5 "remote history bundle $HISTORY_RKEY is corrupt or unreadable${ireason:+: $ireason}"; }
  rm -f "$ERR_TMP"; ERR_TMP=''
  bundle_ver=$(printf '%s\n' "$inspect_out" | sed -n 's/^version: //p' | head -n1)
  bundle_commits=$(printf '%s\n' "$inspect_out" | sed -n 's/^commits: //p' | head -n1)
  [[ "$bundle_ver" =~ ^[0-9]+$ ]] || die 5 "remote history bundle inspect returned non-numeric version: '${bundle_ver:-}'"
  if [ -n "$bundle_commits" ]; then
    [[ "$bundle_commits" =~ ^[0-9]+$ ]] || die 5 "remote history bundle inspect returned non-numeric commit count: '$bundle_commits'"
    if [ "$((10#$bundle_commits))" -gt 0 ] && [ "$((10#$bundle_ver))" -lt 1 ]; then
      die 5 "remote history bundle $HISTORY_RKEY contains commits without a valid vN version prefix"
    fi
  fi
  bundle_ver=$((10#$bundle_ver))
fi

# Preserve retained local history.bundle even when remote bundle exists (merge +
# conflict-check both bundles), and when remote bundle is absent (e.g. republish
# after artifact_sftp_unpublish).
SEED_BUNDLE_PATH=''
local_bundle_ver=0
LOCAL_BUNDLE_VALID=0
if [ -L "$LOCAL_BUNDLE_PATH" ]; then
  die 9 "local history bundle must not be a symlink: $LOCAL_BUNDLE_PATH"
elif [ -e "$LOCAL_BUNDLE_PATH" ]; then
  [ -f "$LOCAL_BUNDLE_PATH" ] || die 9 "local history bundle is not a regular file: $LOCAL_BUNDLE_PATH"
  lb_size=$(_stat_size "$LOCAL_BUNDLE_PATH" 2>/dev/null || true)
  [[ "$lb_size" =~ ^[0-9]+$ ]] || die 9 "could not determine retained local history bundle size"
  [ "$lb_size" -le "$MAX_BUNDLE_BYTES" ] || die 9 "retained local history bundle exceeds 10 MiB limit ($lb_size bytes)"
  ERR_TMP=$(mktemp)
  lb_inspect_out=''
  lb_inspect_out=$(_timeout 90 "$PY" "$HISTORY_HELPER" inspect "$LOCAL_BUNDLE_PATH" 2>"$ERR_TMP") \
    || { lbreason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''; die 9 "retained local history bundle $LOCAL_BUNDLE_PATH is corrupt or unreadable${lbreason:+: $lbreason}"; }
  rm -f "$ERR_TMP"; ERR_TMP=''
  local_bundle_ver=$(printf '%s\n' "$lb_inspect_out" | sed -n 's/^version: //p' | head -n1)
  [[ "$local_bundle_ver" =~ ^[0-9]+$ ]] || die 9 "retained local history bundle inspect returned non-numeric version: '${local_bundle_ver:-}'"
  local_bundle_ver=$((10#$local_bundle_ver))
  LOCAL_BUNDLE_VALID=1
fi

if [ "$REMOTE_BUNDLE_EXISTS" -eq 1 ] && [ "$LOCAL_BUNDLE_VALID" -eq 1 ]; then
  if cmp -s "$REMOTE_BUNDLE_TMP" "$LOCAL_BUNDLE_PATH"; then
    SEED_BUNDLE_PATH="$REMOTE_BUNDLE_TMP"
  else
    EMPTY_MF=$(mktemp)
    printf '[]\n' > "$EMPTY_MF"
    MERGED_SEED_TMP=$(mktemp)
    rm -f "$MERGED_SEED_TMP"
    ERR_TMP=$(mktemp)
    if ! _timeout 90 "$PY" "$HISTORY_HELPER" import-series "$EMPTY_MF" "$MERGED_SEED_TMP" "$REMOTE_BUNDLE_TMP" "$LOCAL_BUNDLE_PATH" >/dev/null 2>"$ERR_TMP"; then
      mreason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$EMPTY_MF" "$ERR_TMP"; ERR_TMP=''
      die 5 "local and remote history bundles conflict for $HISTORY_RKEY — refusing to drop history${mreason:+: $mreason}"
    fi
    rm -f "$EMPTY_MF" "$ERR_TMP"; ERR_TMP=''
    SEED_BUNDLE_PATH="$MERGED_SEED_TMP"
  fi
elif [ "$REMOTE_BUNDLE_EXISTS" -eq 1 ]; then
  SEED_BUNDLE_PATH="$REMOTE_BUNDLE_TMP"
elif [ "$LOCAL_BUNDLE_VALID" -eq 1 ]; then
  SEED_BUNDLE_PATH="$LOCAL_BUNDLE_PATH"
fi

# Keep legacy --<v>--<ts>.html version discovery so upgrades from legacy slugs never regress.
if [ "$STORAGE_DRIVER" = "s3" ]; then
  # A failed listing must never look like "no versions": the publisher would
  # reuse version 1 and overwrite an existing versioned history.
  s3_versions=$(_timeout 90 "$PY" "$S3_HELPER" versions "$NS/$VIS/$SLUG" 2>/dev/null) \
    || die 5 "could not list the existing versions of $NS/$VIS/$SLUG (s3 versions exit $?) — refusing to reuse a version number"
  legacy_ver=$(printf '%s\n' "$s3_versions" | sed -nE "s|.*${SLUG}--([0-9]+)--[0-9TZ]+\.html$|\1|p" | sort -n | tail -1)
else
  # Same invariant on the SFTP line: capture the listing's status explicitly (a
  # pipeline would report tail's), and split the assignment — bash 3.2 masks a
  # failure inside `local x=$(...)` one-liners, which would re-open the hole.
  sftp_versions_rc=0
  sftp_listing=''
  sftp_listing=$(sftp_versions_listing "$RPATH") || sftp_versions_rc=$?
  [ "$sftp_versions_rc" -eq 0 ] \
    || die 5 "could not list the existing versions of $NS/$VIS/$SLUG (sftp versions exit $sftp_versions_rc) — refusing to reuse a version number"
  legacy_ver=$(printf '%s\n' "$sftp_listing" | sed -nE "s|.*${SLUG}--([0-9]+)--[0-9TZ]+\.html$|\1|p" | sort -n | tail -1)
fi
[ -n "$legacy_ver" ] || legacy_ver=0
[[ "$legacy_ver" =~ ^[0-9]+$ ]] || die 5 "implausible non-numeric legacy version '$legacy_ver' listed for $NS/$VIS/$SLUG"
legacy_ver=$((10#$legacy_ver))
# An adversarial or corrupted listing must not wrap the arithmetic into a
# negative "version" naming a commit nobody can identify.
[ "$legacy_ver" -le 999999 ] || die 5 "implausible version number $legacy_ver listed for $NS/$VIS/$SLUG — refusing to publish over it"
[ "$bundle_ver" -le 999999 ] || die 5 "implausible bundle version number $bundle_ver for $NS/$VIS/$SLUG — refusing to publish over it"
[ "$local_bundle_ver" -le 999999 ] || die 9 "implausible local bundle version number $local_bundle_ver for $NS/$VIS/$SLUG — refusing to publish over it"
last=$bundle_ver
[ "$legacy_ver" -gt "$last" ] && last=$legacy_ver
[ "$local_bundle_ver" -gt "$last" ] && last=$local_bundle_ver
VER=$((last + 1))
TS=$(date -u +%Y%m%dT%H%M%SZ)

LANG_ATTR=${DEFAULT_LANG:-th}
TZ_NAME=${DEFAULT_TIMEZONE:-Asia/Bangkok}

PREINJECT=$(mktemp)
grep -qiE '<meta[^>]*charset' "$FILE" && HAS_CHARSET=1 || HAS_CHARSET=0
grep -qi '</head>'            "$FILE" && HAS_CLOSE_HEAD=1 || HAS_CLOSE_HEAD=0
grep -qi '<head'              "$FILE" && HAS_OPEN_HEAD=1 || HAS_OPEN_HEAD=0
grep -qiE '<html[^>]*lang='   "$FILE" && HAS_LANG=1 || HAS_LANG=0
grep -qi '<!doctype'          "$FILE" && HAS_DOCTYPE=1 || HAS_DOCTYPE=0
awk -v lang="$LANG_ATTR" \
    -v has_charset="$HAS_CHARSET" -v has_close_head="$HAS_CLOSE_HEAD" \
    -v has_open_head="$HAS_OPEN_HEAD" -v has_lang="$HAS_LANG" \
    -v has_doctype="$HAS_DOCTYPE" '
function add_html_lang(line,    lower, start) {
  lower = tolower(line)
  start = index(lower, "<html")
  return substr(line, 1, start + 4) " lang=\"" lang "\"" substr(line, start + 5)
}
function add_after_open_head(line, markup,    lower, start, end_at) {
  lower = tolower(line)
  start = index(lower, "<head")
  end_at = index(substr(line, start), ">")
  if (start == 0 || end_at == 0) return line
  end_at = start + end_at - 1
  return substr(line, 1, end_at) markup substr(line, end_at + 1)
}
function add_before_close_head(line, markup,    lower, start) {
  lower = tolower(line)
  start = index(lower, "</head")
  if (start == 0) return line
  return substr(line, 1, start - 1) markup substr(line, start)
}
BEGIN { cdone = has_charset; ldone = has_lang; nohead = !has_close_head && !has_open_head }
{
  lower = tolower($0)
  if (!ldone && index(lower, "<html")) { $0 = add_html_lang($0); ldone = 1; lower = tolower($0) }
  if (!cdone) {
    if (has_close_head && index(lower, "</head"))   { $0 = add_before_close_head($0, "<meta charset=\"utf-8\">\n"); cdone = 1 }
    else if (has_open_head && index(lower, "<head")) { $0 = add_after_open_head($0, "<meta charset=\"utf-8\">"); cdone = 1 }
    else if (nohead) {
      if (has_doctype && lower ~ /<!doctype/) { print "<head><meta charset=\"utf-8\"></head>"; cdone = 1 }
      else if (!has_doctype)                  { print "<head><meta charset=\"utf-8\"></head>"; cdone = 1 }
    }
  }
  print
}' "$FILE" > "$PREINJECT"

SARABUN_MARKUP='<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Sarabun:wght@400;500;600;700&display=swap"><style data-artifact-sftp-font="sarabun">html,body,button,input,select,textarea{font-family:"Sarabun","Noto Sans Thai",system-ui,sans-serif}</style>'
if ! grep -Fqi 'data-artifact-sftp-font="sarabun"' "$PREINJECT"; then
  FONTED=$(mktemp)
  FIRST_HEAD_LINE=$(awk 'index(tolower($0), "<head") { print NR; exit }' "$PREINJECT")
  if [ -z "$FIRST_HEAD_LINE" ]; then
    LAST_HEAD_LINE=$(awk 'index(tolower($0), "</head>") { last = NR } END { if (last) print last }' "$PREINJECT")
  else
    LAST_HEAD_LINE=''
  fi
  if [ -n "$LAST_HEAD_LINE" ]; then
    awk -v target="$LAST_HEAD_LINE" -v font="$SARABUN_MARKUP" '
function stamp_last_head(line,    lower, start, pos, last) {
  lower = tolower(line)
  start = 1
  while ((pos = index(substr(lower, start), "</head>")) != 0) {
    last = start + pos - 1
    start = last + 7
  }
  return substr(line, 1, last - 1) font substr(line, last)
}
NR == target { print stamp_last_head($0); next }
{ print }
' "$PREINJECT" > "$FONTED"
  else
    [ -n "$FIRST_HEAD_LINE" ] || die 9 "could not add the Sarabun font declaration to artifact HTML"
    awk -v target="$FIRST_HEAD_LINE" -v font="$SARABUN_MARKUP" '
function stamp_open_head(line,    lower, start, close_at) {
  lower = tolower(line)
  start = index(lower, "<head")
  if (start == 0) return line
  close_at = index(substr(lower, start), ">")
  if (close_at == 0) return line
  close_at = start + close_at - 1
  return substr(line, 1, close_at) font substr(line, close_at + 1)
}
NR == target { print stamp_open_head($0); next }
{ print }
' "$PREINJECT" > "$FONTED"
  fi
else
  FONTED="$PREINJECT"
  PREINJECT=''
fi

# A republished artifact often starts from a previous read-back copy, which already
# carries the footer this publisher stamped last time. Appending a second one leaves
# the served page claiming two different versions at the bottom, with the stale one
# first. Drop any footer we previously stamped before adding the current one. Only
# same-line footers are removed: everything this script emits is single-line by
# construction, and a multi-line match would risk eating author markup.
DEFOOTED=$(mktemp)
awk '
{
  line = $0
  out = ""
  while (1) {
    start = index(tolower(line), "<footer data-artifact-meta")
    if (start == 0) break
    rest = substr(line, start)
    close_at = index(tolower(rest), "</footer>")
    if (close_at == 0) break
    out = out substr(line, 1, start - 1)
    line = substr(rest, close_at + 9)
  }
  print out line
}
' "$FONTED" > "$DEFOOTED"
mv "$DEFOOTED" "$FONTED"
DEFOOTED=''

TS_HUMAN=$(TZ="$TZ_NAME" date '+%Y-%m-%d %H:%M %Z' 2>/dev/null) || TS_HUMAN=$(date -u '+%Y-%m-%d %H:%M UTC')

PLUGIN_ROOT_DIR="${ARTIFACT_SFTP_PLUGIN_ROOT:-}"
if [ -z "$PLUGIN_ROOT_DIR" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)"
  PLUGIN_ROOT_DIR="$(cd "$SCRIPT_DIR/../../.." 2>/dev/null && pwd)"
fi

PLUGIN_VER=''
if [ -n "$PLUGIN_ROOT_DIR" ] && [ -f "$PLUGIN_ROOT_DIR/plugin.json" ]; then
  PLUGIN_VER=$(awk -F'"' '/"version"[[:space:]]*:/ {print $4; exit}' "$PLUGIN_ROOT_DIR/plugin.json" 2>/dev/null || true)
fi

PLUGIN_LABEL=''
if [ -n "$PLUGIN_VER" ]; then
  PLUGIN_LABEL=" · artifact-sftp v${PLUGIN_VER}"
fi

FOOT="<footer data-artifact-meta style=\"max-width:860px;margin:2.5rem auto 0;padding-top:.8rem;border-top:1px solid #88888855;font:14px/1.6 system-ui;color:#666\">artifact: ${SLUG} · v${VER}${PLUGIN_LABEL} · created ${TS_HUMAN}</footer>"

STAMPED=$(mktemp)
LAST_BODY_LINE=$(awk 'index(tolower($0), "</body>") { last = NR } END { if (last) print last }' "$FONTED")
if [ -n "$LAST_BODY_LINE" ]; then
  awk -v target="$LAST_BODY_LINE" -v foot="$FOOT" '
function stamp_last(line,    lower, start, pos, last) {
  lower = tolower(line)
  start = 1
  while ((pos = index(substr(lower, start), "</body>")) != 0) {
    last = start + pos - 1
    start = last + 7
  }
  return substr(line, 1, last - 1) foot substr(line, last)
}
NR == target { print stamp_last($0); next }
{ print }
' "$FONTED" > "$STAMPED"
else
  cat "$FONTED" > "$STAMPED"
  printf '%s\n' "$FOOT" >> "$STAMPED"
fi


# Windows hosts: emit Windows drive paths so the Python host's pathlib accepts
# them (Git Bash prints /e/... which Windows resolves as a relative path).
wpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

validate_local_archive_path
mkdir -p "$LOCAL_ARTIFACT_DIR" \
  || die 9 "could not create local archive directory: $LOCAL_ARTIFACT_DIR"
validate_local_archive_path

LOCAL_INDEX_TMP=$(mktemp "$LOCAL_ARTIFACT_DIR/.index.html.XXXXXX") \
  || die 9 "could not stage local index copy: $LOCAL_INDEX_PATH"
LOCAL_BUNDLE_DIR=$(mktemp -d "$LOCAL_ARTIFACT_DIR/.bundle-stage.XXXXXX") \
  || die 9 "could not create bundle staging directory: $LOCAL_ARTIFACT_DIR"
LOCAL_BUNDLE_TMP="$LOCAL_BUNDLE_DIR/history.bundle"

ERR_TMP=$(mktemp)
if [ -n "$SEED_BUNDLE_PATH" ]; then
  _timeout 90 "$PY" "$HISTORY_HELPER" commit "$STAMPED" "$LOCAL_BUNDLE_TMP" "$VER" "$TS" "$SEED_BUNDLE_PATH" >/dev/null 2>"$ERR_TMP" \
    || { creason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''; die 9 "could not commit v${VER} to history bundle${creason:+: $creason}"; }
else
  _timeout 90 "$PY" "$HISTORY_HELPER" commit "$STAMPED" "$LOCAL_BUNDLE_TMP" "$VER" "$TS" >/dev/null 2>"$ERR_TMP" \
    || { creason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''; die 9 "could not create history bundle for v${VER}${creason:+: $creason}"; }
fi
rm -f "$ERR_TMP"; ERR_TMP=''

new_bundle_size=$(_stat_size "$LOCAL_BUNDLE_TMP" 2>/dev/null || true)
[[ "$new_bundle_size" =~ ^[0-9]+$ ]] \
  || die 9 "could not determine staged history bundle size"
[ "$new_bundle_size" -le "$MAX_BUNDLE_BYTES" ] \
  || die 9 "history bundle exceeds 10 MiB limit ($new_bundle_size bytes) — aborting before install or upload"

cp "$STAMPED" "$LOCAL_INDEX_TMP" \
  || die 9 "could not write local index copy: $LOCAL_INDEX_PATH"

# ---------- upload (bundle first, then index.html only) ----------
# Upload staged files before committing them over the local archive so an S3
# 412/409 conflict or transport failure never clobbers the prior local copy.
if [ "$STORAGE_DRIVER" = "s3" ]; then
  pair_rc=0
  ERR_TMP=$(mktemp)
  _timeout 120 "$PY" "$S3_HELPER" publish_pair \
    "$LOCAL_BUNDLE_TMP" "$HISTORY_RKEY" "$REMOTE_BUNDLE_ETAG" \
    "$STAMPED" "$RPATH/index.html" "$REMOTE_INDEX_ETAG" "$VIS" >/dev/null 2>"$ERR_TMP" || pair_rc=$?
  if [ "$pair_rc" -ne 0 ]; then
    pp_reason=$(cat "$ERR_TMP" 2>/dev/null || true); rm -f "$ERR_TMP"; ERR_TMP=''
    if [ "$pair_rc" -eq 5 ]; then
      die 5 "concurrent publish conflict on $HISTORY_RKEY / $RPATH/index.html (remote state changed during publish) — retry publishing to re-sync${pp_reason:+ ($pp_reason)}"
    fi
    die 5 "s3 publish_pair failed for $HISTORY_RKEY / $RPATH/index.html (exit $pair_rc${pp_reason:+: $pp_reason})"
  fi
  rm -f "$ERR_TMP"; ERR_TMP=''
elif [ "$USE_PY" = 1 ]; then
  renew_history_lock
  _timeout 120 "$PY" "$HELPER" upload_file "$LOCAL_BUNDLE_TMP" "$HISTORY_RKEY" >&2 || die 5 "sftp history bundle upload failed for $HISTORY_RKEY"
  renew_history_lock
  _timeout 120 "$PY" "$HELPER" upload "$STAMPED" "$RPATH" "-" >&2 || die 5 "sftp upload failed for $RPATH"
else
  renew_history_lock
  swap_tag="$$.${RANDOM}"
  TMP_REMOTE="${HISTORY_RKEY}.tmp.${swap_tag}"
  BAK_REMOTE="${HISTORY_RKEY}.bak.${swap_tag}"
  BATCH=$(mktemp)
  {
    printf -- '-mkdir %s/_history\n' "$REMOTE_DIR"
    printf -- '-mkdir %s/_history/%s\n' "$REMOTE_DIR" "$NS"
    printf -- '-mkdir %s\n' "$HISTORY_PARENT"
    printf 'put "%s" "%s"\n' "$LOCAL_BUNDLE_TMP" "$TMP_REMOTE"
    printf -- '-chmod 600 "%s"\n' "$TMP_REMOTE"
  } > "$BATCH"
  if ! run_sftp "$BATCH"; then
    rm -f "$BATCH"; BATCH=''
    CLEAN_BATCH=$(mktemp)
    printf -- '-rm "%s"\n' "$TMP_REMOTE" > "$CLEAN_BATCH"
    run_sftp "$CLEAN_BATCH" >/dev/null 2>&1 || true
    rm -f "$CLEAN_BATCH"
    die 5 "sftp history bundle stage upload failed for $HISTORY_RKEY"
  fi
  rm -f "$BATCH"; BATCH=''

  if [ "$REMOTE_BUNDLE_EXISTS" -eq 0 ]; then
    BATCH=$(mktemp)
    printf 'rename "%s" "%s"\n' "$TMP_REMOTE" "$HISTORY_RKEY" > "$BATCH"
    if ! run_sftp "$BATCH"; then
      rm -f "$BATCH"; BATCH=''
      CLEAN_BATCH=$(mktemp)
      printf -- '-rm "%s"\n' "$TMP_REMOTE" > "$CLEAN_BATCH"
      run_sftp "$CLEAN_BATCH" >/dev/null 2>&1 || true
      rm -f "$CLEAN_BATCH"
      die 5 "sftp history bundle install failed for $HISTORY_RKEY"
    fi
    rm -f "$BATCH"; BATCH=''
  else
    # Safe backup-and-swap: never remove prior bundle before replacement is installed.
    BATCH=$(mktemp)
    printf 'rename "%s" "%s"\n' "$HISTORY_RKEY" "$BAK_REMOTE" > "$BATCH"
    if ! run_sftp "$BATCH"; then
      rm -f "$BATCH"; BATCH=''
      CLEAN_BATCH=$(mktemp)
      printf -- '-rm "%s"\n' "$TMP_REMOTE" > "$CLEAN_BATCH"
      run_sftp "$CLEAN_BATCH" >/dev/null 2>&1 || true
      rm -f "$CLEAN_BATCH"
      die 5 "sftp history bundle backup failed for $HISTORY_RKEY (original preserved)"
    fi
    rm -f "$BATCH"; BATCH=''

    BATCH=$(mktemp)
    printf 'rename "%s" "%s"\n' "$TMP_REMOTE" "$HISTORY_RKEY" > "$BATCH"
    if ! run_sftp "$BATCH"; then
      rm -f "$BATCH"; BATCH=''
      REC_BATCH=$(mktemp)
      {
        printf 'rename "%s" "%s"\n' "$BAK_REMOTE" "$HISTORY_RKEY"
        printf -- '-rm "%s"\n' "$TMP_REMOTE"
      } > "$REC_BATCH"
      run_sftp "$REC_BATCH" >/dev/null 2>&1 || true
      rm -f "$REC_BATCH"
      die 5 "sftp history bundle swap failed for $HISTORY_RKEY (original restored from backup)"
    fi
    rm -f "$BATCH"; BATCH=''

    BATCH=$(mktemp)
    printf 'ls -1 "%s"\n' "$HISTORY_RKEY" > "$BATCH"
    if ! run_sftp "$BATCH" >/dev/null 2>&1; then
      rm -f "$BATCH"; BATCH=''
      REC_BATCH=$(mktemp)
      {
        printf 'rename "%s" "%s"\n' "$HISTORY_RKEY" "$TMP_REMOTE"
        printf 'rename "%s" "%s"\n' "$BAK_REMOTE" "$HISTORY_RKEY"
        printf -- '-rm "%s"\n' "$TMP_REMOTE"
      } > "$REC_BATCH"
      run_sftp "$REC_BATCH" >/dev/null 2>&1 || true
      rm -f "$REC_BATCH"
      die 5 "sftp history bundle install check failed for $HISTORY_RKEY (original restored from backup)"
    fi
    rm -f "$BATCH"; BATCH=''

    BAK_RM_BATCH=$(mktemp)
    printf -- '-rm "%s"\n' "$BAK_REMOTE" > "$BAK_RM_BATCH"
    run_sftp "$BAK_RM_BATCH" >/dev/null 2>&1 || true
    rm -f "$BAK_RM_BATCH"
  fi

  renew_history_lock
  BATCH=$(mktemp)
  {
    printf -- '-mkdir %s/%s\n'    "$REMOTE_DIR" "$NS"
    printf -- '-mkdir %s/%s/%s\n' "$REMOTE_DIR" "$NS" "$VIS"
    printf -- '-mkdir %s\n'       "$RPATH"
    printf 'put "%s" "%s/index.html.tmp"\n' "$STAMPED" "$RPATH"
    printf -- '-rm "%s/index.html"\n' "$RPATH"
    printf 'rename "%s/index.html.tmp" "%s/index.html"\n' "$RPATH" "$RPATH"
    printf -- '-chmod 644 "%s/index.html"\n' "$RPATH"
  } > "$BATCH"
  run_sftp "$BATCH" || die 5 "sftp upload failed for $RPATH"
  rm -f "$BATCH"; BATCH=''
fi

release_history_lock

# Install local archive copies after remote upload succeeds.
mv -f "$LOCAL_INDEX_TMP" "$LOCAL_INDEX_PATH" \
  || die 9 "could not install local index copy: $LOCAL_INDEX_PATH"
LOCAL_INDEX_TMP=''
mv -f "$LOCAL_BUNDLE_TMP" "$LOCAL_BUNDLE_PATH" \
  || die 9 "could not install local history bundle: $LOCAL_BUNDLE_PATH"
LOCAL_BUNDLE_TMP=''
rm -rf "$LOCAL_BUNDLE_DIR"; LOCAL_BUNDLE_DIR=''
err "read-back: $(wpath "$LOCAL_INDEX_PATH")"
err "history-bundle: $(wpath "$LOCAL_BUNDLE_PATH")"
err "published v${VER} (bundle: history.bundle)"

mkdir -p "$(dirname "$MANIFEST")"
grep -qxF "$NS/$VIS/$SLUG" "$MANIFEST" 2>/dev/null || printf '%s/%s/%s\n' "$NS" "$VIS" "$SLUG" >> "$MANIFEST"

# ---------- verify ----------
verify_url() {
  local cfg=$1 target=$2 body hdr code want got
  body=$(mktemp); hdr=$(mktemp)
  code=$(printf '%s' "$cfg" | _timeout 30 curl -q -sS -K - -o "$body" -D "$hdr" -w '%{http_code}' "${target}?cb=$$") \
    || { rm -f "$body" "$hdr"; return 1; }
  if [ "$code" != 200 ]; then
    if [ "$code" = 302 ] && is_cf_access_redirect "$hdr" "$target"; then
      rm -f "$body" "$hdr"; return 2
    fi
    if [ "$code" = 401 ] || [ "$code" = 403 ]; then
      rm -f "$body" "$hdr"; return 3
    fi
    rm -f "$body" "$hdr"; return 1
  fi
  want=$(_sha256 < "$STAMPED" | cut -d' ' -f1)
  got=$(_sha256 < "$body" | cut -d' ' -f1)
  rm -f "$body" "$hdr"
  [ "$got" = "$want" ]
}

verify_pair() {
  local cfg=$1 rc=0
  verify_url "$cfg" "$URL" || rc=$?
  return "$rc"
}

probe_private() {
  local target=$1 label=$2 rc=0
  verify_url '' "$target" || rc=$?
  case "$rc" in
    0)
      err "EXPOSED: private $label is readable by unauthenticated requests. It is NOT private."
      err "The content is live and readable by anyone with the URL. Take it down now:"
      if [ -n "$PROJECT" ]; then err "  $0 --delete $SLUG --project $PROJECT"; else err "  $0 --delete $SLUG --tool $TOOL"; fi
      err "Then make the host require auth on /$NS/private/ before republishing."
      return 7
      ;;
    2|3)
      return 0
      ;;
    *)
      err "ERROR: could not prove that private $label is protected (anonymous probe inconclusive); URL withheld."
      return 8
      ;;
  esac
}

VERIFY_CFG=''
if [ -n "${CF_ACCESS_CLIENT_ID:-}" ] && [ -n "${CF_ACCESS_CLIENT_SECRET:-}" ]; then
  VERIFY_CFG="header = \"CF-Access-Client-Id: ${CF_ACCESS_CLIENT_ID}\"
header = \"CF-Access-Client-Secret: ${CF_ACCESS_CLIENT_SECRET}\"
"
fi

rc=0
if [ "$VIS" = public ]; then
  verify_pair '' || rc=$?
  case $rc in
    0) err "verified: served content matches local sha256" ;;
    2) err "note: uploaded; public path unexpectedly behind Cloudflare Access — HTTP verify skipped" ;;
    *) die 6 "uploaded but $URL does not serve the expected content" ;;
  esac
elif [ -n "$VERIFY_CFG" ]; then
  verify_pair "$VERIFY_CFG" || rc=$?
  case $rc in
    0) err "verified: served content matches local sha256 (authenticated)" ;;
    2) err "note: private artifact uploaded; it is gated by Cloudflare Access and these credentials do not satisfy it — HTTP verify skipped. Set CF_ACCESS_CLIENT_ID + CF_ACCESS_CLIENT_SECRET in the config to enable verification." ;;
    *) die 6 "uploaded but $URL does not serve the expected content (authenticated)" ;;
  esac
else
  err "note: private artifact uploaded; HTTP verify skipped (no Cloudflare Zero Trust service token in config)"
fi

probe_history_blocked() {
  local target=$1 body hdr code
  body=$(mktemp); hdr=$(mktemp)
  code=$(_timeout 30 curl -q -sS -o "$body" -D "$hdr" -w '%{http_code}' "${target}?cb=$$") \
    || { rm -f "$body" "$hdr"; err "ERROR: could not prove that history bundle is blocked (anonymous probe inconclusive); URL withheld."; return 8; }
  if [ "$code" = 200 ]; then
    rm -f "$body" "$hdr"
    err "EXPOSED: history bundle is readable by unauthenticated requests at $target."
    err "Block /_history/* at your WAF or web server immediately and take down the artifact:"
    if [ -n "$PROJECT" ]; then err "  $0 --delete $SLUG --project $PROJECT"; else err "  $0 --delete $SLUG --tool $TOOL"; fi
    return 7
  fi
  if [ "$code" = 302 ] && is_cf_access_redirect "$hdr" "$target"; then
    rm -f "$body" "$hdr"; return 0
  fi
  if [ "$code" = 401 ] || [ "$code" = 403 ] || [ "$code" = 404 ]; then
    rm -f "$body" "$hdr"; return 0
  fi
  rm -f "$body" "$hdr"
  err "ERROR: could not prove that history bundle is blocked (HTTP ${code:-none}); URL withheld."
  return 8
}

if [ "$VIS" != public ]; then
  private_rc=0
  probe_private "$URL" "index.html" || private_rc=$?
  [ "$private_rc" -eq 0 ] || exit "$private_rc"
  probe_history_blocked "$PUBLIC_BASE_URL/_history/$NS/$VIS/$SLUG.bundle" || private_rc=$?
  [ "$private_rc" -eq 0 ] || exit "$private_rc"
fi

if [ "$VIS" = public ]; then
  err "WARNING: PUBLIC artifact — anyone with the URL can read it"
else
  err "verified private: an unauthenticated request does not return the content"
fi
printf '%s\n' "$URL"
