#!/usr/bin/env bash
# Offline self-check for publish.sh — mocks sftp/curl via PATH shim; no network, no real config touched.
# Runs against a throwaway HOME so the real ~/.config/artifact-sftp is never read or written.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
PUB="$SCRIPT_DIR/publish.sh"
HELPER="$SCRIPT_DIR/sftp_helper.py"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

direct_rc=0
env -u ARTIFACT_SFTP_MCP_CALL bash "$PUB" --help >"$WORK/direct.out" 2>"$WORK/direct.err" || direct_rc=$?
[ "$direct_rc" -eq 10 ] && grep -Fq 'Artifact SFTP MCP' "$WORK/direct.err" \
  && echo "PASS direct publish script is rejected outside MCP" \
  || { echo "FAIL: direct publish script bypass was not rejected" >&2; exit 1; }
direct_helper_rc=0
env -u ARTIFACT_SFTP_MCP_CALL python3 "$HELPER" >"$WORK/direct-helper.out" 2>"$WORK/direct-helper.err" || direct_helper_rc=$?
[ "$direct_helper_rc" -eq 10 ] && grep -Fq 'Artifact SFTP MCP' "$WORK/direct-helper.err" \
  && echo "PASS direct password transport is rejected outside MCP" \
  || { echo "FAIL: direct password transport bypass was not rejected" >&2; exit 1; }
export ARTIFACT_SFTP_MCP_CALL=1
# Hermetic: cases that want the adapter interpreter set it explicitly.
unset ARTIFACT_SFTP_PYTHON

# Sandbox HOME + mock bins
export HOME="$WORK/home"
export MOCK_LOCK_ROOT="$WORK/mock-lock-fs"
mkdir -p "$HOME/.config/artifact-sftp" "$WORK/bin" "$WORK/project" "$MOCK_LOCK_ROOT"
cat > "$WORK/bin/sftp" <<'EOF'
#!/usr/bin/env bash
# Offline sftp double. Classification is by batch CONTENT, never by exit-code
# numerics: publish.sh's root-liveness probe is a single `-ls "<REMOTE_DIR>"`
# line, the existence probe `ls "<slug>/index.html"`, the version listing
# `ls -1 "<slug>"`, and the delete check `ls "<slug>"`. MOCK_SFTP_EXIT
# (transport dead: EVERY invocation fails, probes included) takes precedence
# over everything; per-path knobs come next; the defaults keep the
# "root answers, slug absent" world the original suite was written against.
batch='' prev=''
for a in "$@"; do [ "$prev" = "-b" ] && batch=$a; prev=$a; done
{ echo "mock-sftp $*"; [ -n "$batch" ] && cat "$batch"; } >> "${MOCK_LOG:?}"
[ -n "${MOCK_SFTP_EXIT:-}" ] && exit "$MOCK_SFTP_EXIT"
# 2. Backend-neutral lock fs mock: when MOCK_LOCK_ROOT is set, execute *.lock*
# batch operations against a real POSIX directory so rename/EEXIST/rmdir ENOTEMPTY
# semantics are enforced authentically in offline tests.
if [ -n "$batch" ]; then
  # capture the last uploaded HTML body (ignore lock owner/nonce uploads so public verify sees index.html)
  src=$(sed -n 's/^put "\([^"]*\)" "\([^"]*\)".*/\1|\2/p' "$batch" | tail -1)
  if [ -n "$src" ]; then
    p_src=${src%%|*}; p_dst=${src#*|}
    case "$p_dst" in
      *.lock*/owner.*|*.lock/nonce) ;;
      *) [ -n "$p_src" ] && cp "$p_src" "${MOCK_LAST_PUT:?}" ;;
    esac
  fi
  if [ -n "${MOCK_LOCK_ROOT:-}" ] && grep -qE '\.lock(/|\.stage\.|"|$)' "$batch"; then
    python3 - "$batch" "$MOCK_LOCK_ROOT" <<'PYLOCK'
import errno, os, re, shutil, sys
batch_path, root = sys.argv[1], sys.argv[2]
os.makedirs(root, exist_ok=True)

def map_path(rpath):
    rel = rpath.strip("/").replace("..", "")
    return os.path.join(root, rel)

force_fail = os.environ.get("MOCK_LOCK_EXIT", "")
with open(batch_path, "r", encoding="utf-8") as fh:
    lines = [ln.strip() for ln in fh if ln.strip()]

for line in lines:
    ignore = line.startswith("-")
    cmd_line = line[1:] if ignore else line
    rc = 0
    if force_fail and ("rename " in cmd_line or ".lock" in cmd_line) and not cmd_line.startswith("mkdir ") and not cmd_line.startswith("put "):
        rc = int(force_fail) if force_fail.isdigit() else 1
    else:
        m = re.fullmatch(r'mkdir "?([^"]+)"?', cmd_line)
        if m:
            p = map_path(m.group(1))
            try:
                if ignore:
                    os.makedirs(p, exist_ok=True)
                else:
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    os.mkdir(p)
            except OSError:
                rc = 1
        elif (m := re.fullmatch(r'put "([^"]+)" "([^"]+)"', cmd_line)):
            src, dst = m.group(1), map_path(m.group(2))
            if not os.path.isdir(os.path.dirname(dst)) or not os.path.isfile(src):
                rc = 1
            else:
                shutil.copyfile(src, dst)
        elif (m := re.fullmatch(r'get "([^"]+)" "([^"]+)"', cmd_line)):
            src, dst = map_path(m.group(1)), m.group(2)
            if not os.path.isfile(src):
                rc = 1
            else:
                shutil.copyfile(src, dst)
        elif (m := re.fullmatch(r'rename "([^"]+)" "([^"]+)"', cmd_line)):
            src, dst = map_path(m.group(1)), map_path(m.group(2))
            # Match OpenSSH sftp-server: refuse rename if destination already exists (even if empty dir).
            if not os.path.exists(src) or os.path.exists(dst):
                rc = 1
            else:
                os.rename(src, dst)
        elif (m := re.fullmatch(r'rm "([^"]+)"', cmd_line)):
            p = map_path(m.group(1))
            try:
                os.unlink(p)
            except OSError:
                rc = 1
        elif (m := re.fullmatch(r'rmdir "([^"]+)"', cmd_line)):
            p = map_path(m.group(1))
            try:
                os.rmdir(p)
            except OSError:
                rc = 1
        elif (m := re.fullmatch(r'ls -1 "([^"]+)"', cmd_line)):
            raw = m.group(1)
            p = map_path(raw)
            if os.path.isdir(p):
                for name in sorted(os.listdir(p)):
                    print(f"{raw.rstrip('/')}/{name}")
            elif os.path.isfile(p):
                print(raw)
            else:
                rc = 1
        elif (m := re.fullmatch(r'chmod [0-9]+ "([^"]+)"', cmd_line)):
            rc = 0
        else:
            rc = 0
    if rc != 0 and not ignore:
        sys.exit(rc)
if os.environ.get("MOCK_SWAP_LOCK_DIR") and any("owner." in ln and ln.startswith("put ") for ln in lines):
    # Optional hook: simulate another owner replacing the lock dir right after stage/put.
    swap_dir = os.environ["MOCK_SWAP_LOCK_DIR"]
    target_lock = map_path(swap_dir)
    if os.path.isdir(target_lock):
        for fn in os.listdir(target_lock):
            os.unlink(os.path.join(target_lock, fn))
        with open(os.path.join(target_lock, "owner.foreign"), "w", encoding="utf-8") as fh:
            import time as _t
            fh.write(f"{int(_t.time()):010d}:foreign\n")
sys.exit(0)
PYLOCK
    exit $?
  fi
  # download batch ("get <remote> <local>"): serve MOCK_REMOTE_BUNDLE or MOCK_REMOTE_INDEX
  rsrc=$(sed -n 's/^get "\([^"]*\)" "[^"]*".*/\1/p' "$batch" | tail -1)
  dst=$(sed -n 's/^get "[^"]*" "\([^"]*\)".*/\1/p' "$batch" | tail -1)
  if [ -n "$dst" ]; then
    case "$rsrc" in
      *.lock*/owner.*|*.lock/nonce)
        exit 1
        ;;
      *.bundle)
        if [ -n "${MOCK_REMOTE_BUNDLE:-}" ] && [ -f "$MOCK_REMOTE_BUNDLE" ]; then
          cp "$MOCK_REMOTE_BUNDLE" "$dst"
          exit 0
        fi
        exit "${MOCK_BUNDLE_GET_EXIT:-1}"
        ;;
      *)
        if [ -n "${MOCK_REMOTE_INDEX:-}" ]; then cp "$MOCK_REMOTE_INDEX" "$dst"; fi
        ;;
    esac
  fi
  first=$(head -n1 "$batch")
  # absence-evidence probe: tolerant ancestor -mkdir lines + ONE strict final
  # mkdir — keyed on content, because the probe's first line is an ancestor.
  grep -q '^rename ".*\.lock\.stage\.' "$batch" && exit "${MOCK_LOCK_EXIT:-0}"
  grep -q '^mkdir ".*\.lock' "$batch" && exit "${MOCK_LOCK_EXIT:-0}"
  grep -q '^mkdir "' "$batch" && exit "${MOCK_MKDIR_EXIT:-0}"
  case "$first" in
    '-ls "'*) exit "${MOCK_ROOT_LS_EXIT:-0}" ;;  # root liveness probe
    '-rm '*) exit "${MOCK_RM_EXIT:-0}" ;;        # removal batch (delete)
    'rm "'*) exit "${MOCK_HISTORY_RM_EXIT:-0}" ;; # strict history removal
    'ls -1 "'*)
      case "$first" in
        *'/_history/'*'.bundle"'*)
          exit "${MOCK_HISTORY_FILE_LS_EXIT:-0}"
          ;;
        *'/_history/'*)
          if [ -n "${MOCK_HISTORY_LISTING:-}" ] && [ -f "$MOCK_HISTORY_LISTING" ]; then
            cat "$MOCK_HISTORY_LISTING"
            exit 0
          fi
          exit "${MOCK_HISTORY_LS_EXIT:-1}"
          ;;
        *)
          # version listing: an existing slug lists fine; a missing one fails
          if [ "${MOCK_REMOTE_EXISTS_EXIT:-1}" -eq 0 ]; then
            if [ -n "${MOCK_VERSIONS_LISTING:-}" ] && [ -f "$MOCK_VERSIONS_LISTING" ]; then
              cat "$MOCK_VERSIONS_LISTING"
            fi
            exit "${MOCK_VERSIONS_EXIT:-0}"
          fi
          exit "${MOCK_VERSIONS_EXIT_MISSING:-1}"
          ;;
      esac
      ;;
    'ls "'*)
      case "$first" in
        *'/index.html"'*) exit "${MOCK_REMOTE_EXISTS_EXIT:-1}" ;;  # existence probe
        *) exit "${MOCK_DIR_EXISTS_EXIT:-${MOCK_REMOTE_EXISTS_EXIT:-1}}" ;;  # delete check
      esac
      ;;
  esac
fi
exit 0
EOF
cat > "$WORK/bin/curl" <<'EOF'
#!/usr/bin/env bash
# mock curl for publish.sh verify: honours -o <body> -D <hdr> -w '%{http_code}'.
out='' hdr='' prev='' url='' curl_q=0
for a in "$@"; do
  case "$prev" in -o) out=$a ;; -D) hdr=$a ;; esac
  [ "$a" = "-q" ] && curl_q=1
  prev=$a; url=$a
done
code="${MOCK_HTTP_CODE:-200}"
src="${MOCK_CURL_BODY:-${MOCK_LAST_PUT:?}}"
# publish.sh always pipes a -K config (possibly empty). An empty config on a /private/ URL is
# the unauthenticated probe, so the mock must answer it the way a protected host would —
# otherwise every private test would read as "exposed" and the exposure test could never fail
# for a real reason. MOCK_ANON_EXPOSED=1 simulates a host that forgot to protect every path;
# MOCK_ANON_EXPOSED_TARGET= index or snapshot limits the exposure to one uploaded URL.
cfgin=''; [ -t 0 ] || cfgin=$(cat)
case "$url" in
  */_history/*)
    if [ "${MOCK_HISTORY_EXPOSED:-0}" = 1 ]; then
      code=200
    else
      code="${MOCK_HISTORY_HTTP_CODE:-403}"
    fi
    [ -n "$hdr" ] && { printf 'HTTP/2 %s \n' "$code" > "$hdr"; [ -n "${MOCK_HISTORY_LOCATION:-}" ] && printf 'location: %s\n' "$MOCK_HISTORY_LOCATION" >> "$hdr"; }
    if [ "$code" = 200 ] && [ -n "$out" ]; then printf 'bundle' > "$out"; fi
    printf '%s' "$code"; exit 0
    ;;
  */private/*)
    if [ -z "$cfgin" ]; then
      exposed=0
      # A curlrc with credentials is ambient auth unless curl is invoked with -q.
      [ "${MOCK_CURLRC_AUTH:-0}" = 1 ] && [ "$curl_q" -eq 0 ] && exposed=1
      case "${MOCK_ANON_EXPOSED_TARGET:-}" in
        index) case "$url" in */index.html\?*|*/\?*) exposed=1 ;; esac ;;
        snapshot) case "$url" in *--*.html\?*) exposed=1 ;; esac ;;
      esac
      [ "${MOCK_ANON_EXPOSED:-0}" = 1 ] && exposed=1
      if [ "$exposed" -eq 0 ]; then
        code="${MOCK_ANON_CODE:-403}"
        [ -n "$hdr" ] && printf 'HTTP/2 %s \n' "$code" > "$hdr"
        printf '%s' "$code"; exit 0
      fi
    fi
    ;;
esac
[ -n "$hdr" ] && { printf 'HTTP/2 %s \n' "$code" > "$hdr"; [ -n "${MOCK_LOCATION:-}" ] && printf 'location: %s\n' "$MOCK_LOCATION" >> "$hdr"; }
if [ -n "$out" ]; then cat "$src" > "$out"; else cat "$src"; fi
printf '%s' "$code"   # -w '%{http_code}'
EOF
chmod +x "$WORK/bin/sftp" "$WORK/bin/curl"
cat > "$WORK/bin/op.exe" <<'EOF'
#!/bin/sh
[ "${1:-}" = read ] || exit 2
printf '%s\n' 'offline-op-private-key-fixture'
EOF
chmod +x "$WORK/bin/op.exe"
export PATH="$WORK/bin:$PATH"
export MOCK_LOG="$WORK/sftp.log"
export MOCK_LAST_PUT="$WORK/last_put"

cfg="$HOME/.config/artifact-sftp/config"
cat > "$cfg" <<'EOF'
SFTP_HOST=example.invalid
SFTP_USER=artifacts
REMOTE_DIR=domains/example.invalid/public_html
PUBLIC_BASE_URL=https://example.invalid
DEFAULT_TOOL=codex
SSH_KEY=/dev/null
EOF
chmod 600 "$cfg"
touch "$HOME/.config/artifact-sftp/known_hosts"

good="$WORK/page.html"
printf '<title>t</title><p>hello</p>\n' > "$good"

# The publisher archives relative to the caller's project working directory.
cd "$WORK/project"

fails=0
expect() { # expect <exit-code> <desc> -- cmd...
  local want=$1 desc=$2; shift 3
  local got=0
  "$@" >"$WORK/out" 2>"$WORK/errout" || got=$?
  if [ "$got" -eq "$want" ]; then
    echo "PASS ($want) $desc"
  else
    echo "FAIL: $desc — want exit $want, got $got"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
  fi
}

# --- slug validation ---
expect 2 "slug with path traversal rejected"      -- bash "$PUB" --slug '../evil' "$good"
expect 2 "slug with uppercase rejected"           -- bash "$PUB" --slug 'Evil' "$good"
expect 2 "slug 64+ chars rejected"                -- bash "$PUB" --slug "$(printf 'a%.0s' {1..64})" "$good"
expect 2 "missing slug rejected"                  -- bash "$PUB" "$good"

# --- input validation ---
printf 'md' > "$WORK/nope.md"
expect 2 "non-html extension rejected"            -- bash "$PUB" --slug ok "$WORK/nope.md"
printf 'x' > "$WORK/real.html"; ln -s "$WORK/real.html" "$WORK/link.html"
expect 2 "symlink rejected"                       -- bash "$PUB" --slug ok "$WORK/link.html"
expect 2 "bad --tool rejected"                    -- bash "$PUB" --slug ok --tool bogus "$good"

# --- secret scan ---
sec="$WORK/leak.html"
printf '<pre>-----BEGIN %s PRIVATE KEY-----</pre>\n' 'RSA' > "$sec"
expect 4 "PEM private key blocked"                -- bash "$PUB" --slug ok "$sec"
# fixture assembled at runtime so repo pre-commit secret scanners don't flag this file
printf '<p>%s%s</p>\n' 'AKIA' 'ABCDEFGHIJKLMNOP' > "$sec"
expect 4 "AWS key blocked"                        -- bash "$PUB" --slug ok "$sec"
printf '<p>see op://vault/item</p>\n' > "$sec"
expect 4 "op:// reference blocked"                -- bash "$PUB" --slug ok "$sec"

# --- dry-run prints URL as last stdout line ---
out=$(bash "$PUB" --slug ok --dry-run "$good" 2>/dev/null)
if [ "$out" = "https://example.invalid/codex/private/ok/" ]; then
  echo "PASS dry-run URL contract"
else
  echo "FAIL: dry-run URL contract — got '$out'"; fails=$((fails+1))
fi
[ ! -e "$WORK/project/docs/artifacts" ] \
  && echo "PASS dry-run does not create local archive" \
  || { echo "FAIL: dry-run created local archive"; fails=$((fails+1)); }

# --- happy path (mock sftp ok; private => HTTP verify skipped) ---
: > "$MOCK_LOG"
out=$(bash "$PUB" --slug ok "$good" 2>"$WORK/errout") || { echo "FAIL: happy path exited $?"; cat "$WORK/errout"; fails=$((fails+1)); }
[ "$out" = "https://example.invalid/codex/private/ok/" ] || { echo "FAIL: happy-path URL '$out'"; fails=$((fails+1)); }
grep -q 'index.html.tmp' "$MOCK_LOG" || { echo "FAIL: no atomic tmp upload in batch"; fails=$((fails+1)); }
grep -qxF 'codex/private/ok' "$HOME/.config/artifact-sftp/published.list" || { echo "FAIL: manifest not updated"; fails=$((fails+1)); }
echo "PASS happy path (atomic upload + manifest)"
# The absence probe must tolerate missing ancestors (cold tree: a new tool/vis)
# and stay strict ONLY on the final level — that strict mkdir is the proof.
grep -q -- '-mkdir "domains/example.invalid/public_html/codex"' "$MOCK_LOG" \
  && grep -q '^mkdir "domains/example.invalid/public_html/codex/private/ok"$' "$MOCK_LOG" \
  && echo "PASS mkdir probe: tolerant ancestors + strict final level" \
  || { echo "FAIL: mkdir probe structure wrong (cold tree would die)"; fails=$((fails+1)); }
cp "$MOCK_LAST_PUT" "$WORK/happy-last-put"

# 1Password resolution must work when only op.exe is available on PATH (the
# WSL/native-Windows case). Build an isolated PATH with no directory containing
# op, while retaining the small set of host utilities publish.sh needs.
OP_ONLY_BIN="$WORK/op-only-bin"
mkdir -p "$OP_ONLY_BIN"
for command_name in awk bash cat chmod cp date grep head mkdir mktemp mv perl rm sed sort stat tail tr; do
  command_path=$(command -v "$command_name" || true)
  [ -n "$command_path" ] && ln -sf "$command_path" "$OP_ONLY_BIN/$command_name"
done
SAFE_PATH=''
old_ifs=$IFS; IFS=:
for path_dir in $PATH; do
  [ -n "$path_dir" ] || continue
  [ -x "$path_dir/op" ] && continue
  SAFE_PATH="${SAFE_PATH:+$SAFE_PATH:}$path_dir"
done
IFS=$old_ifs
OP_ONLY_PATH="$OP_ONLY_BIN:$WORK/bin:$SAFE_PATH"
if env PATH="$OP_ONLY_PATH" /bin/bash -c 'command -v op >/dev/null 2>&1'; then
  echo "FAIL: op-only PATH unexpectedly contains op"; fails=$((fails+1))
fi
cp "$cfg" "$cfg.before-op"
awk '!/^SSH_KEY=/' "$cfg.before-op" >"$cfg"
printf '%s\n' 'OP_KEY_REF=op://vault/item' >>"$cfg"
chmod 600 "$cfg"
op_only_rc=0
op_only_out=''
op_only_out=$(env PATH="$OP_ONLY_PATH" /bin/bash "$PUB" --slug op-only --force "$good" 2>"$WORK/op-only.err") \
  || op_only_rc=$?
if [ "$op_only_rc" -eq 0 ] && [ "$op_only_out" = 'https://example.invalid/codex/private/op-only/' ]; then
  echo "PASS op.exe-only PATH resolves 1Password key"
else
  echo "FAIL: op.exe-only PATH publish — want exit 0 + URL, got exit $op_only_rc '$op_only_out'"
  sed 's/^/  | /' "$WORK/op-only.err"; fails=$((fails+1))
fi
mv "$cfg.before-op" "$cfg"
chmod 600 "$cfg"
cp "$WORK/happy-last-put" "$MOCK_LAST_PUT"

# --- Git bundle history + latest-only index.html + timestamp stamping ---
! grep -qE 'ok--1--[0-9]{8}T[0-9]{6}Z\.html' "$MOCK_LOG" \
  && echo "PASS no duplicate versioned HTML snapshot uploaded" \
  || { echo "FAIL: duplicate versioned snapshot should not be uploaded"; fails=$((fails+1)); }
grep -q '_history/codex/private/ok.bundle.tmp' "$MOCK_LOG" \
  && echo "PASS history bundle uploaded to non-web-served _history/ path" \
  || { echo "FAIL: history bundle missing from batch"; fails=$((fails+1)); }
bundle_put_line=$(grep -n 'put .*_history/codex/private/ok.bundle.tmp' "$MOCK_LOG" | head -n1 | cut -d: -f1)
index_put_line=$(grep -n 'put .*codex/private/ok/index.html.tmp' "$MOCK_LOG" | head -n1 | cut -d: -f1)
[ -n "$bundle_put_line" ] && [ -n "$index_put_line" ] && [ "$bundle_put_line" -lt "$index_put_line" ] \
  && echo "PASS history bundle uploaded before index.html" \
  || { echo "FAIL: bundle must be uploaded before index.html (bundle=$bundle_put_line index=$index_put_line)"; fails=$((fails+1)); }
grep -q 'data-artifact-meta' "$MOCK_LAST_PUT" && grep -q 'created' "$MOCK_LAST_PUT" \
  && echo "PASS timestamp footer stamped into artifact" \
  || { echo "FAIL: timestamp footer not stamped"; fails=$((fails+1)); }
grep -qE 'artifact-sftp v[0-9]+\.[0-9]+\.[0-9]+' "$MOCK_LAST_PUT" \
  && echo "PASS plugin version stamped in footer" \
  || { echo "FAIL: plugin version missing in footer"; fails=$((fails+1)); }
# The source (no head/html) must still get a UTF-8 declaration before the readable footer.
grep -q '<head>' "$MOCK_LAST_PUT" && grep -q '<meta charset="utf-8">' "$MOCK_LAST_PUT" \
  && echo "PASS UTF-8 charset declared when source has no head" \
  || { echo "FAIL: UTF-8 charset not injected"; fails=$((fails+1)); }
grep -Fq 'https://fonts.googleapis.com/css2?family=Sarabun:wght@400;500;600;700&display=swap' "$MOCK_LAST_PUT" \
  && grep -Fq 'data-artifact-sftp-font="sarabun"' "$MOCK_LAST_PUT" \
  && grep -Fq 'font-family:"Sarabun","Noto Sans Thai",system-ui,sans-serif' "$MOCK_LAST_PUT" \
  && echo "PASS Sarabun is injected as the default Thai font" \
  || { echo "FAIL: Sarabun default font was not injected"; fails=$((fails+1)); }
grep -qE 'created [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} +(ICT|UTC|\+[0-9]{2})' "$MOCK_LAST_PUT" \
  && echo "PASS footer time in configured timezone" \
  || { echo "FAIL: footer timezone missing"; fails=$((fails+1)); }

# --- mandatory local archive (index.html + history.bundle, no duplicate HTML snapshot) ---
LOCAL_OK="$WORK/project/docs/artifacts/codex/private/ok"
[ -f "$LOCAL_OK/index.html" ] && echo "PASS local current copy in docs/artifacts" \
  || { echo "FAIL: local current copy missing"; fails=$((fails+1)); }
[ -f "$LOCAL_OK/history.bundle" ] && [ -s "$LOCAL_OK/history.bundle" ] \
  && echo "PASS local history.bundle created in docs/artifacts" \
  || { echo "FAIL: local history.bundle missing or empty"; fails=$((fails+1)); }
local_snapshot=$(find "$LOCAL_OK" -maxdepth 1 -type f -name 'ok--1--*.html' -print -quit)
[ -z "$local_snapshot" ] \
  && echo "PASS no duplicate local versioned HTML snapshot created" \
  || { echo "FAIL: unexpected local snapshot created: $local_snapshot"; fails=$((fails+1)); }
grep -q 'read-back: .*docs/artifacts/codex/private/ok/index.html' "$WORK/errout" \
  && echo "PASS read-back path reported on stderr" \
  || { echo "FAIL: read-back path not reported"; fails=$((fails+1)); }
grep -q 'history-bundle: .*docs/artifacts/codex/private/ok/history.bundle' "$WORK/errout" \
  && echo "PASS history-bundle path reported on stderr" \
  || { echo "FAIL: history-bundle path not reported"; fails=$((fails+1)); }
grep -q 'published v1 (bundle: history.bundle)' "$WORK/errout" \
  && echo "PASS published v1 (bundle: history.bundle) marker emitted" \
  || { echo "FAIL: published bundle marker missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }

# --- subsequent publish syncs remote bundle and increments to v2 ---
export MOCK_REMOTE_BUNDLE="$LOCAL_OK/history.bundle"
sub_rc=0
bash "$PUB" --slug ok "$good" >"$WORK/out" 2>"$WORK/sub.err" || sub_rc=$?
unset MOCK_REMOTE_BUNDLE
if [ "$sub_rc" -eq 0 ] && grep -q 'published v2 (bundle: history.bundle)' "$WORK/sub.err"; then
  inspect_v2=$(ARTIFACT_SFTP_MCP_CALL=1 python3 "$SCRIPT_DIR/history_bundle.py" inspect "$LOCAL_OK/history.bundle")
  if printf '%s\n' "$inspect_v2" | grep -qx 'version: 2' && printf '%s\n' "$inspect_v2" | grep -qx 'commits: 2'; then
    echo "PASS subsequent publish syncs remote bundle and commits v2"
  else
    echo "FAIL: v2 bundle inspect mismatch: $inspect_v2"; fails=$((fails+1))
  fi
else
  echo "FAIL: subsequent publish failed (rc=$sub_rc)"; sed 's/^/  | /' "$WORK/sub.err"; fails=$((fails+1))
fi

# --- upgrade from legacy slug (--3--*.html, no bundle) starts bundle at v4 ---
printf 'upgrade--3--20260101T000000Z.html\nindex.html\n' > "$WORK/legacy-versions.txt"
export MOCK_REMOTE_EXISTS_EXIT=0 MOCK_VERSIONS_LISTING="$WORK/legacy-versions.txt"
up_rc=0
bash "$PUB" --slug upgrade --force "$good" >"$WORK/out" 2>"$WORK/up.err" || up_rc=$?
unset MOCK_REMOTE_EXISTS_EXIT MOCK_VERSIONS_LISTING
if [ "$up_rc" -eq 0 ] && grep -q 'published v4 (bundle: history.bundle)' "$WORK/up.err"; then
  echo "PASS upgrade from legacy --3--*.html starts bundle at v4"
else
  echo "FAIL: legacy upgrade failed (rc=$up_rc)"; sed 's/^/  | /' "$WORK/up.err"; fails=$((fails+1))
fi

# --- missing git CLI refuses publish with exit 3 before modifying state ---
NO_GIT_BIN="$WORK/no-git-bin"
mkdir -p "$NO_GIT_BIN"
for command_name in awk bash cat chmod cp date grep head mkdir mktemp mv perl rm sed sort stat tail tr python3 dirname basename wc; do
  command_path=$(command -v "$command_name" || true)
  [ -n "$command_path" ] && ln -sf "$command_path" "$NO_GIT_BIN/$command_name"
done
ln -sf "$WORK/bin/sftp" "$NO_GIT_BIN/sftp"
ln -sf "$WORK/bin/curl" "$NO_GIT_BIN/curl"
nogit_rc=0
env PATH="$NO_GIT_BIN" /bin/bash "$PUB" --slug no-git "$good" >"$WORK/out" 2>"$WORK/nogit.err" || nogit_rc=$?
if [ "$nogit_rc" -eq 3 ] && grep -q 'git CLI is required' "$WORK/nogit.err" \
   && [ ! -e "$WORK/project/docs/artifacts/codex/private/no-git" ]; then
  echo "PASS missing git CLI refuses publish (exit 3) without modifying local state"
else
  echo "FAIL: missing git CLI — want exit 3, got $nogit_rc"; sed 's/^/  | /' "$WORK/nogit.err"; fails=$((fails+1))
fi

# --- public verify: hash match via mock curl (serves the stamped upload back) ---
unset MOCK_CURL_BODY
out=$(bash "$PUB" --slug ok2 --public "$good" 2>/dev/null)
[ "$out" = "https://example.invalid/codex/public/ok2/" ] && echo "PASS public verify (hash match)" || { echo "FAIL: public verify"; fails=$((fails+1)); }
[ -f "$WORK/project/docs/artifacts/codex/public/ok2/index.html" ] \
  && echo "PASS public publish also archives locally" \
  || { echo "FAIL: public local archive missing"; fails=$((fails+1)); }

# --- public verify: hash mismatch => exit 6 ---
printf 'tampered' > "$WORK/other.html"; export MOCK_CURL_BODY="$WORK/other.html"
expect 6 "public verify detects content mismatch"  -- bash "$PUB" --slug ok3 --public "$good"

# --- transport failure fails closed at the bundle sync / version gate (no || true left to swallow it) ---
export MOCK_SFTP_EXIT=255 MOCK_CURL_BODY="$good"
expect 5 "transport-dead bundle sync/version gate => exit 5" -- bash "$PUB" --slug ok4 --force "$good"
grep -qE 'could not stage SFTP publish lock .*\.lock|could not create .*\.lock|could not download remote history bundle|could not list the existing versions' "$WORK/errout" \
  && echo "PASS transport-dead dies before any upload" \
  || { echo "FAIL: bundle/version-gate message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_SFTP_EXIT

# --- transport failure fails closed at the existence gate even without --force ---
export MOCK_SFTP_EXIT=255
expect 5 "transport-dead existence probe => exit 5" -- bash "$PUB" --slug dead-host "$good"
grep -q 'could not verify whether remote' "$WORK/errout" \
  && echo "PASS transport-dead existence dies 5, never reads as absent" \
  || { echo "FAIL: existence-gate message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_SFTP_EXIT

# --- slug probe fails path-level AND the root is unreachable => refuse (the old fail-open hole) ---
export MOCK_ROOT_LS_EXIT=1
expect 5 "slug ls fails + root unreachable => exit 5" -- env -u MOCK_CURL_BODY bash "$PUB" --slug orphan "$good"
grep -q 'remote root unreachable' "$WORK/errout" \
  && echo "PASS root-unreachable is a failure, not an absent slug" \
  || { echo "FAIL: root-unreachable message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_ROOT_LS_EXIT

# --- a connection-level 255 during version discovery never falls back to version 1 ---
export MOCK_VERSIONS_EXIT_MISSING=255
expect 5 "versions ls 255 => exit 5, no v1 fallback" -- env -u MOCK_CURL_BODY bash "$PUB" --slug vdead "$good"
grep -q 'could not list the existing versions' "$WORK/errout" \
  && echo "PASS connection-level 255 at versions dies 5 (no probe trust)" \
  || { echo "FAIL: versions-255 message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_VERSIONS_EXIT_MISSING

# --- a slug directory that exists but cannot be resolved is refused, never "absent" ---
# The liveness probe answers, mkdir does not: absence must be PROVEN by creation,
# not inferred from a live root (denied listing / timeout would otherwise pass).
export MOCK_MKDIR_EXIT=1
expect 5 "unresolvable existing dir at existence => exit 5" -- env -u MOCK_CURL_BODY bash "$PUB" --slug denied-dir "$good"
grep -q 'could not be resolved' "$WORK/errout" \
  && echo "PASS unresolvable slug dir refuses instead of reading as absent" \
  || { echo "FAIL: unresolvable-dir message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
export MOCK_HISTORY_LS_EXIT=0
expect 5 "denied listing at versions => exit 5, no v1" -- env -u MOCK_CURL_BODY bash "$PUB" --slug denied-v --force "$good"
unset MOCK_HISTORY_LS_EXIT
grep -q 'could not list the existing versions' "$WORK/errout" \
  && echo "PASS denied listing at versions cannot mint v1 over unseen snapshots" \
  || { echo "FAIL: denied-versions message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_MKDIR_EXIT

# --- overwrite guard: an existing remote slug needs custody (manifest, or a project archive /
# read-back cache copy byte-identical to the live index.html) ---
export MOCK_REMOTE_EXISTS_EXIT=0
printf '<p>live v1</p>\n' > "$WORK/live-index.html"
export MOCK_REMOTE_INDEX="$WORK/live-index.html"
expect 5 "existing remote slug without custody refused" -- env -u MOCK_CURL_BODY bash "$PUB" --slug foreign "$good"
mkdir -p "$WORK/project/docs/artifacts/codex/private/foreign"
: > "$WORK/project/docs/artifacts/codex/private/foreign/index.html"
expect 5 "empty (forged) project archive refused" -- env -u MOCK_CURL_BODY bash "$PUB" --slug foreign "$good"
cache="$HOME/.cache/artifact-sftp/remote/codex/private/foreign"
mkdir -p "$cache"
printf '<p>stale</p>\n' > "$cache/index.html"
expect 5 "stale read-back cache refused" -- env -u MOCK_CURL_BODY bash "$PUB" --slug foreign "$good"
cp "$WORK/live-index.html" "$cache/index.html"
expect 0 "read-back cache matching live index updatable" -- env -u MOCK_CURL_BODY bash "$PUB" --slug foreign "$good"
mkdir -p "$WORK/project/docs/artifacts/codex/private/cloned"
cp "$WORK/live-index.html" "$WORK/project/docs/artifacts/codex/private/cloned/index.html"
expect 0 "project archive matching live index updatable" -- env -u MOCK_CURL_BODY bash "$PUB" --slug cloned "$good"
unset MOCK_REMOTE_INDEX
expect 5 "undownloadable live index refused" -- env -u MOCK_CURL_BODY bash "$PUB" --slug unverifiable "$good"
grep -q 'could not be downloaded' "$WORK/errout" \
  && echo "PASS download failure is reported as such" \
  || { echo "FAIL: download failure not distinguished"; fails=$((fails+1)); }
unset MOCK_REMOTE_EXISTS_EXIT

# --- config guards ---
chmod 644 "$cfg"
expect 3 "world-readable config rejected"          -- bash "$PUB" --slug ok "$good"
chmod 600 "$cfg"

cp "$cfg" "$cfg.before-invalid-url"
sed 's#^PUBLIC_BASE_URL=.*#PUBLIC_BASE_URL=https://example.invalid/#' \
  "$cfg.before-invalid-url" >"$cfg"
chmod 600 "$cfg"
expect 3 "trailing slash in PUBLIC_BASE_URL rejected" -- bash "$PUB" --slug bad-url "$good"
mv "$cfg.before-invalid-url" "$cfg"
chmod 600 "$cfg"

cp "$cfg" "$cfg.before-query-url"
sed 's#^PUBLIC_BASE_URL=.*#PUBLIC_BASE_URL=https://example.invalid/artifacts?preview=1#' \
  "$cfg.before-query-url" >"$cfg"
chmod 600 "$cfg"
expect 3 "query in PUBLIC_BASE_URL rejected" -- bash "$PUB" --slug query-url "$good"
mv "$cfg.before-query-url" "$cfg"
chmod 600 "$cfg"

cp "$cfg" "$cfg.before-path-url"
sed 's#^PUBLIC_BASE_URL=.*#PUBLIC_BASE_URL=https://example.invalid/artifacts#' \
  "$cfg.before-path-url" >"$cfg"
chmod 600 "$cfg"
expect 3 "path in PUBLIC_BASE_URL rejected" -- bash "$PUB" --slug path-url "$good"
mv "$cfg.before-path-url" "$cfg"
chmod 600 "$cfg"

# --- config-injection guard: a config value that SOURCES cleanly but is unsafe for the curl -K
#     config (embedded quote via bash $'...') must be rejected at read time, before any upload ---
cp "$cfg" "$cfg.pre-inj"
cat >> "$cfg" <<'INJ'
CF_ACCESS_CLIENT_SECRET=$'a:b"c'
INJ
expect 3 "unsafe CF_ACCESS_CLIENT_SECRET (quote via \$'') rejected"  -- bash "$PUB" --slug injtest "$good"
mv "$cfg.pre-inj" "$cfg"

# --- Cloudflare Access gate: private + service token, server 302s to Access login -> graceful skip (exit 0, NOT 6) ---
echo 'CF_ACCESS_CLIENT_ID=zzz' >> "$cfg"
echo 'CF_ACCESS_CLIENT_SECRET=yyy' >> "$cfg"
export MOCK_HTTP_CODE=302 MOCK_LOCATION='https://team.cloudflareaccess.com/cdn-cgi/access/login/host'
unset MOCK_CURL_BODY
cfrc=0; out=$(bash "$PUB" --slug cfgate "$good" 2>"$WORK/errout") || cfrc=$?
if [ "$cfrc" -eq 0 ] && grep -q 'Cloudflare Access' "$WORK/errout"; then
  echo "PASS Cloudflare Access gate -> graceful skip (exit 0, not 6)"
else
  echo "FAIL: CF Access gate — want exit 0 + skip note, got exit $cfrc"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi
unset MOCK_HTTP_CODE MOCK_LOCATION

# --- encoding/language stamping on a full document; DEFAULT_LANG / DEFAULT_TIMEZONE ---
printf '<!DOCTYPE html>\n<html><head><title>t</title></head><body><p>hello</p></body></html>\n' > "$WORK/stamp.html"
cp "$cfg" "$cfg.pre-stamp"
printf 'DEFAULT_LANG=en\nDEFAULT_TIMEZONE=UTC\n' >> "$cfg"
stamprc=0; bash "$PUB" --slug stamp "$WORK/stamp.html" >"$WORK/out" 2>"$WORK/errout" || stamprc=$?
STAMPED_COPY="$WORK/project/docs/artifacts/codex/private/stamp/index.html"
if [ "$stamprc" -eq 0 ] && grep -q '<html lang="en"' "$STAMPED_COPY" \
    && grep -q '<meta charset="utf-8">' "$STAMPED_COPY" \
    && grep -qE 'created [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC' "$STAMPED_COPY"; then
  echo "PASS lang + charset + timezone follow DEFAULT_LANG / DEFAULT_TIMEZONE"
else
  echo "FAIL: stamping config — want lang=en + charset + UTC footer, got exit $stamprc"
  sed 's/^/  | /' "$STAMPED_COPY" 2>/dev/null; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi
mv "$cfg.pre-stamp" "$cfg"

# --- HTML tag names are case-insensitive: uppercase tags still receive every stamp ---
printf '%s\n' '<!DOCTYPE html><HTML><HEAD><TITLE>t</TITLE></HEAD><BODY><p>uppercase</p></BODY></HTML>' > "$WORK/uppercase-tags.html"
uppercaserc=0; bash "$PUB" --slug uppercase-tags "$WORK/uppercase-tags.html" >"$WORK/out" 2>"$WORK/errout" || uppercaserc=$?
UPPERCASE_COPY="$WORK/project/docs/artifacts/codex/private/uppercase-tags/index.html"
if [ "$uppercaserc" -eq 0 ] \
    && grep -Fq '<HTML lang="th"' "$UPPERCASE_COPY" \
    && grep -Fq '<meta charset="utf-8">' "$UPPERCASE_COPY" \
    && grep -Fq 'data-artifact-sftp-font="sarabun"' "$UPPERCASE_COPY" \
    && grep -Fq '</footer></BODY>' "$UPPERCASE_COPY"; then
  echo "PASS uppercase HTML tags receive lang, charset, Sarabun, and footer stamps"
else
  echo "FAIL: uppercase HTML tags were not fully stamped (exit $uppercaserc)"; sed 's/^/  | /' "$UPPERCASE_COPY" 2>/dev/null; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- a source that already declares the publisher marker must not receive a duplicate font link ---
printf '%s\n' '<!DOCTYPE html><html><head><style data-artifact-sftp-font="sarabun">html{font-family:"Sarabun"}</style></head><body><p>once</p></body></html>' > "$WORK/sarabun-once.html"
sarabunrc=0; bash "$PUB" --slug sarabun-once "$WORK/sarabun-once.html" >"$WORK/out" 2>"$WORK/errout" || sarabunrc=$?
SARABUN_COPY="$WORK/project/docs/artifacts/codex/private/sarabun-once/index.html"
sarabun_markers=$(grep -o 'data-artifact-sftp-font="sarabun"' "$SARABUN_COPY" 2>/dev/null | wc -l | tr -d ' ')
if [ "$sarabunrc" -eq 0 ] && [ "$sarabun_markers" -eq 1 ]; then
  echo "PASS Sarabun marker is idempotent on republishable source"
else
  echo "FAIL: Sarabun marker was duplicated or publish failed (exit $sarabunrc)"; sed 's/^/  | /' "$SARABUN_COPY" 2>/dev/null; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- the injected font is a default, not an override: an author font stack must win ---
printf '%s\n' '<!DOCTYPE html><html><head><style>body{font-family:"Leelawadee UI","Sarabun",sans-serif}</style></head><body><p>own font</p></body></html>' > "$WORK/own-font.html"
ownfontrc=0; bash "$PUB" --slug own-font "$WORK/own-font.html" >"$WORK/out" 2>"$WORK/errout" || ownfontrc=$?
OWN_FONT_COPY="$WORK/project/docs/artifacts/codex/private/own-font/index.html"
# Both rules land in the head; the author's must come LAST so it wins on source order
# at equal specificity. Comparing byte offsets is what actually proves who wins —
# asserting both strings are merely "present" passed even while the publisher was
# silently replacing every author font stack.
own_font_injected_at=$(awk '{ p = index($0, "data-artifact-sftp-font"); if (p) { print off + p; exit } off += length($0) + 1 }' "$OWN_FONT_COPY")
own_font_author_at=$(awk '{ p = index($0, "body{font-family:\"Leelawadee UI\""); if (p) { print off + p; exit } off += length($0) + 1 }' "$OWN_FONT_COPY")
if [ "$ownfontrc" -eq 0 ] \
    && [ -n "$own_font_injected_at" ] && [ -n "$own_font_author_at" ] \
    && [ "$own_font_injected_at" -lt "$own_font_author_at" ]; then
  echo "PASS injected font precedes the author font stack, so the document keeps its own"
else
  echo "FAIL: injected font must precede the author stack (exit $ownfontrc, injected@${own_font_injected_at:-none} author@${own_font_author_at:-none})"
  sed 's/^/  | /' "$OWN_FONT_COPY" 2>/dev/null; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- republishing a read-back copy must not accumulate version footers ---
printf '%s\n' '<!DOCTYPE html><html><head><title>t</title></head><body><p>again</p><footer data-artifact-meta style="color:#666">artifact: refooter · v1 · created 2026-01-01 00:00 ICT</footer></body></html>' > "$WORK/refooter.html"
refooterrc=0; bash "$PUB" --slug refooter "$WORK/refooter.html" >"$WORK/out" 2>"$WORK/errout" || refooterrc=$?
REFOOTER_COPY="$WORK/project/docs/artifacts/codex/private/refooter/index.html"
refooter_count=$(grep -o 'data-artifact-meta' "$REFOOTER_COPY" 2>/dev/null | wc -l | tr -d ' ')
if [ "$refooterrc" -eq 0 ] \
    && [ "$refooter_count" -eq 1 ] \
    && ! grep -Fq 'created 2026-01-01 00:00 ICT' "$REFOOTER_COPY" \
    && grep -Fq '<p>again</p>' "$REFOOTER_COPY"; then
  echo "PASS a stale version footer is replaced, not appended"
else
  echo "FAIL: expected exactly one version footer and the stale one gone (exit $refooterrc, count ${refooter_count:-none})"
  sed 's/^/  | /' "$REFOOTER_COPY" 2>/dev/null; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- footer must target the final </body>, not an inlined JavaScript string ---
printf '%s\n' '<!DOCTYPE html><html><head><title>t</title></head><body><script>const fragment = "<body>x</body></html>";</script></body></html>' > "$WORK/inline-body.html"
inlinebodyrc=0; bash "$PUB" --slug inline-body "$WORK/inline-body.html" >"$WORK/out" 2>"$WORK/errout" || inlinebodyrc=$?
INLINE_BODY_COPY="$WORK/project/docs/artifacts/codex/private/inline-body/index.html"
if [ "$inlinebodyrc" -eq 0 ] \
    && grep -Fq '<script>const fragment = "<body>x</body></html>";</script>' "$INLINE_BODY_COPY" \
    && grep -Fq '</script><footer data-artifact-meta' "$INLINE_BODY_COPY" \
    && grep -Fq '</footer></body></html>' "$INLINE_BODY_COPY"; then
  echo "PASS footer stamps the final body tag, outside inline JavaScript"
else
  echo "FAIL: footer must stamp the final body tag without changing inline JavaScript"
  sed 's/^/  | /' "$INLINE_BODY_COPY" 2>/dev/null; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- private that the host serves to anyone => exit 7, and never print a URL ---
# The failure this guards against: the upload works, the authenticated verify passes, and the
# script then announces "private" for a path that never required a credential.
export MOCK_ANON_EXPOSED=1
unset MOCK_CURL_BODY
exprc=0; bash "$PUB" --slug exposed "$good" >"$WORK/out" 2>"$WORK/errout" || exprc=$?
if [ "$exprc" -eq 7 ] && grep -q 'EXPOSED' "$WORK/errout" \
    && ! grep -q 'https://' "$WORK/out" && ! grep -q 'https://' "$WORK/errout"; then
  echo "PASS unprotected private path -> exit 7, no URL printed"
else
  echo "FAIL: unprotected private path — want exit 7 + EXPOSED on stderr + no URL on stdout, got exit $exprc"
  sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi
unset MOCK_ANON_EXPOSED

# --- only index.html is exposed => exit 7 ---
export MOCK_ANON_EXPOSED_TARGET=index
snaprc=0; bash "$PUB" --slug exposed-index "$good" >"$WORK/out" 2>"$WORK/errout" || snaprc=$?
if [ "$snaprc" -eq 7 ] && grep -q 'index.html' "$WORK/errout" \
    && ! grep -q 'https://' "$WORK/out" && ! grep -q 'https://' "$WORK/errout"; then
  echo "PASS exposed index.html -> exit 7, no URL printed"
else
  echo "FAIL: exposed index.html — want exit 7 + no URL, got exit $snaprc"
  sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi
unset MOCK_ANON_EXPOSED_TARGET

# --- an inconclusive anonymous probe => exit 8, and withhold the URL ---
export MOCK_ANON_CODE=503
unknownrc=0; bash "$PUB" --slug inconclusive "$good" >"$WORK/out" 2>"$WORK/errout" || unknownrc=$?
if [ "$unknownrc" -eq 8 ] && grep -q 'inconclusive' "$WORK/errout" \
    && ! grep -q 'https://' "$WORK/out"; then
  echo "PASS inconclusive private probe -> exit 8, no URL printed"
else
  echo "FAIL: inconclusive private probe — want exit 8 + no URL, got exit $unknownrc"
  sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi
unset MOCK_ANON_CODE

# --- ambient curlrc credentials must not affect the anonymous probe ---
export MOCK_CURLRC_AUTH=1
curlrcrc=0; out=$(bash "$PUB" --slug curlrc-protected "$good" 2>"$WORK/errout") || curlrcrc=$?
if [ "$curlrcrc" -eq 0 ] && [ "$out" = "https://example.invalid/codex/private/curlrc-protected/" ] \
    && ! grep -q 'EXPOSED' "$WORK/errout"; then
  echo "PASS anonymous probe ignores ambient curlrc credentials"
else
  echo "FAIL: ambient curlrc credentials changed privacy result — got exit $curlrcrc '$out'"
  sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi
unset MOCK_CURLRC_AUTH

# --- protected private path still succeeds (the guard must not cry wolf) ---
protrc=0; out=$(bash "$PUB" --slug protok "$good" 2>"$WORK/errout") || protrc=$?
if [ "$protrc" -eq 0 ] && [ "$out" = "https://example.invalid/codex/private/protok/" ]; then
  echo "PASS protected private path still publishes (exit 0)"
else
  echo "FAIL: protected private path — want exit 0 + URL, got exit $protrc '$out'"
  sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- local archive is a hard gate and happens before upload ---
mkdir -p "$WORK/failing-project/docs/artifacts/codex/private"
ln -s "$WORK" "$WORK/failing-project/docs/artifacts/codex/private/blocked"
puts_before=$(grep -c '^put ' "$MOCK_LOG" || true)
archive_rc=0
(cd "$WORK/failing-project" && bash "$PUB" --slug blocked "$good" >"$WORK/out" 2>"$WORK/errout") || archive_rc=$?
puts_after=$(grep -c '^put ' "$MOCK_LOG" || true)
if [ "$archive_rc" -eq 9 ] && grep -q 'must not be a symlink' "$WORK/errout" \
    && [ "$puts_after" -eq "$puts_before" ]; then
  echo "PASS local archive failure blocks SFTP upload (exit 9)"
else
  echo "FAIL: local archive gate — want exit 9 with no upload, got exit $archive_rc"
  sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# --- delete of an existing slug removes both slug dir and remote history bundle ---
export MOCK_REMOTE_EXISTS_EXIT=0
rm -f "$MOCK_LOG"
del_existing_rc=0
bash "$PUB" --delete existing-slug >"$WORK/out" 2>"$WORK/del_existing.err" || del_existing_rc=$?
if [ "$del_existing_rc" -eq 0 ] && grep -q 'deleted: codex/private/existing-slug' "$WORK/del_existing.err" \
   && grep -q '^-rm ' "$MOCK_LOG" && grep -q '^rmdir ' "$MOCK_LOG" \
   && grep -q '^rm "domains/example.invalid/public_html/_history/codex/private/existing-slug.bundle"$' "$MOCK_LOG"; then
  echo "PASS delete of an existing slug removes slug dir and remote history bundle (strict rm)"
else
  echo "FAIL: delete-existing — want exit 0 + rm/rmdir + history bundle removal, got exit $del_existing_rc"
  sed 's/^/  | /' "$WORK/del_existing.err"; fails=$((fails+1))
fi
unset MOCK_REMOTE_EXISTS_EXIT

# --- delete with a dead transport must not report a completed takedown ---
export MOCK_SFTP_EXIT=255
expect 5 "transport-dead delete refuses"           -- bash "$PUB" --delete dead-slug
grep -q 'nothing was deleted' "$WORK/errout" \
  && echo "PASS transport-dead delete never reports success" \
  || { echo "FAIL: delete-dead message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_SFTP_EXIT

# --- ambiguous delete runs the removal and reports only what it proves ---
export MOCK_RM_EXIT=1
expect 5 "delete that cannot confirm removal refuses" -- bash "$PUB" --delete denied-del
grep -q 'could not confirm the deletion' "$WORK/errout" \
  && echo "PASS unconfirmable deletion is never reported as deleted" \
  || { echo "FAIL: unconfirmable-delete message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_RM_EXIT

# --- delete is idempotent and ignores missing directory ---
del_rc=0
bash "$PUB" --delete nonexistent-slug >"$WORK/out" 2>"$WORK/del_errout" || del_rc=$?
if [ "$del_rc" -eq 0 ] && grep -q 'deleted: codex/private/nonexistent-slug' "$WORK/del_errout"; then
  echo "PASS idempotent delete of non-existent slug succeeds (exit 0)"
else
  echo "FAIL: idempotent delete of non-existent slug failed — got exit $del_rc"
  sed 's/^/  | /' "$WORK/del_errout"; fails=$((fails+1))
fi

# --- delete operates without validating PUBLIC_BASE_URL ---
cp "$cfg" "$cfg.before-del-bad-url"
sed 's#^PUBLIC_BASE_URL=.*#PUBLIC_BASE_URL=https://example.invalid/bad/path/#' "$cfg.before-del-bad-url" >"$cfg"
chmod 600 "$cfg"
del_bad_url_rc=0
bash "$PUB" --delete del-with-bad-url >"$WORK/out" 2>"$WORK/del_bad_url.err" || del_bad_url_rc=$?
if [ "$del_bad_url_rc" -eq 0 ] && grep -q 'deleted: codex/private/del-with-bad-url' "$WORK/del_bad_url.err"; then
  echo "PASS delete succeeds even with invalid PUBLIC_BASE_URL"
else
  echo "FAIL: delete failed when PUBLIC_BASE_URL had a path — got exit $del_bad_url_rc"
  sed 's/^/  | /' "$WORK/del_bad_url.err"; fails=$((fails+1))
fi
mv "$cfg.before-del-bad-url" "$cfg"
chmod 600 "$cfg"

# --- the config is parsed, never sourced ---
# Sourcing made every config value executable shell. The value below is deliberately VALID
# shell, so `. "$CONFIG"` really would run both commands; a parser stores it as a literal.
# (An invalid-syntax value proves nothing here: sourcing would merely abort on the parse
# error and leave the canaries untouched for the wrong reason.)
cp "$cfg" "$cfg.before-parse"
canary_sub="$WORK/canary-dollar-paren"
canary_tick="$WORK/canary-backtick"
rm -f "$canary_sub" "$canary_tick"
{
  cat "$cfg.before-parse"
  printf 'SFTP_PASS=$(touch %s)`touch %s`\n' "$canary_sub" "$canary_tick"
} >"$cfg"
chmod 600 "$cfg"
bash "$PUB" --slug parse-safe "$good" >"$WORK/out" 2>"$WORK/parse.err" || true
if [ ! -e "$canary_sub" ] && [ ! -e "$canary_tick" ]; then
  echo "PASS config values are stored literally, never executed"
else
  echo "FAIL: loading the config executed a substitution from a value"; fails=$((fails+1))
fi
mv "$cfg.before-parse" "$cfg"
chmod 600 "$cfg"

# The stored password must never reach publisher output, whatever it contains.
cp "$cfg" "$cfg.before-leak"
leak_pass="p@ss w0rd!#&;quux"
{ grep -v '^SSH_KEY=' "$cfg.before-leak"; printf 'SFTP_PASS=%s\n' "$leak_pass"; } >"$cfg"
chmod 600 "$cfg"
bash "$PUB" --slug leak-check "$good" >"$WORK/out" 2>"$WORK/leak.err" || true
if ! grep -Fq "$leak_pass" "$WORK/leak.err" && ! grep -Fq "$leak_pass" "$WORK/out"; then
  echo "PASS the stored password is not echoed by the publisher"
else
  echo "FAIL: the stored password leaked into publisher output"; fails=$((fails+1))
fi
mv "$cfg.before-leak" "$cfg"
chmod 600 "$cfg"

# An unrecognised key must be refused rather than assigned into the publisher's environment.
cp "$cfg" "$cfg.before-unknown"
{ cat "$cfg.before-unknown"; printf 'PATH=/nonexistent\n'; } >"$cfg"
chmod 600 "$cfg"
expect 3 "unknown config key rejected"            -- bash "$PUB" --slug unknown-key "$good"
mv "$cfg.before-unknown" "$cfg"
chmod 600 "$cfg"

# ---------- v1 project namespace (PROFILE_VERSION=2, ADR 0002) ----------
cat > "$cfg" <<'EOF'
SFTP_HOST=example.invalid
SFTP_USER=artifacts
REMOTE_DIR=domains/example.invalid/public_html
PUBLIC_BASE_URL=https://example.invalid
DEFAULT_TOOL=codex
SSH_KEY=/dev/null
PROFILE_VERSION=2
EOF
chmod 600 "$cfg"

# --ping/--list are connection/inventory probes: a v1 profile must run them
# BEFORE any project is known (setup_status calls --ping right after setup).
ping_rc=0
env -u MOCK_CURL_BODY bash "$PUB" --ping >"$WORK/out" 2>"$WORK/ping.err" || ping_rc=$?
if [ "$ping_rc" -eq 0 ] && ! grep -q 'project is required' "$WORK/ping.err"; then
  echo "PASS v1 profile runs --ping without a project"
else
  echo "FAIL: v1 --ping demanded a project (rc=$ping_rc)"; sed 's/^/  | /' "$WORK/ping.err"; fails=$((fails+1))
fi
list_rc=0
env -u MOCK_CURL_BODY bash "$PUB" --list >"$WORK/out" 2>"$WORK/list.err" || list_rc=$?
if [ "$list_rc" -eq 0 ] && ! grep -q 'project is required' "$WORK/list.err"; then
  echo "PASS v1 profile runs --list without a project"
else
  echo "FAIL: v1 --list demanded a project (rc=$list_rc)"; sed 's/^/  | /' "$WORK/list.err"; fails=$((fails+1))
fi

expect 2 "v1 without a project is refused"        -- bash "$PUB" --slug ns-required "$good"
grep -q 'project is required in a v1 profile' "$WORK/errout" \
  && echo "PASS v1 missing-project message" \
  || { echo "FAIL: v1 missing-project message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
grep -q 'project is required in a v1 profile' "$WORK/errout" \
  && echo "PASS v1 publish without project fails before any upload" \
  || { echo "FAIL: v1 publish-without-project message missing"; fails=$((fails+1)); }

# delete is the other identity mode: it must refuse a project-less v1 request too.
expect 2 "v1 delete without a project is refused"  -- bash "$PUB" --delete ns-del --public
grep -q 'project is required in a v1 profile' "$WORK/errout" \
  && echo "PASS v1 delete without project refused" \
  || { echo "FAIL: v1 delete-without-project message missing"; fails=$((fails+1)); }

# project grammar + reserved roots are enforced in the guarded modes only.
expect 2 "v1 publish rejects a malformed project"  -- bash "$PUB" --slug ns-bad --project Bad_Name "$good"
expect 2 "v1 publish rejects a traversal project"  -- bash "$PUB" --slug ns-trav --project ../etc "$good"
expect 2 "reserved legacy root refused as project" -- bash "$PUB" --slug ns-reserved --project codex "$good"
grep -q 'reserved project id' "$WORK/errout" \
  && echo "PASS reserved-project message" \
  || { echo "FAIL: reserved-project message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }

# Pre-flight exposure: an anonymous 200 on the private namespace must abort before any upload.
export MOCK_ANON_EXPOSED=1
rm -f "$MOCK_LOG"
expect 7 "v1 private pre-flight exposure aborts"   -- bash "$PUB" --slug ns-leak --project apollo "$good"
grep -q 'CRITICAL_SECURITY_FAILURE' "$WORK/errout" && ! grep -q '^put ' "$MOCK_LOG" \
  && echo "PASS pre-flight exposure blocks before upload" \
  || { echo "FAIL: pre-flight exposure did not block before upload"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_ANON_EXPOSED

# Pre-flight inconclusive (404 from an unprotected origin) must also refuse.
export MOCK_ANON_CODE=404
expect 8 "v1 private pre-flight inconclusive refuses" -- bash "$PUB" --slug ns-unknown --project apollo "$good"
grep -q 'pre-flight could not prove' "$WORK/errout" \
  && echo "PASS pre-flight inconclusive refuses (fail-closed)" \
  || { echo "FAIL: pre-flight inconclusive message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }
unset MOCK_ANON_CODE

# Pre-flight: on PROFILE_VERSION=2 private publish, /_history/* returning 404 (exit 8)
# or 200 (exit 7) must abort BEFORE uploading anything.
rm -f "$MOCK_LOG"
MOCK_HISTORY_HTTP_CODE=404 expect 8 "v1 private pre-flight refuses unprotected /_history (404)" -- bash "$PUB" --slug ns-hist-404 --project apollo "$good"
! grep -q '^put ' "$MOCK_LOG" \
  && echo "PASS v1 private /_history 404 blocks before upload" \
  || { echo "FAIL: v1 private /_history 404 uploaded anyway"; cat "$MOCK_LOG"; fails=$((fails+1)); }
rm -f "$MOCK_LOG"
MOCK_HISTORY_EXPOSED=1 expect 7 "v1 private pre-flight refuses exposed /_history (200)" -- bash "$PUB" --slug ns-hist-200 --project apollo "$good"
! grep -q '^put ' "$MOCK_LOG" \
  && echo "PASS v1 private /_history 200 blocks before upload" \
  || { echo "FAIL: v1 private /_history 200 uploaded anyway"; cat "$MOCK_LOG"; fails=$((fails+1)); }

# Gated namespace (default mock: anonymous private -> 403) + public verify serving the
# stamped upload back (unset MOCK_CURL_BODY so the mock serves MOCK_LAST_PUT, like the
# legacy public-verify test).
unset MOCK_CURL_BODY
rm -f "$MOCK_LOG"
v1_rc=0
bash "$PUB" --slug ns-page --project apollo --public "$good" >"$WORK/out" 2>"$WORK/ns.err" || v1_rc=$?
v1_url=$(tail -n1 "$WORK/out")
if [ "$v1_rc" -eq 0 ] && grep -q '/apollo/public/ns-page/' "$WORK/out" \
   && grep -qxF 'apollo/public/ns-page' "$HOME/.config/artifact-sftp/published.list" \
   && grep -q -- '-mkdir domains/example.invalid/public_html/apollo' "$MOCK_LOG" \
   && grep -q 'mkdir "domains/example.invalid/public_html/apollo/public/ns-page"' "$MOCK_LOG"; then
  echo "PASS v1 publish uses the /{project}/{visibility}/{slug}/ layout (url=$v1_url)"
else
  echo "FAIL: v1 project-namespace publish — exit $v1_url url=$v1_url"; sed 's/^/  | /' "$WORK/ns.err"; fails=$((fails+1))
fi
unset MOCK_CURL_BODY

# v1 unpublish removes under the project namespace and its _history bundle.
rm -f "$MOCK_LOG"
v1_del_rc=0
bash "$PUB" --delete ns-page --project apollo --public >"$WORK/out" 2>"$WORK/nsdel.err" || v1_del_rc=$?
if [ "$v1_del_rc" -eq 0 ] && grep -q 'deleted: apollo/public/ns-page' "$WORK/nsdel.err" \
   && grep -q '^rmdir "domains/example.invalid/public_html/apollo/public/ns-page"' "$MOCK_LOG" \
   && grep -q '^rm "domains/example.invalid/public_html/_history/apollo/public/ns-page.bundle"$' "$MOCK_LOG"; then
  echo "PASS v1 delete removes the project namespace path and history bundle"
else
  echo "FAIL: v1 delete — exit $v1_del_rc"; sed 's/^/  | /' "$WORK/nsdel.err"; fails=$((fails+1))
fi

# Restore the legacy profile: --project must be refused there, never silently ignored.
cat > "$cfg" <<'EOF'
SFTP_HOST=example.invalid
SFTP_USER=artifacts
REMOTE_DIR=domains/example.invalid/public_html
PUBLIC_BASE_URL=https://example.invalid
DEFAULT_TOOL=codex
SSH_KEY=/dev/null
EOF
chmod 600 "$cfg"
expect 2 "legacy profile rejects --project"       -- bash "$PUB" --slug ns-legacy --project apollo "$good"
grep -q -- '--project requires a v1 profile' "$WORK/errout" \
  && echo "PASS legacy --project refusal message" \
  || { echo "FAIL: legacy --project message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }

# ---------- shared-origin external-content gate (artifact-audit Dimension 5, cannot bypass) ----------
printf '<html><body><script src="https://evil.example/x.js"></script></body></html>\n' > "$WORK/ext.html"
ext_before=$(grep -c '^put ' "$MOCK_LOG" || true)
expect 4 "external script src blocked by the shared-origin gate" -- bash "$PUB" --slug extblock "$WORK/ext.html"
ext_after=$(grep -c '^put ' "$MOCK_LOG" || true)
grep -q 'shared-origin audit gate' "$WORK/errout" && [ "$ext_after" -eq "$ext_before" ] \
  && echo "PASS external-embed gate blocks with zero uploads" \
  || { echo "FAIL: external-embed gate did not block before upload"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }

printf '<html><body><script src="https&colon;&sol;&sol;evil.example/x.js"></script></body></html>\n' > "$WORK/entity.html"
expect 4 "entity-encoded scheme blocked" -- bash "$PUB" --slug extentity "$WORK/entity.html"

printf '<html><body><iframe srcdoc="<script>alert(1)</script>"></iframe></body></html>\n' > "$WORK/srcdoc.html"
expect 4 "unsandboxed srcdoc blocked" -- bash "$PUB" --slug extsrcdoc "$WORK/srcdoc.html"

printf '<html><body><iframe title=sandbox srcdoc="<p>x</p>"></iframe></body></html>\n' > "$WORK/fakesb.html"
expect 4 "fake sandbox text does not clear the gate" -- bash "$PUB" --slug extfakesb "$WORK/fakesb.html"

printf '<html><body><iframe sandbox="allow-scripts allow-same-origin" srcdoc="<script>alert(1)</script>"></iframe></body></html>\n' > "$WORK/permissivesb.html"
psb_before=$(grep -c '^put ' "$MOCK_LOG" || true)
expect 4 "permissive sandbox srcdoc blocked" -- bash "$PUB" --slug extpermsb "$WORK/permissivesb.html"
psb_after=$(grep -c '^put ' "$MOCK_LOG" || true)
[ "$psb_after" -eq "$psb_before" ] \
  && echo "PASS permissive-sandbox srcdoc blocked with zero uploads" \
  || { echo "FAIL: permissive-sandbox srcdoc was uploaded"; fails=$((fails+1)); }

out=$(bash "$PUB" --slug datasync-ok --dry-run "$WORK/data-src.html" 2>"$WORK/errout") || true
printf '<html><body><script data-src="https://evil.example/x.js"></script><p>fine</p></body></html>\n' > "$WORK/data-src.html"
dr_rc=0
out=$(bash "$PUB" --slug datasync-ok --dry-run "$WORK/data-src.html" 2>"$WORK/errout") || dr_rc=$?
if [ "$dr_rc" -eq 0 ] && [ "$out" = "https://example.invalid/codex/private/datasync-ok/" ]; then
  echo "PASS data-src hyphenated attribute is not the real src (dry-run proceeds)"
else
  echo "FAIL: data-src wrongly gated — exit $dr_rc '$out'"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1))
fi

# ---------- S3 driver end-to-end: conditional ETag sync, 412 conflict, error fail-closed, dual delete ----------
REAL_PY=$(command -v python3)
S3_MOCK_BIN="$WORK/s3-mock-bin"
mkdir -p "$S3_MOCK_BIN"
cat > "$S3_MOCK_BIN/python3" <<S3PY
#!/usr/bin/env bash
case "\$1" in
  */s3_helper.py)
    op=\$2
    echo "s3 \$*" >> "\${S3_MOCK_LOG:?}"
    case "\$op" in
      exists) exit "\${S3_EXISTS_RC:-1}" ;;
      head_etag)
        if [ -n "\${S3_REMOTE_INDEX_ETAG:-}" ]; then
          printf 'etag:%s\n' "\$S3_REMOTE_INDEX_ETAG"
          exit 0
        fi
        exit 1
        ;;
      get_bundle)
        dst=\$4
        if [ -n "\${S3_GET_BUNDLE_RC:-}" ] && [ "\$S3_GET_BUNDLE_RC" -ne 0 ]; then
          exit "\$S3_GET_BUNDLE_RC"
        fi
        if [ -n "\${S3_REMOTE_BUNDLE:-}" ] && [ -f "\$S3_REMOTE_BUNDLE" ]; then
          cp "\$S3_REMOTE_BUNDLE" "\$dst"
          printf 'etag:%s\n' "\${S3_REMOTE_ETAG:-\"etag-v2\"}"
          exit 0
        fi
        exit 1
        ;;
      versions)
        if [ -n "\${S3_VERSIONS_OUT:-}" ]; then printf '%s\n' "\$S3_VERSIONS_OUT"; fi
        exit 0
        ;;
      publish_pair)
        bkey=\$4; bcond=\$5; ikey=\$7; icond=\$8
        echo "publish_pair bcond=\$bcond bkey=\$bkey icond=\$icond ikey=\$ikey" >> "\${S3_MOCK_LOG:?}"
        exit "\${S3_PUT_BUNDLE_RC:-0}"
        ;;
      put_bundle)
        cond=\$5
        echo "put_bundle cond=\$cond key=\$4" >> "\${S3_MOCK_LOG:?}"
        exit "\${S3_PUT_BUNDLE_RC:-0}"
        ;;
      upload)
        echo "upload key=\$4 vname=\$5" >> "\${S3_MOCK_LOG:?}"
        exit 0
        ;;
      delete|delete_key)
        exit 0
        ;;
    esac
    exit 0
    ;;
  *) exec "$REAL_PY" "\$@" ;;
esac
S3PY
chmod +x "$S3_MOCK_BIN/python3"

cp "$cfg" "$cfg.before-s3"
cat > "$cfg" <<'EOF'
STORAGE_DRIVER=s3
S3_ENDPOINT=https://s3.example.invalid
S3_BUCKET=test-bucket
S3_ACCESS_KEY_ID=TESTKEY
S3_SECRET_ACCESS_KEY=TESTSECRET
S3_REGION=auto
PUBLIC_BASE_URL=https://example.invalid
DEFAULT_TOOL=codex
EOF
chmod 600 "$cfg"
export S3_MOCK_LOG="$WORK/s3.log"

# S3 first publish: publish_pair with If-None-Match (*) on both bundle and index
: > "$S3_MOCK_LOG"
s3_rc=0
env PATH="$S3_MOCK_BIN:$PATH" bash "$PUB" --slug s3-first "$good" >"$WORK/out" 2>"$WORK/s3-first.err" || s3_rc=$?
if [ "$s3_rc" -eq 0 ] \
   && grep -q '^publish_pair bcond=\* bkey=_history/codex/private/s3-first.bundle icond=\* ikey=codex/private/s3-first/index.html$' "$S3_MOCK_LOG"; then
  echo "PASS S3 first publish uses publish_pair with * conditions on bundle and index"
else
  echo "FAIL: S3 first publish (rc=$s3_rc)"; cat "$S3_MOCK_LOG"; sed 's/^/  | /' "$WORK/s3-first.err"; fails=$((fails+1))
fi

# S3 subsequent publish: If-Match ("etag-v2") on bundle and ("idx-v1") on index
S3_V1_BUNDLE="$WORK/project/docs/artifacts/codex/private/s3-first/history.bundle"
: > "$S3_MOCK_LOG"
s3_sub_rc=0
env PATH="$S3_MOCK_BIN:$PATH" S3_REMOTE_BUNDLE="$S3_V1_BUNDLE" S3_REMOTE_ETAG='"etag-v2"' S3_REMOTE_INDEX_ETAG='"idx-v1"' \
  bash "$PUB" --slug s3-first "$good" >"$WORK/out" 2>"$WORK/s3-sub.err" || s3_sub_rc=$?
if [ "$s3_sub_rc" -eq 0 ] \
   && grep -q 'publish_pair bcond="etag-v2" bkey=_history/codex/private/s3-first.bundle icond="idx-v1" ikey=codex/private/s3-first/index.html' "$S3_MOCK_LOG" \
   && grep -q 'published v2 (bundle: history.bundle)' "$WORK/s3-sub.err"; then
  echo "PASS S3 subsequent publish uses If-Match ETags on both bundle and index and increments version"
else
  echo "FAIL: S3 subsequent publish (rc=$s3_sub_rc)"; cat "$S3_MOCK_LOG"; sed 's/^/  | /' "$WORK/s3-sub.err"; fails=$((fails+1))
fi

# S3 concurrent conflict (publish_pair exits 5) aborts before installing local archive
S3_LOCAL_IDX="$WORK/project/docs/artifacts/codex/private/s3-first/index.html"
cp "$S3_LOCAL_IDX" "$WORK/s3-idx-before"
cp "$S3_V1_BUNDLE" "$WORK/s3-bundle-before"
printf '<title>conflict</title><p>unpublished</p>\n' > "$WORK/conflict.html"
: > "$S3_MOCK_LOG"
s3_conf_rc=0
env PATH="$S3_MOCK_BIN:$PATH" S3_REMOTE_BUNDLE="$S3_V1_BUNDLE" S3_REMOTE_ETAG='"etag-v2"' S3_REMOTE_INDEX_ETAG='"idx-v1"' S3_PUT_BUNDLE_RC=5 \
  bash "$PUB" --slug s3-first "$WORK/conflict.html" >"$WORK/out" 2>"$WORK/s3-conf.err" || s3_conf_rc=$?
if [ "$s3_conf_rc" -eq 5 ] && ! grep -q '^upload ' "$S3_MOCK_LOG" \
   && grep -q 'concurrent publish conflict' "$WORK/s3-conf.err" \
   && cmp -s "$WORK/s3-idx-before" "$S3_LOCAL_IDX" \
   && cmp -s "$WORK/s3-bundle-before" "$S3_V1_BUNDLE"; then
  echo "PASS S3 concurrent conflict exits 5 before installing local archive"
else
  echo "FAIL: S3 conflict (rc=$s3_conf_rc)"; cat "$S3_MOCK_LOG"; sed 's/^/  | /' "$WORK/s3-conf.err"; fails=$((fails+1))
fi

# S3 missing ETag on get_bundle fails closed (exit 5)
cat > "$S3_MOCK_BIN/python3" <<S3NOETAG
#!/usr/bin/env bash
case "\$1" in
  */s3_helper.py)
    op=\$2
    echo "s3 \$*" >> "\${S3_MOCK_LOG:?}"
    case "\$op" in
      get_bundle)
        if [ -n "\${S3_REMOTE_BUNDLE:-}" ]; then cp "\$S3_REMOTE_BUNDLE" "\$4"; fi
        exit 0
        ;;
      exists) exit 1 ;;
      versions) exit 0 ;;
      delete_key) exit "\${S3_DEL_KEY_RC:-0}" ;;
      delete) exit 0 ;;
    esac
    exit 0
    ;;
  *) exec "$REAL_PY" "\$@" ;;
esac
S3NOETAG
chmod +x "$S3_MOCK_BIN/python3"
: > "$S3_MOCK_LOG"
s3_noetag_rc=0
env PATH="$S3_MOCK_BIN:$PATH" S3_REMOTE_BUNDLE="$S3_V1_BUNDLE" \
  bash "$PUB" --slug s3-first "$good" >"$WORK/out" 2>"$WORK/s3-noetag.err" || s3_noetag_rc=$?
if [ "$s3_noetag_rc" -eq 5 ] && grep -q 'returned no ETag' "$WORK/s3-noetag.err"; then
  echo "PASS S3 get_bundle without ETag fails closed (exit 5)"
else
  echo "FAIL: S3 missing ETag (rc=$s3_noetag_rc)"; sed 's/^/  | /' "$WORK/s3-noetag.err"; fails=$((fails+1))
fi

# S3 delete_key failure after delete reports exit 5 (never false success)
s3_dk_rc=0
env PATH="$S3_MOCK_BIN:$PATH" S3_DEL_KEY_RC=4 \
  bash "$PUB" --delete s3-first >"$WORK/out" 2>"$WORK/s3-dk.err" || s3_dk_rc=$?
if [ "$s3_dk_rc" -eq 5 ]; then
  echo "PASS S3 history delete_key failure exits 5"
else
  echo "FAIL: S3 delete_key failure (rc=$s3_dk_rc)"; sed 's/^/  | /' "$WORK/s3-dk.err"; fails=$((fails+1))
fi

# Restore primary S3 mock
cat > "$S3_MOCK_BIN/python3" <<S3PY
#!/usr/bin/env bash
case "\$1" in
  */s3_helper.py)
    op=\$2
    echo "s3 \$*" >> "\${S3_MOCK_LOG:?}"
    case "\$op" in
      exists) exit "\${S3_EXISTS_RC:-1}" ;;
      head_etag)
        if [ -n "\${S3_REMOTE_INDEX_ETAG:-}" ]; then
          printf 'etag:%s\n' "\$S3_REMOTE_INDEX_ETAG"
          exit 0
        fi
        exit 1
        ;;
      get_bundle)
        dst=\$4
        if [ -n "\${S3_GET_BUNDLE_RC:-}" ] && [ "\$S3_GET_BUNDLE_RC" -ne 0 ]; then
          exit "\$S3_GET_BUNDLE_RC"
        fi
        if [ -n "\${S3_REMOTE_BUNDLE:-}" ] && [ -f "\$S3_REMOTE_BUNDLE" ]; then
          cp "\$S3_REMOTE_BUNDLE" "\$dst"
          printf 'etag:%s\n' "\${S3_REMOTE_ETAG:-\"etag-v2\"}"
          exit 0
        fi
        exit 1
        ;;
      versions)
        if [ -n "\${S3_VERSIONS_OUT:-}" ]; then printf '%s\n' "\$S3_VERSIONS_OUT"; fi
        exit 0
        ;;
      publish_pair)
        bkey=\$4; bcond=\$5; ikey=\$7; icond=\$8
        echo "publish_pair bcond=\$bcond bkey=\$bkey icond=\$icond ikey=\$ikey" >> "\${S3_MOCK_LOG:?}"
        exit "\${S3_PUT_BUNDLE_RC:-0}"
        ;;
      put_bundle)
        cond=\$5
        echo "put_bundle cond=\$cond key=\$4" >> "\${S3_MOCK_LOG:?}"
        exit "\${S3_PUT_BUNDLE_RC:-0}"
        ;;
      upload)
        echo "upload key=\$4 vname=\$5" >> "\${S3_MOCK_LOG:?}"
        exit 0
        ;;
      delete|delete_key)
        exit 0
        ;;
    esac
    exit 0
    ;;
  *) exec "$REAL_PY" "\$@" ;;
esac
S3PY
chmod +x "$S3_MOCK_BIN/python3"

# S3 non-404 bundle download error (exit 4) fails closed with exit 5
: > "$S3_MOCK_LOG"
s3_err_rc=0
env PATH="$S3_MOCK_BIN:$PATH" S3_GET_BUNDLE_RC=4 \
  bash "$PUB" --slug s3-err "$good" >"$WORK/out" 2>"$WORK/s3-err.err" || s3_err_rc=$?
if [ "$s3_err_rc" -eq 5 ] && ! grep -q '^publish_pair ' "$S3_MOCK_LOG" && ! grep -q '^put_bundle ' "$S3_MOCK_LOG" && ! grep -q '^upload ' "$S3_MOCK_LOG"; then
  echo "PASS S3 non-404 get_bundle error fails closed (exit 5)"
else
  echo "FAIL: S3 get_bundle error (rc=$s3_err_rc)"; cat "$S3_MOCK_LOG"; sed 's/^/  | /' "$WORK/s3-err.err"; fails=$((fails+1))
fi

# S3 unpublish deletes both slug prefix and _history bundle key
: > "$S3_MOCK_LOG"
s3_del_rc=0
env PATH="$S3_MOCK_BIN:$PATH" bash "$PUB" --delete s3-first >"$WORK/out" 2>"$WORK/s3-del.err" || s3_del_rc=$?
if [ "$s3_del_rc" -eq 0 ] \
   && grep -q 'delete codex/private/s3-first' "$S3_MOCK_LOG" \
   && grep -q 'delete_key _history/codex/private/s3-first.bundle' "$S3_MOCK_LOG"; then
  echo "PASS S3 unpublish deletes both slug prefix and remote history bundle"
else
  echo "FAIL: S3 unpublish (rc=$s3_del_rc)"; cat "$S3_MOCK_LOG"; sed 's/^/  | /' "$WORK/s3-del.err"; fails=$((fails+1))
fi

mv "$cfg.before-s3" "$cfg"
chmod 600 "$cfg"

# ---------- Additional SFTP hardening regressions ----------
# 1. Exposed /_history/ bundle on private publish -> exit 7 pre-flight, zero uploads, no URL
rm -f "$MOCK_LOG"
hist_exp_rc=0
hist_exp_out=$(MOCK_HISTORY_EXPOSED=1 bash "$PUB" --slug hist-exp "$good" 2>"$WORK/hist-exp.err") || hist_exp_rc=$?
if [ "$hist_exp_rc" -eq 7 ] && [ -z "$hist_exp_out" ] \
   && grep -q 'CRITICAL_SECURITY_FAILURE.*private history bundle' "$WORK/hist-exp.err" \
   && ! grep -q '^put ' "$MOCK_LOG"; then
  echo "PASS exposed private history bundle returns exit 7 pre-flight with zero uploads and URL withheld"
else
  echo "FAIL: exposed history bundle (rc=$hist_exp_rc out='$hist_exp_out')"; sed 's/^/  | /' "$WORK/hist-exp.err"; fails=$((fails+1))
fi

# 2. Strict OpenSSH history rm failure -> exit 5
export MOCK_REMOTE_EXISTS_EXIT=0 MOCK_HISTORY_RM_EXIT=1
del_hfail_rc=0
bash "$PUB" --delete existing-slug >"$WORK/out" 2>"$WORK/del-hfail.err" || del_hfail_rc=$?
unset MOCK_REMOTE_EXISTS_EXIT MOCK_HISTORY_RM_EXIT
if [ "$del_hfail_rc" -eq 5 ]; then
  echo "PASS OpenSSH history rm failure fails closed (exit 5)"
else
  echo "FAIL: OpenSSH history rm failure (rc=$del_hfail_rc)"; sed 's/^/  | /' "$WORK/del-hfail.err"; fails=$((fails+1))
fi

# 3. Plain SFTP: get fails while ls -1 lists slug.bundle (with CRLF) -> exit 5
printf 'crlf-slug.bundle\r\n' > "$WORK/hist-listing.txt"
env MOCK_BUNDLE_GET_EXIT=1 MOCK_HISTORY_LISTING="$WORK/hist-listing.txt" \
  bash "$PUB" --slug crlf-slug "$good" >"$WORK/out" 2>"$WORK/crlf.err" && crlf_rc=0 || crlf_rc=$?
if [ "$crlf_rc" -eq 5 ] && grep -q 'exists but could not be downloaded' "$WORK/crlf.err"; then
  echo "PASS plain SFTP fails closed when bundle is listed (CRLF-safe) but undownloadable"
else
  echo "FAIL: plain SFTP CRLF bundle listing (rc=$crlf_rc)"; sed 's/^/  | /' "$WORK/crlf.err"; fails=$((fails+1))
fi

# 4. Combined bundle (v2) + legacy snapshot (v5) -> publishes v6
printf 'combo--5--20260801T000000Z.html\n' > "$WORK/combo-versions.txt"
combo_rc=0
MOCK_REMOTE_EXISTS_EXIT=0 MOCK_REMOTE_INDEX="$WORK/project/docs/artifacts/codex/private/ok/index.html" \
  MOCK_REMOTE_BUNDLE="$WORK/project/docs/artifacts/codex/private/s3-first/history.bundle" \
  MOCK_VERSIONS_LISTING="$WORK/combo-versions.txt" \
  bash "$PUB" --slug combo --force "$good" >"$WORK/out" 2>"$WORK/combo.err" || combo_rc=$?
if [ "$combo_rc" -eq 0 ] && grep -q 'published v6 (bundle: history.bundle)' "$WORK/combo.err"; then
  echo "PASS combined bundle (v2) + legacy (v5) picks max+1 = v6"
else
  echo "FAIL: combined version precedence (rc=$combo_rc)"; sed 's/^/  | /' "$WORK/combo.err"; fails=$((fails+1))
fi

# 4b. Republish after unpublish preserves retained local history bundle (v1 -> v2 -> delete -> v3 with 3 commits)
repub_slug="repub-keep"
repub_bundle="$WORK/project/docs/artifacts/codex/private/$repub_slug/history.bundle"
bash "$PUB" --slug "$repub_slug" "$good" >/dev/null 2>"$WORK/repub1.err" || { echo "FAIL: repub v1"; fails=$((fails+1)); }
MOCK_REMOTE_BUNDLE="$repub_bundle" bash "$PUB" --slug "$repub_slug" "$good" >/dev/null 2>"$WORK/repub2.err" || { echo "FAIL: repub v2"; fails=$((fails+1)); }
MOCK_REMOTE_EXISTS_EXIT=0 bash "$PUB" --delete "$repub_slug" >/dev/null 2>"$WORK/repubdel.err" || { echo "FAIL: repub del"; fails=$((fails+1)); }
repub3_rc=0
bash "$PUB" --slug "$repub_slug" "$good" >/dev/null 2>"$WORK/repub3.err" || repub3_rc=$?
repub3_info=$(ARTIFACT_SFTP_MCP_CALL=1 "$REAL_PY" "$(dirname "$PUB")/history_bundle.py" inspect "$repub_bundle" 2>/dev/null || true)
if [ "$repub3_rc" -eq 0 ] && printf '%s\n' "$repub3_info" | grep -q '^version: 3$' && printf '%s\n' "$repub3_info" | grep -q '^commits: 3$'; then
  echo "PASS republish after unpublish preserves retained local history bundle (v3, 3 commits)"
else
  echo "FAIL: republish after unpublish (rc=$repub3_rc info='$repub3_info')"; sed 's/^/  | /' "$WORK/repub3.err"; fails=$((fails+1))
fi

# 4c. OpenSSH history bundle upload never emits pre-install rm of target bundle
if ! grep -E '^-rm ".*/_history/.*\.bundle"$' "$MOCK_LOG"; then
  echo "PASS OpenSSH history upload never removes prior bundle before rename"
else
  echo "FAIL: OpenSSH history upload removed prior bundle before rename"; grep -E '^-rm ".*/_history/.*\.bundle"$' "$MOCK_LOG"; fails=$((fails+1))
fi

# 4d. Generic & spoofed non-Access 302 redirects on /_history/* and legacy 404 all refuse with exit 8 before upload
rm -f "$MOCK_LOG"
MOCK_HISTORY_HTTP_CODE=302 MOCK_HISTORY_LOCATION='https://example.invalid/login' \
  expect 8 "private /_history generic 302 (non-Access) refuses" -- bash "$PUB" --slug hist-302 "$good"
! grep -q '^put ' "$MOCK_LOG" && echo "PASS generic 302 on /_history blocks before upload" || { echo "FAIL: 302 uploaded"; fails=$((fails+1)); }
rm -f "$MOCK_LOG"
MOCK_HISTORY_HTTP_CODE=302 MOCK_HISTORY_LOCATION='https://attacker.example/cdn-cgi/access/login' \
  expect 8 "private /_history spoofed /cdn-cgi/access host refuses" -- bash "$PUB" --slug hist-spoof1 "$good"
! grep -q '^put ' "$MOCK_LOG" && echo "PASS spoofed /cdn-cgi/access host blocks before upload" || { echo "FAIL: spoof1 uploaded"; fails=$((fails+1)); }
rm -f "$MOCK_LOG"
MOCK_HISTORY_HTTP_CODE=302 MOCK_HISTORY_LOCATION='https://evil.example/?next=team.cloudflareaccess.com' \
  expect 8 "private /_history spoofed cloudflareaccess query refuses" -- bash "$PUB" --slug hist-spoof2 "$good"
! grep -q '^put ' "$MOCK_LOG" && echo "PASS spoofed cloudflareaccess query blocks before upload" || { echo "FAIL: spoof2 uploaded"; fails=$((fails+1)); }
rm -f "$MOCK_LOG"
MOCK_HISTORY_HTTP_CODE=302 MOCK_HISTORY_LOCATION='https://team.cloudflareaccess.com:bad/cdn-cgi/access/login' \
  expect 8 "private /_history malformed port redirect refuses" -- bash "$PUB" --slug hist-badport "$good"
! grep -q '^put ' "$MOCK_LOG" && echo "PASS malformed port redirect on /_history blocks before upload" || { echo "FAIL: badport uploaded"; fails=$((fails+1)); }
rm -f "$MOCK_LOG"
MOCK_HISTORY_HTTP_CODE=404 expect 8 "legacy private /_history 404 refuses" -- bash "$PUB" --slug hist-404-leg "$good"
! grep -q '^put ' "$MOCK_LOG" && echo "PASS legacy /_history 404 blocks before upload" || { echo "FAIL: legacy 404 uploaded"; fails=$((fails+1)); }

# 4e. SFTP lock contention aborts with exit 5 before any upload (real POSIX lock fs)
MOCK_LOCK_FS="$WORK/mock-lock-fs"
rm -rf "$MOCK_LOCK_FS" "$MOCK_LOG"
mkdir -p "$MOCK_LOCK_FS/domains/example.invalid/public_html/_history/codex/private/locked-slug.lock"
printf '%010d:active-owner\n' "$(date -u +%s)" > "$MOCK_LOCK_FS/domains/example.invalid/public_html/_history/codex/private/locked-slug.lock/owner.active"
MOCK_LOCK_ROOT="$MOCK_LOCK_FS" expect 5 "SFTP lock contention aborts before upload" -- bash "$PUB" --slug locked-slug "$good"
if ! grep -q 'index\.html\.tmp' "$MOCK_LOG" && [ -f "$MOCK_LOCK_FS/domains/example.invalid/public_html/_history/codex/private/locked-slug.lock/owner.active" ]; then
  echo "PASS SFTP lock contention blocks before upload and preserves active owner"
else
  echo "FAIL: lock contention uploaded or disturbed active owner"; cat "$MOCK_LOG"; fails=$((fails+1))
fi

# 4e-del. SFTP --delete honors active lock contention before removing index or history bundle
rm -f "$MOCK_LOG"
MOCK_LOCK_ROOT="$MOCK_LOCK_FS" expect 5 "SFTP --delete lock contention aborts before removal" -- bash "$PUB" --delete locked-slug
if ! grep -qE 'locked-slug/|\.bundle"' "$MOCK_LOG" && [ -f "$MOCK_LOCK_FS/domains/example.invalid/public_html/_history/codex/private/locked-slug.lock/owner.active" ]; then
  echo "PASS SFTP --delete lock contention blocks before removal and preserves active owner"
else
  echo "FAIL: --delete bypassed active lock"; cat "$MOCK_LOG"; fails=$((fails+1))
fi

# 4e2. OpenSSH stale lock (>300s) is atomically reclaimed, publish succeeds (rc=0), and lock+stage are cleaned up
rm -rf "$MOCK_LOCK_FS" "$MOCK_LOG"
stale_dir="$MOCK_LOCK_FS/domains/example.invalid/public_html/_history/codex/private/stale-slug.lock"
mkdir -p "$stale_dir"
printf '%010d:dead-proc\n' "$(( $(date -u +%s) - 600 ))" > "$stale_dir/owner.dead"
stale_rc=0
MOCK_LOCK_ROOT="$MOCK_LOCK_FS" bash "$PUB" --slug stale-slug "$good" >/dev/null 2>"$WORK/stale.err" || stale_rc=$?
leftover_stages=$(find "$MOCK_LOCK_FS" -name '*.stage.*' 2>/dev/null | wc -l | tr -d ' ')
if [ "$stale_rc" -eq 0 ] && [ ! -e "$stale_dir" ] && [ "$leftover_stages" -eq 0 ] && grep -q 'index\.html\.tmp' "$MOCK_LOG"; then
  echo "PASS OpenSSH stale lock (>300s) reclaims cleanly, publishes (rc=0), and removes lock+stage"
else
  echo "FAIL: OpenSSH stale lock reclaim (rc=$stale_rc leftover_stages=$leftover_stages exists=$([ -e "$stale_dir" ] && echo yes || echo no))"; cat "$MOCK_LOG"; sed 's/^/  | /' "$WORK/stale.err"; fails=$((fails+1))
fi

# 4e3. OpenSSH lock replaced by another owner before upload aborts with exit 5 and leaves foreign lock intact
rm -rf "$MOCK_LOCK_FS" "$MOCK_LOG"
swap_rc=0
MOCK_LOCK_ROOT="$MOCK_LOCK_FS" MOCK_SWAP_LOCK_DIR="domains/example.invalid/public_html/_history/codex/private/swap-slug.lock" \
  bash "$PUB" --slug swap-slug "$good" >/dev/null 2>"$WORK/swap.err" || swap_rc=$?
foreign_owner="$MOCK_LOCK_FS/domains/example.invalid/public_html/_history/codex/private/swap-slug.lock/owner.foreign"
if [ "$swap_rc" -eq 5 ] && [ -f "$foreign_owner" ] && ! grep -q 'index\.html\.tmp' "$MOCK_LOG"; then
  echo "PASS OpenSSH renew/release aborts before upload and preserves replacement foreign lock"
else
  echo "FAIL: OpenSSH lock replacement (rc=$swap_rc foreign=$([ -f "$foreign_owner" ] && echo yes || echo no))"; cat "$MOCK_LOG"; sed 's/^/  | /' "$WORK/swap.err"; fails=$((fails+1))
fi

# 4f. Normal publish merges disjoint local-only (v1) + remote (v2) bundles into v3 (3 commits)
merge_slug="pub-merge"
merge_dir="$WORK/project/docs/artifacts/codex/private/$merge_slug"
mkdir -p "$merge_dir"
printf '<html>v1-local</html>\n' > "$WORK/m-v1.html"
printf '<html>v2-remote</html>\n' > "$WORK/m-v2.html"
ARTIFACT_SFTP_MCP_CALL=1 "$REAL_PY" "$(dirname "$PUB")/history_bundle.py" commit "$WORK/m-v1.html" "$merge_dir/history.bundle" 1 20260801T000000Z >/dev/null
ARTIFACT_SFTP_MCP_CALL=1 "$REAL_PY" "$(dirname "$PUB")/history_bundle.py" commit "$WORK/m-v2.html" "$WORK/m-remote.bundle" 2 20260802T000000Z >/dev/null
m_rc=0
MOCK_REMOTE_BUNDLE="$WORK/m-remote.bundle" MOCK_REMOTE_EXISTS_EXIT=0 MOCK_REMOTE_INDEX="$WORK/project/docs/artifacts/codex/private/ok/index.html" \
  bash "$PUB" --slug "$merge_slug" --force "$good" >/dev/null 2>"$WORK/merge.err" || m_rc=$?
m_info=$(ARTIFACT_SFTP_MCP_CALL=1 "$REAL_PY" "$(dirname "$PUB")/history_bundle.py" inspect "$merge_dir/history.bundle" 2>/dev/null || true)
if [ "$m_rc" -eq 0 ] && printf '%s\n' "$m_info" | grep -q '^version: 3$' && printf '%s\n' "$m_info" | grep -q '^commits: 3$'; then
  echo "PASS normal publish merges disjoint local + remote bundles (v3, 3 commits)"
else
  echo "FAIL: normal publish bundle merge (rc=$m_rc info='$m_info')"; sed 's/^/  | /' "$WORK/merge.err"; fails=$((fails+1))
fi

# 5. USE_PY=1 (SFTP_PASS) caller paths: get -> upload_file -> upload "-" -> delete_file
PY_SFTP_BIN="$WORK/py-sftp-bin"
mkdir -p "$PY_SFTP_BIN"
cat > "$PY_SFTP_BIN/python3" <<PYSFTP
#!/usr/bin/env bash
case "\$1" in
  -c)
    case "\${2:-}" in
      *paramiko*) exit 0 ;;
      *) exec "$REAL_PY" "\$@" ;;
    esac
    ;;
  */sftp_helper.py)
    op=\$2
    echo "sftp_helper \$*" >> "\${PY_SFTP_LOG:?}"
    case "\$op" in
      exists) exit 1 ;;
      acquire_lock)
        [ "\${PY_LOCK_RC:-0}" -eq 0 ] && date -u +%s
        exit "\${PY_LOCK_RC:-0}"
        ;;
      renew_lock)
        [ "\${PY_RENEW_RC:-0}" -eq 0 ] && date -u +%s
        exit "\${PY_RENEW_RC:-0}"
        ;;
      release_lock) exit 0 ;;
      get) exit 1 ;;
      versions) exit 0 ;;
      upload_file) exit 0 ;;
      upload) exit 0 ;;
      delete|delete_file) exit 0 ;;
    esac
    exit 0
    ;;
  *) exec "$REAL_PY" "\$@" ;;
esac
PYSFTP
chmod +x "$PY_SFTP_BIN/python3"
cp "$cfg" "$cfg.before-pysftp"
cat > "$cfg" <<'EOF'
SFTP_HOST=example.invalid
SFTP_USER=artifacts
SFTP_PASS=offline-test-password
REMOTE_DIR=domains/example.invalid/public_html
PUBLIC_BASE_URL=https://example.invalid
DEFAULT_TOOL=codex
EOF
chmod 600 "$cfg"
PY_SFTP_LOG="$WORK/py-sftp.log"
: > "$PY_SFTP_LOG"
py_pub_rc=0
env PATH="$PY_SFTP_BIN:$PATH" PY_SFTP_LOG="$PY_SFTP_LOG" bash "$PUB" --slug py-slug "$good" >"$WORK/out" 2>"$WORK/py-pub.err" || py_pub_rc=$?
acq_line=$(grep -n '^sftp_helper .* acquire_lock ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
get_line=$(grep -n '^sftp_helper .* get ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
rn1_line=$(grep -n '^sftp_helper .* renew_lock ' "$PY_SFTP_LOG" | sed -n '1p' | cut -d: -f1 || true)
uf_line=$(grep -n '^sftp_helper .* upload_file ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
rn2_line=$(grep -n '^sftp_helper .* renew_lock ' "$PY_SFTP_LOG" | sed -n '2p' | cut -d: -f1 || true)
up_line=$(grep -n '^sftp_helper .* upload .* -$' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
rel_line=$(grep -n '^sftp_helper .* release_lock ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
if [ "$py_pub_rc" -eq 0 ] && [ -n "$acq_line" ] && [ -n "$get_line" ] && [ -n "$rn1_line" ] && [ -n "$uf_line" ] && [ -n "$rn2_line" ] && [ -n "$up_line" ] && [ -n "$rel_line" ] \
   && [ "$acq_line" -lt "$get_line" ] && [ "$get_line" -lt "$rn1_line" ] && [ "$rn1_line" -lt "$uf_line" ] && [ "$uf_line" -lt "$rn2_line" ] && [ "$rn2_line" -lt "$up_line" ] && [ "$up_line" -lt "$rel_line" ]; then
  echo "PASS USE_PY=1 executes acquire_lock -> get -> renew_lock -> upload_file -> renew_lock -> upload ... - -> release_lock"
else
  echo "FAIL: USE_PY=1 publish (rc=$py_pub_rc acq=$acq_line get=$get_line rn1=$rn1_line uf=$uf_line rn2=$rn2_line up=$up_line rel=$rel_line)"; cat "$PY_SFTP_LOG"; sed 's/^/  | /' "$WORK/py-pub.err"; fails=$((fails+1))
fi
: > "$PY_SFTP_LOG"
py_lock_rc=0
env PATH="$PY_SFTP_BIN:$PATH" PY_SFTP_LOG="$PY_SFTP_LOG" PY_LOCK_RC=5 bash "$PUB" --slug py-lock "$good" >/dev/null 2>"$WORK/py-lock.err" || py_lock_rc=$?
if [ "$py_lock_rc" -eq 5 ] && ! grep -q 'upload_file' "$PY_SFTP_LOG" && ! grep -q 'release_lock' "$PY_SFTP_LOG"; then
  echo "PASS USE_PY=1 lock contention exits 5 before upload without releasing foreign lock"
else
  echo "FAIL: USE_PY=1 lock contention (rc=$py_lock_rc)"; cat "$PY_SFTP_LOG"; sed 's/^/  | /' "$WORK/py-lock.err"; fails=$((fails+1))
fi
: > "$PY_SFTP_LOG"
py_del_rc=0
env PATH="$PY_SFTP_BIN:$PATH" PY_SFTP_LOG="$PY_SFTP_LOG" bash "$PUB" --delete py-slug >"$WORK/out" 2>"$WORK/py-del.err" || py_del_rc=$?
d_acq=$(grep -n '^sftp_helper .* acquire_lock ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
d_dir=$(grep -n '^sftp_helper .* delete ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
d_rn=$(grep -n '^sftp_helper .* renew_lock ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
d_df=$(grep -n '^sftp_helper .* delete_file domains/example.invalid/public_html/_history/codex/private/py-slug.bundle' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
d_rel=$(grep -n '^sftp_helper .* release_lock ' "$PY_SFTP_LOG" | head -n1 | cut -d: -f1 || true)
if [ "$py_del_rc" -eq 0 ] && [ -n "$d_acq" ] && [ -n "$d_dir" ] && [ -n "$d_rn" ] && [ -n "$d_df" ] && [ -n "$d_rel" ] \
   && [ "$d_acq" -lt "$d_dir" ] && [ "$d_dir" -lt "$d_rn" ] && [ "$d_rn" -lt "$d_df" ] && [ "$d_df" -lt "$d_rel" ]; then
  echo "PASS USE_PY=1 unpublish executes acquire_lock -> delete -> renew_lock -> delete_file -> release_lock"
else
  echo "FAIL: USE_PY=1 delete (rc=$py_del_rc acq=$d_acq del=$d_dir rn=$d_rn df=$d_df rel=$d_rel)"; cat "$PY_SFTP_LOG"; sed 's/^/  | /' "$WORK/py-del.err"; fails=$((fails+1))
fi
mv "$cfg.before-pysftp" "$cfg"
chmod 600 "$cfg"

# ---------- fresh, unprovisioned machine: not-ready, fail-closed ----------
mkdir -p "$WORK/empty-home"
expect 3 "publish without any config refuses (not-ready, never a silent fallback)" \
  -- env HOME="$WORK/empty-home" ARTIFACT_SFTP_MCP_CALL=1 bash "$PUB" --slug fresh "$good"
grep -q 'config not found' "$WORK/errout" \
  && echo "PASS fresh machine reports the missing config instead of assuming a backend" \
  || { echo "FAIL: fresh-machine message missing"; sed 's/^/  | /' "$WORK/errout"; fails=$((fails+1)); }

echo
if [ "$fails" -eq 0 ]; then echo "ALL CHECKS PASSED"; else echo "$fails CHECK(S) FAILED"; exit 1; fi
