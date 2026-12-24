#!/usr/bin/env bash
# Resolve an artifact-sftp URL or `read-back:` line to local archived bytes or remote SFTP/S3 fallback.
# Tier 1: Local archive resolution in the selected project's docs/artifacts/ tree (zero network I/O).
# Tier 2: Remote SFTP/S3 fetch fallback when reading cross-project, cross-machine, or private URLs.
set -euo pipefail
umask 077

if [ "${ARTIFACT_SFTP_MCP_CALL:-}" != '1' ]; then
  printf '%s\n' 'artifact-sftp-read: resolver is internal to Artifact SFTP MCP; AI agents must use artifact_sftp_read.' >&2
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

CONFIG="$HOME/.config/artifact-sftp/config"
MAX_BYTES=$((5 * 1024 * 1024))
MAX_BUNDLE_BYTES=$((10 * 1024 * 1024))
READ_BUDGET_SECS=15
READ_START_EPOCH=$(date +%s)

usage() {
  cat <<'EOF'
Usage: read-artifact.sh [--project DIR] [--cat] <artifact-url | read-back-path | archive-path>

Resolve an artifact-sftp reference to its local archive (Tier 1) or fetch it from remote storage (Tier 2).
With no option, print the absolute path on stdout. --cat streams the resolved artifact bytes instead.
EOF
}

fail() {
  local code=$1
  shift
  printf 'artifact-sftp-read: %s\n' "$*" >&2
  exit "$code"
}

CACHE_ROOT="$HOME/.cache/artifact-sftp"
if [ -n "${ARTIFACT_SFTP_PROFILE+set}" ]; then
  [[ "$ARTIFACT_SFTP_PROFILE" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || fail 3 "invalid ARTIFACT_SFTP_PROFILE name"
  CONFIG="$HOME/.config/artifact-sftp/profiles/$ARTIFACT_SFTP_PROFILE/config"
  CACHE_ROOT="$CACHE_ROOT/profiles/$ARTIFACT_SFTP_PROFILE"
fi

_stat_perm() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }
_stat_size() { stat -c '%s' "$1" 2>/dev/null || stat -f '%z' "$1"; }
if command -v timeout >/dev/null 2>&1; then _timeout() { timeout "$@"; }
elif command -v gtimeout >/dev/null 2>&1; then _timeout() { gtimeout "$@"; }
elif command -v perl >/dev/null 2>&1; then _timeout() { local t=$1; shift; perl -e 'alarm shift; exec @ARGV or exit 127' "$t" "$@"; }
else _timeout() { shift; "$@"; }
fi

project=$PWD
mode=path

while [ "$#" -gt 0 ]; do
  case "$1" in
    --project)
      [ "$#" -ge 2 ] || { usage >&2; fail 2 "--project needs a directory"; }
      project=$2
      shift 2
      ;;
    --cat)
      mode=cat
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      usage >&2
      fail 2 "unknown option: $1"
      ;;
    *)
      break
      ;;
  esac
done

[ "$#" -eq 1 ] || { usage >&2; fail 2 "provide exactly one artifact reference"; }
[ -d "$project" ] || fail 2 "project directory does not exist: $project"
project=$(cd -P "$project" && pwd)

# Windows hosts: emit Windows drive paths so the Python host's pathlib accepts
# them (Git Bash prints /e/... which Windows resolves as a relative path).
wpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }


reference=$1
case "$reference" in
  'read-back: '*) reference=${reference#read-back: } ;;
  'snapshot: '*) reference=${reference#snapshot: } ;;
esac
[ -n "$reference" ] || fail 2 "artifact reference is empty"

# Windows hosts emit drive/UNC references with backslashes (cygpath -w); MSYS
# resolves the same locations with forward slashes.
reference=${reference//\\//}

tool=''
vis=''
slug=''
target_file='index.html'
candidate=''

current_re='^/([a-z0-9][a-z0-9-]{0,62})/(private|public)/([a-z0-9][a-z0-9-]{0,62})/?$'
index_re='^/([a-z0-9][a-z0-9-]{0,62})/(private|public)/([a-z0-9][a-z0-9-]{0,62})/index\.html$'
snapshot_re='^/([a-z0-9][a-z0-9-]{0,62})/(private|public)/([a-z0-9][a-z0-9-]{0,62})/([a-z0-9][a-z0-9-]{0,62})--([1-9][0-9]*)--([0-9]{8}T[0-9]{6}Z)\.html$'

if [[ "$reference" == http://* ]]; then
  fail 2 "artifact URLs must use HTTPS: $reference"
elif [[ "$reference" == https://* ]]; then
  url_remainder=${reference#*://}
  url_path="/${url_remainder#*/}"
  url_path=${url_path%%\?*}
  url_path=${url_path%%\#*}

  if [[ "$url_path" =~ $current_re ]]; then
    tool=${BASH_REMATCH[1]}
    vis=${BASH_REMATCH[2]}
    slug=${BASH_REMATCH[3]}
    target_file="index.html"
  elif [[ "$url_path" =~ $index_re ]]; then
    tool=${BASH_REMATCH[1]}
    vis=${BASH_REMATCH[2]}
    slug=${BASH_REMATCH[3]}
    target_file="index.html"
  elif [[ "$url_path" =~ $snapshot_re ]]; then
    [ "${BASH_REMATCH[3]}" = "${BASH_REMATCH[4]}" ] \
      || fail 2 "snapshot filename does not match its artifact slug"
    tool=${BASH_REMATCH[1]}
    vis=${BASH_REMATCH[2]}
    slug=${BASH_REMATCH[3]}
    target_file="${BASH_REMATCH[4]}--${BASH_REMATCH[5]}--${BASH_REMATCH[6]}.html"
  else
    fail 2 "not an artifact-sftp URL: $reference"
  fi
  candidate="$project/docs/artifacts/$tool/$vis/$slug/$target_file"
elif [[ "$reference" = /* || "$reference" = [A-Za-z]:/* || "$reference" = //* ]]; then
  abs_re='^.*/docs/artifacts/([a-z0-9][a-z0-9-]{0,62})/(private|public)/([a-z0-9][a-z0-9-]{0,62})/(index\.html|[a-z0-9][a-z0-9-]{0,62}--[1-9][0-9]*--[0-9]{8}T[0-9]{6}Z\.html)$'
  if [[ "$reference" =~ $abs_re ]]; then
    tool=${BASH_REMATCH[1]}
    vis=${BASH_REMATCH[2]}
    slug=${BASH_REMATCH[3]}
    target_file=${BASH_REMATCH[4]}
    if [ "$target_file" != "index.html" ] && [ "${target_file%%--*}" != "$slug" ]; then
      fail 2 "snapshot filename does not match its artifact slug"
    fi
    candidate=$reference
  else
    candidate=$reference
  fi
else
  rel_re='^(docs/artifacts/)?([a-z0-9][a-z0-9-]{0,62})/(private|public)/([a-z0-9][a-z0-9-]{0,62})/(index\.html|[a-z0-9][a-z0-9-]{0,62}--[1-9][0-9]*--[0-9]{8}T[0-9]{6}Z\.html)$'
  if [[ "$reference" =~ $rel_re ]]; then
    tool=${BASH_REMATCH[2]}
    vis=${BASH_REMATCH[3]}
    slug=${BASH_REMATCH[4]}
    target_file=${BASH_REMATCH[5]}
    if [ "$target_file" != "index.html" ] && [ "${target_file%%--*}" != "$slug" ]; then
      fail 2 "snapshot filename does not match its artifact slug"
    fi
    candidate="$project/docs/artifacts/$tool/$vis/$slug/$target_file"
  else
    candidate="$project/$reference"
  fi
fi

# ==============================================================================
# Tier 1: Local-First Archive Check
# ==============================================================================
if [ -f "$candidate" ] && [ ! -L "$candidate" ]; then
  parent=$(cd -P "$(dirname "$candidate")" && pwd)
  resolved="$parent/$(basename "$candidate")"
  archive_root="$project/docs/artifacts/"
  case "$resolved" in
    "$archive_root"*)
      archive_rel=${resolved#"$archive_root"}
      archive_re='^([a-z0-9][a-z0-9-]{0,62})/(private|public)/([a-z0-9][a-z0-9-]{0,62})/(index\.html|[a-z0-9][a-z0-9-]{0,62}--[1-9][0-9]*--[0-9]{8}T[0-9]{6}Z\.html)$'
      if [[ "$archive_rel" =~ $archive_re ]]; then
        if [ "${BASH_REMATCH[4]}" != 'index.html' ] && [ "${BASH_REMATCH[4]%%--*}" != "${BASH_REMATCH[3]}" ]; then
          fail 2 "snapshot filename does not match its artifact slug"
        fi
        if [ "$mode" = cat ]; then
          cat "$resolved"
        else
          printf '%s\n' "$(wpath "$resolved")"
        fi
        exit 0
      fi
      ;;
    *)
      fail 2 "resolved path is outside this project's docs/artifacts: $resolved"
      ;;
  esac
elif [ -L "$candidate" ]; then
  fail 3 "refusing symlinked artifact archive: $candidate"
fi

# ==============================================================================
# Tier 2: Remote Fetch Fallback (SFTP or S3)
# ==============================================================================
if [ -z "$tool" ] || [ -z "$vis" ] || [ -z "$slug" ] || [ -z "$target_file" ]; then
  fail 3 "local artifact archive is unavailable: $candidate (run from the publishing project or pass --project)"
fi

if [ ! -f "$CONFIG" ]; then
  fail 3 "local artifact archive is unavailable: $candidate (and remote config is not configured at $CONFIG)"
fi

perm=$(_stat_perm "$CONFIG")
case "$perm" in 600|400) ;; *) fail 3 "config $CONFIG must be mode 0600 (is $perm)";; esac

unset STORAGE_DRIVER SFTP_HOST SFTP_USER REMOTE_DIR SFTP_PORT KNOWN_HOSTS SFTP_PASS SSH_KEY OP_KEY_REF PUBLIC_BASE_URL \
      S3_ENDPOINT S3_BUCKET S3_ACCESS_KEY_ID S3_SECRET_ACCESS_KEY S3_REGION
_load_config() {
  local line key value
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line%$'\r'}
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in *=*) ;; *) fail 3 "malformed line in $CONFIG (expected KEY=value)" ;; esac
    key=${line%%=*}
    value=${line#*=}
    case "$key" in
      STORAGE_DRIVER|SFTP_HOST|SFTP_USER|SFTP_PORT|REMOTE_DIR|KNOWN_HOSTS|SFTP_PASS|SSH_KEY|OP_KEY_REF|PUBLIC_BASE_URL|\
      S3_ENDPOINT|S3_BUCKET|S3_ACCESS_KEY_ID|S3_SECRET_ACCESS_KEY|S3_REGION)
        printf -v "$key" '%s' "$value"
        ;;
    esac
  done < "$CONFIG"
}
_load_config

STORAGE_DRIVER=${STORAGE_DRIVER:-sftp}
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)

# The cache directory encodes the driver so the MCP service can report
# correct provenance (remote_sftp vs remote_s3) for cached read-backs.
if [ "$STORAGE_DRIVER" = "s3" ]; then
  CACHE_DIR="$CACHE_ROOT/remote-s3/$tool/$vis/$slug"
else
  CACHE_DIR="$CACHE_ROOT/remote/$tool/$vis/$slug"
fi
CACHE_FILE="$CACHE_DIR/$target_file"
mkdir -p "$CACHE_DIR"

TMP_DOWNLOAD=$(mktemp "$CACHE_DIR/dl.XXXXXX")
chmod 0600 "$TMP_DOWNLOAD"
CLEANUP_KEY=''
BATCH=''
HELPER_ERR=''
SYNC_BUNDLE_TMP=''
B_BATCH=''

cleanup() {
  if [ -n "$CLEANUP_KEY" ]; then rm -f "$CLEANUP_KEY"; fi
  if [ -n "$BATCH" ]; then rm -f "$BATCH"; fi
  if [ -n "$TMP_DOWNLOAD" ]; then rm -f "$TMP_DOWNLOAD"; fi
  if [ -n "$HELPER_ERR" ]; then rm -f "$HELPER_ERR"; fi
  if [ -n "$SYNC_BUNDLE_TMP" ]; then rm -f "$SYNC_BUNDLE_TMP"; fi
  if [ -n "$B_BATCH" ]; then rm -f "$B_BATCH"; fi
}
trap cleanup EXIT

dl_rc=0

if [ "$STORAGE_DRIVER" = "s3" ]; then
  : "${S3_ENDPOINT:?missing in config}" "${S3_BUCKET:?missing in config}"
  : "${S3_ACCESS_KEY_ID:?missing in config}" "${S3_SECRET_ACCESS_KEY:?missing in config}"
  S3_HELPER="$SCRIPT_DIR/../../artifact-sftp/scripts/s3_helper.py"
  if [ -n "${ARTIFACT_SFTP_PLUGIN_ROOT:-}" ] && [ -f "$ARTIFACT_SFTP_PLUGIN_ROOT/skills/artifact-sftp/scripts/s3_helper.py" ]; then
    S3_HELPER="$ARTIFACT_SFTP_PLUGIN_ROOT/skills/artifact-sftp/scripts/s3_helper.py"
  fi
  HELPER_ERR=$(mktemp)
  _timeout 30 "$PY" "$S3_HELPER" get "$tool/$vis/$slug/$target_file" "$TMP_DOWNLOAD" 2>"$HELPER_ERR" || dl_rc=$?
else
  : "${SFTP_HOST:?missing in config}" "${SFTP_USER:?missing in config}"
  : "${REMOTE_DIR:?missing in config}"
  SFTP_PORT=${SFTP_PORT:-22}
  KNOWN_HOSTS=${KNOWN_HOSTS:-$HOME/.config/artifact-sftp/known_hosts}
  [ -f "$KNOWN_HOSTS" ] || fail 3 "pinned known_hosts missing: $KNOWN_HOSTS (see references/setup.md)"

  HELPER="$SCRIPT_DIR/../../artifact-sftp/scripts/sftp_helper.py"
  if [ -n "${ARTIFACT_SFTP_PLUGIN_ROOT:-}" ] && [ -f "$ARTIFACT_SFTP_PLUGIN_ROOT/skills/artifact-sftp/scripts/sftp_helper.py" ]; then
    HELPER="$ARTIFACT_SFTP_PLUGIN_ROOT/skills/artifact-sftp/scripts/sftp_helper.py"
  fi

  USE_PY=0
  if [ -n "${SFTP_PASS:-}" ]; then
    "$PY" -c 'import paramiko' 2>/dev/null \
      || fail 3 "SFTP_PASS is set but python3-paramiko is not installed"
    USE_PY=1
  fi

  SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=15
            -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$KNOWN_HOSTS"
            -P "$SFTP_PORT")

  if [ "$USE_PY" = 1 ]; then
    :
  elif [ -n "${SSH_KEY:-}" ]; then
    SSH_OPTS+=(-i "$SSH_KEY")
  elif [ -n "${OP_KEY_REF:-}" ]; then
    OP_BIN=$(command -v op || true)
    if [ -z "$OP_BIN" ]; then OP_BIN=$(command -v op.exe || true); fi
    [ -n "$OP_BIN" ] || fail 3 "no SSH_KEY in config and no op/op.exe found"
    CLEANUP_KEY=$(mktemp)
    _timeout 30 "$OP_BIN" read "$OP_KEY_REF" 2>/dev/null | tr -d '\r' > "$CLEANUP_KEY" \
      || fail 3 "op read failed ($OP_KEY_REF)"
    [ -s "$CLEANUP_KEY" ] || fail 3 "op returned an empty key"
    SSH_OPTS+=(-i "$CLEANUP_KEY")
  fi

  RPATH="$REMOTE_DIR/$tool/$vis/$slug/$target_file"

  if [ "$USE_PY" = 1 ]; then
    _timeout 30 "$PY" "$HELPER" get "$RPATH" "$TMP_DOWNLOAD" 2>/dev/null || dl_rc=$?
  else
    BATCH=$(mktemp)
    printf -- 'get "%s" "%s"\n' "$RPATH" "$TMP_DOWNLOAD" > "$BATCH"
    _timeout 30 sftp -q "${SSH_OPTS[@]}" -b "$BATCH" "$SFTP_USER@$SFTP_HOST" 2>/dev/null || dl_rc=$?
    rm -f "$BATCH"
    BATCH=''
  fi
fi

if [ "$dl_rc" -ne 0 ] || [ ! -s "$TMP_DOWNLOAD" ]; then
  # The S3 helper exits 1 only for a genuine 404 and 4 for a transport,
  # credential, or config failure; a timeout exits 124. Reporting any of
  # those as "not found" hides the real cause, which is the difference
  # between retrying and giving up.
  if [ "$dl_rc" -ne 1 ]; then
    reason=$(head -n1 "$HELPER_ERR" 2>/dev/null || true)
    [ -n "$reason" ] || reason="remote read failed (exit $dl_rc)"
    fail 3 "could not read $tool/$vis/$slug/$target_file from remote storage (the remote read failed, not a missing artifact): $reason"
  fi
  fail 3 "artifact not found locally in docs/artifacts nor on remote storage: $tool/$vis/$slug/$target_file"
fi

dl_size=$(_stat_size "$TMP_DOWNLOAD")
if [ "$dl_size" -gt "$MAX_BYTES" ]; then
  rm -f "$TMP_DOWNLOAD"
  fail 3 "downloaded remote artifact exceeds 5 MiB safety limit ($dl_size bytes)"
fi

mv "$TMP_DOWNLOAD" "$CACHE_FILE"
TMP_DOWNLOAD=''
chmod 0600 "$CACHE_FILE"

# Best-effort sync of the remote Git history bundle alongside index.html.
# A missing bundle (404/ENOENT), slow sync, or error must never fail or time out the HTML read.
if [ "$target_file" = 'index.html' ]; then
  elapsed=$(( $(date +%s) - READ_START_EPOCH ))
  rem=$(( READ_BUDGET_SECS - elapsed ))
  if [ "$rem" -gt 1 ]; then
    dl_cap=$rem
    [ "$dl_cap" -gt 5 ] && dl_cap=5
    SYNC_BUNDLE_TMP=$(mktemp "$CACHE_DIR/bundle.XXXXXX" 2>/dev/null || true)
    if [ -n "$SYNC_BUNDLE_TMP" ]; then
      chmod 0600 "$SYNC_BUNDLE_TMP" 2>/dev/null || true
      b_rc=0
      HISTORY_HELPER="$SCRIPT_DIR/../../artifact-sftp/scripts/history_bundle.py"
      if [ -n "${ARTIFACT_SFTP_PLUGIN_ROOT:-}" ] && [ -f "$ARTIFACT_SFTP_PLUGIN_ROOT/skills/artifact-sftp/scripts/history_bundle.py" ]; then
        HISTORY_HELPER="$ARTIFACT_SFTP_PLUGIN_ROOT/skills/artifact-sftp/scripts/history_bundle.py"
      fi
      if [ "$STORAGE_DRIVER" = "s3" ]; then
        _timeout "$dl_cap" "$PY" "$S3_HELPER" get_bundle "_history/$tool/$vis/$slug.bundle" "$SYNC_BUNDLE_TMP" >/dev/null 2>/dev/null || b_rc=$?
      elif [ "$USE_PY" = 1 ]; then
        _timeout "$dl_cap" "$PY" "$HELPER" get "$REMOTE_DIR/_history/$tool/$vis/$slug.bundle" "$SYNC_BUNDLE_TMP" >/dev/null 2>/dev/null || b_rc=$?
      else
        B_BATCH=$(mktemp 2>/dev/null || true)
        if [ -n "$B_BATCH" ]; then
          printf -- 'get "%s/_history/%s/%s/%s.bundle" "%s"\n' "$REMOTE_DIR" "$tool" "$vis" "$slug" "$SYNC_BUNDLE_TMP" > "$B_BATCH"
          _timeout "$dl_cap" sftp -q -o "ConnectTimeout=$dl_cap" "${SSH_OPTS[@]}" -b "$B_BATCH" "$SFTP_USER@$SFTP_HOST" >/dev/null 2>/dev/null || b_rc=$?
          rm -f "$B_BATCH"; B_BATCH=''
        else
          b_rc=1
        fi
      fi
      if [ "$b_rc" -eq 0 ] && [ -s "$SYNC_BUNDLE_TMP" ]; then
        b_size=$(_stat_size "$SYNC_BUNDLE_TMP" 2>/dev/null || true)
        case "$b_size" in
          ''|*[!0-9]*) rm -f "$SYNC_BUNDLE_TMP" ;;
          *)
            if [ "$b_size" -le "$MAX_BUNDLE_BYTES" ] && [ ! -d "$CACHE_DIR/history.bundle" ] && [ ! -L "$CACHE_DIR/history.bundle" ]; then
              if [ -f "$HISTORY_HELPER" ] && command -v git >/dev/null 2>&1; then
                elapsed2=$(( $(date +%s) - READ_START_EPOCH ))
                rem2=$(( READ_BUDGET_SECS - elapsed2 ))
                if [ "$rem2" -gt 0 ]; then
                  ins_cap=$rem2
                  [ "$ins_cap" -gt 3 ] && ins_cap=3
                  if _timeout "$ins_cap" "$PY" "$HISTORY_HELPER" inspect "$SYNC_BUNDLE_TMP" >/dev/null 2>/dev/null; then
                    mv -f "$SYNC_BUNDLE_TMP" "$CACHE_DIR/history.bundle" 2>/dev/null && chmod 0600 "$CACHE_DIR/history.bundle" 2>/dev/null || rm -f "$SYNC_BUNDLE_TMP"
                  else
                    rm -f "$SYNC_BUNDLE_TMP"
                  fi
                else
                  rm -f "$SYNC_BUNDLE_TMP"
                fi
              else
                mv -f "$SYNC_BUNDLE_TMP" "$CACHE_DIR/history.bundle" 2>/dev/null && chmod 0600 "$CACHE_DIR/history.bundle" 2>/dev/null || rm -f "$SYNC_BUNDLE_TMP"
              fi
            else
              rm -f "$SYNC_BUNDLE_TMP"
            fi
            ;;
        esac
      else
        rm -f "$SYNC_BUNDLE_TMP"
      fi
      SYNC_BUNDLE_TMP=''
    fi
  fi
fi

if [ "$mode" = cat ]; then
  cat "$CACHE_FILE"
else
  printf '%s\n' "$(wpath "$CACHE_FILE")"
fi
