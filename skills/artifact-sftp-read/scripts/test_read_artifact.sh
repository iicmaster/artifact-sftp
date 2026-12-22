#!/usr/bin/env bash
# Offline regression tests for the artifact-sftp local read-back resolver.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
READ="$SCRIPT_DIR/read-artifact.sh"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

direct_rc=0
env -u ARTIFACT_SFTP_MCP_CALL bash "$READ" --help >"$WORK/direct.out" 2>"$WORK/direct.err" || direct_rc=$?
[ "$direct_rc" -eq 10 ] && grep -Fq 'Artifact SFTP MCP' "$WORK/direct.err" \
  && echo "PASS direct read resolver is rejected outside MCP" \
  || { echo "FAIL: direct read resolver bypass was not rejected" >&2; exit 1; }
export ARTIFACT_SFTP_MCP_CALL=1
# Hermetic: cases that want the adapter interpreter set it explicitly.
unset ARTIFACT_SFTP_PYTHON
export HOME="$WORK/home"
mkdir -p "$HOME"

PROJECT="$WORK/project"
mkdir -p "$PROJECT/docs/artifacts/codex/private/report"
PROJECT=$(cd -P "$PROJECT" && pwd)
CURRENT="$PROJECT/docs/artifacts/codex/private/report/index.html"
SNAPSHOT="$PROJECT/docs/artifacts/codex/private/report/report--2--20260810T120000Z.html"
printf 'current artifact bytes' > "$CURRENT"
printf 'snapshot artifact bytes' > "$SNAPSHOT"
printf 'outside archive' > "$WORK/outside.html"
ln -s "$CURRENT" "$PROJECT/docs/artifacts/codex/private/report/symlink.html"

cd "$PROJECT"
fails=0

expect_path() { # description reference expected-path
  local desc=$1 reference=$2 want=$3 got='' rc=0
  got=$(bash "$READ" "$reference" 2>"$WORK/err") || rc=$?
  if [ "$rc" -eq 0 ] && [ "$got" = "$want" ]; then
    echo "PASS $desc"
  else
    echo "FAIL: $desc — want '$want', got exit $rc '$got'"; sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
  fi
}

expect_exit() { # exit-code description -- command...
  local want=$1 desc=$2 got=0
  shift 3
  "$@" >"$WORK/out" 2>"$WORK/err" || got=$?
  if [ "$got" -eq "$want" ]; then
    echo "PASS ($want) $desc"
  else
    echo "FAIL: $desc — want exit $want, got $got"; sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
  fi
}

expect_path "canonical URL resolves current archive" \
  'https://artifacts.example/codex/private/report/' "$CURRENT"
expect_path "index URL with query and fragment resolves current archive" \
  'https://artifacts.example/codex/private/report/index.html?preview=1#top' "$CURRENT"
expect_path "versioned snapshot URL resolves immutable archive" \
  'https://artifacts.example/codex/private/report/report--2--20260810T120000Z.html' "$SNAPSHOT"
expect_path "read-back line resolves its exact archive" "read-back: $CURRENT" "$CURRENT"
expect_path "relative archive path resolves from project root" \
  'docs/artifacts/codex/private/report/index.html' "$CURRENT"

# v1 project namespace: the first URL segment is a project id, not a tool.
PROJECT_ARCHIVE="$PROJECT/docs/artifacts/apollo/private/brief"
mkdir -p "$PROJECT_ARCHIVE"
PROJECT_CURRENT="$PROJECT_ARCHIVE/index.html"
printf 'v1 project archive bytes' > "$PROJECT_CURRENT"
expect_path "v1 project URL resolves the project archive" \
  'https://artifacts.example/apollo/private/brief/' "$PROJECT_CURRENT"
expect_path "v1 project relative archive reference resolves" \
  'docs/artifacts/apollo/private/brief/index.html' "$PROJECT_CURRENT"

from_elsewhere='' outside_rc=0
from_elsewhere=$(cd "$WORK" && bash "$READ" --project "$PROJECT" \
  'https://artifacts.example/codex/private/report/' 2>"$WORK/err") || outside_rc=$?
if [ "$outside_rc" -eq 0 ] && [ "$from_elsewhere" = "$CURRENT" ]; then
  echo "PASS --project resolves an artifact outside the current directory"
else
  echo "FAIL: --project should resolve from the publishing project — got exit $outside_rc '$from_elsewhere'"
  sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

content=$(bash "$READ" --cat 'https://artifacts.example/codex/private/report/' 2>"$WORK/err") || {
  echo "FAIL: --cat current artifact"; sed 's/^/  | /' "$WORK/err"; fails=$((fails+1));
}
[ "$content" = 'current artifact bytes' ] \
  && echo "PASS --cat streams resolved artifact bytes" \
  || { echo "FAIL: --cat did not stream current artifact bytes"; fails=$((fails+1)); }

expect_exit 2 "malformed URL is rejected without fetching it" -- \
  bash "$READ" 'https://artifacts.example/codex/private/../secret/'
expect_exit 2 "mismatched snapshot slug is rejected" -- \
  bash "$READ" 'https://artifacts.example/codex/private/report/other--2--20260810T120000Z.html'
expect_exit 3 "missing local archive is reported clearly" -- \
  bash "$READ" 'https://artifacts.example/codex/private/missing/'
expect_exit 2 "path outside local archive is rejected" -- bash "$READ" "$WORK/outside.html"
expect_exit 3 "symlinked archive is rejected" -- \
  bash "$READ" 'docs/artifacts/codex/private/report/symlink.html'

drive_rc=0
bash "$READ" 'E:\nonexistent\drive\index.html' >"$WORK/out" 2>"$WORK/err" || drive_rc=$?
if [ "$drive_rc" -eq 3 ] \
  && grep -Fq 'unavailable: E:/nonexistent/drive/index.html' "$WORK/err" \
  && ! grep -Fq "$PROJECT/E:" "$WORK/err"; then
  echo "PASS windows drive reference is absolute with slashes normalized"
else
  echo "FAIL: windows drive reference handling — want exit 3 with a normalized absolute candidate"
  sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

# Tier 2 success path: a remote fetch must emit its cache path through wpath()
# exactly like Tier 1 does. A stub sftp serves the fixture and a stub cygpath
# turns every -w call into a deterministic drive path, so the converted output
# is pinned here on any POSIX runner.
TIER2_FAKEBIN="$WORK/fakebin"
mkdir -p "$TIER2_FAKEBIN"
cat >"$TIER2_FAKEBIN/sftp" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
batch='' prev=''
for a in "$@"; do
  if [ "$prev" = '-b' ]; then batch=$a; fi
  prev=$a
done
[ -n "$batch" ] || exit 42
line=$(head -n1 "$batch")
case "$line" in
  get\ *)
    remote_path=$(printf '%s' "$line" | sed -E 's/^get "([^"]*)".*/\1/')
    local_path=$(printf '%s' "$line" | sed -E 's/^get "[^"]*" "([^"]*)".*/\1/')
    case "$remote_path" in
      *.bundle)
        if [ -n "${TIER2_BUNDLE_FIXTURE:-}" ] && [ -f "$TIER2_BUNDLE_FIXTURE" ]; then
          cat "$TIER2_BUNDLE_FIXTURE" > "$local_path"
        else
          exit 1
        fi
        ;;
      *)
        cat "$TIER2_FIXTURE" > "$local_path"
        ;;
    esac
    ;;
  *) exit 43 ;;
esac
STUB
cat >"$TIER2_FAKEBIN/cygpath" <<'STUB'
#!/usr/bin/env bash
printf 'E:\\fake%s\n' "$(printf '%s' "$2" | sed 's#/#\\#g')"
STUB
chmod 0755 "$TIER2_FAKEBIN/sftp" "$TIER2_FAKEBIN/cygpath"

TIER2_FIXTURE="$WORK/tier2-fixture.html"
printf 'tier 2 remote artifact bytes' > "$TIER2_FIXTURE"
TIER2_HOME="$WORK/tier2-home"
mkdir -p "$TIER2_HOME/.config/artifact-sftp"
: > "$TIER2_HOME/.config/artifact-sftp/known_hosts"
TIER2_CONFIG="$TIER2_HOME/.config/artifact-sftp/config"
printf 'SFTP_HOST=sftp.example\nSFTP_USER=tester\nREMOTE_DIR=/srv/artifacts\n' > "$TIER2_CONFIG"
chmod 0600 "$TIER2_CONFIG"

tier2_rc=0
tier2_got=$(env HOME="$TIER2_HOME" PATH="$TIER2_FAKEBIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" \
  bash "$READ" 'https://artifacts.example/codex/private/remote-doc/' 2>"$WORK/err") || tier2_rc=$?
tier2_want=$("$TIER2_FAKEBIN/cygpath" -w "$TIER2_HOME/.cache/artifact-sftp/remote/codex/private/remote-doc/index.html")
if [ "$tier2_rc" -eq 0 ] && [ "$tier2_got" = "$tier2_want" ]; then
  echo "PASS tier 2 remote fetch emits its cache path through wpath"
else
  echo "FAIL: tier 2 remote fetch — want '$tier2_want', got exit $tier2_rc '$tier2_got'"
  sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

tier2_cat=$(env HOME="$TIER2_HOME" PATH="$TIER2_FAKEBIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" \
  bash "$READ" --cat 'https://artifacts.example/codex/private/remote-doc/' 2>"$WORK/err")
if [ "$tier2_cat" = 'tier 2 remote artifact bytes' ]; then
  echo "PASS tier 2 --cat streams raw bytes without the drive-path wrapper"
else
  echo "FAIL: tier 2 --cat must stream raw bytes — got '$tier2_cat'"
  sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

# Tier 2 best-effort bundle sync: missing bundle does not fail HTML read, present bundle is cached.
TIER2_BUNDLE_CACHE="$TIER2_HOME/.cache/artifact-sftp/remote/codex/private/remote-doc/history.bundle"
if [ ! -e "$TIER2_BUNDLE_CACHE" ]; then
  echo "PASS tier 2 missing remote bundle does not fail HTML read"
else
  echo "FAIL: tier 2 missing bundle should not create cache file"; fails=$((fails+1))
fi

TIER2_BUNDLE_FIXTURE="$WORK/tier2-fixture.bundle"
HB_SCRIPT="$SCRIPT_DIR/../../artifact-sftp/scripts/history_bundle.py" python3 - "$TIER2_FIXTURE" "$TIER2_BUNDLE_FIXTURE" <<'MKBN'
import os, subprocess, sys
env = dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1")
helper = os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "..", "..")
subprocess.run(
    [sys.executable, os.environ["HB_SCRIPT"], "commit", sys.argv[1], sys.argv[2], "1", "20261222T010000Z"],
    env=env,
    check=True,
    stdout=subprocess.DEVNULL,
)
MKBN
tier2_b_rc=0
env HOME="$TIER2_HOME" PATH="$TIER2_FAKEBIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" TIER2_BUNDLE_FIXTURE="$TIER2_BUNDLE_FIXTURE" \
  bash "$READ" 'https://artifacts.example/codex/private/remote-doc/' >/dev/null 2>"$WORK/err" || tier2_b_rc=$?
if [ "$tier2_b_rc" -eq 0 ] && [ -f "$TIER2_BUNDLE_CACHE" ] && cmp -s "$TIER2_BUNDLE_FIXTURE" "$TIER2_BUNDLE_CACHE"; then
  echo "PASS tier 2 best-effort syncs valid remote history.bundle into cache dir"
else
  echo "FAIL: tier 2 bundle sync — rc=$tier2_b_rc"; sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

# Corrupt remote bundle must NOT overwrite a valid cached bundle (and HTML read still succeeds).
TIER2_CORRUPT_BUNDLE="$WORK/tier2-corrupt.bundle"
printf 'not-a-valid-bundle' > "$TIER2_CORRUPT_BUNDLE"
env HOME="$TIER2_HOME" PATH="$TIER2_FAKEBIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" TIER2_BUNDLE_FIXTURE="$TIER2_CORRUPT_BUNDLE" \
  bash "$READ" 'https://artifacts.example/codex/private/remote-doc/' >/dev/null 2>"$WORK/err" || fails=$((fails+1))
if cmp -s "$TIER2_BUNDLE_FIXTURE" "$TIER2_BUNDLE_CACHE"; then
  echo "PASS tier 2 corrupt remote bundle does not overwrite valid cached bundle"
else
  echo "FAIL: tier 2 corrupt bundle overwrote cache"; fails=$((fails+1))
fi

# S3 Tier 2 bundle sync + oversized bundle discarded without failing HTML read.
REAL_PY=$(command -v python3)
S3_READ_BIN="$WORK/s3-read-bin"
mkdir -p "$S3_READ_BIN"
cat >"$S3_READ_BIN/python3" <<S3READ
#!/usr/bin/env bash
case "\$1" in
  */s3_helper.py)
    op=\$2
    if [ "\$op" = "get" ]; then
      cp "\$TIER2_FIXTURE" "\$4"
      exit 0
    elif [ "\$op" = "get_bundle" ]; then
      echo "\$3" >> "\${S3_READ_LOG:?}"
      if [ -n "\${S3_READ_BUNDLE_FIXTURE:-}" ] && [ -f "\$S3_READ_BUNDLE_FIXTURE" ]; then
        cp "\$S3_READ_BUNDLE_FIXTURE" "\$4"
        echo 'etag:"r-etag"'
        exit 0
      fi
      exit 1
    fi
    exit 4
    ;;
  *) exec "$REAL_PY" "\$@" ;;
esac
S3READ
chmod +x "$S3_READ_BIN/python3"
S3_READ_HOME="$WORK/s3-read-home"
mkdir -p "$S3_READ_HOME/.config/artifact-sftp"
cat >"$S3_READ_HOME/.config/artifact-sftp/config" <<'EOF'
STORAGE_DRIVER=s3
S3_ENDPOINT=https://s3.example.invalid
S3_BUCKET=test-bucket
S3_ACCESS_KEY_ID=TESTKEY
S3_SECRET_ACCESS_KEY=TESTSECRET
S3_REGION=auto
EOF
chmod 0600 "$S3_READ_HOME/.config/artifact-sftp/config"
S3_READ_LOG="$WORK/s3-read.log"
: > "$S3_READ_LOG"
S3_CACHE_BUNDLE="$S3_READ_HOME/.cache/artifact-sftp/remote-s3/codex/private/s3-doc/history.bundle"
s3_out=$(env HOME="$S3_READ_HOME" PATH="$S3_READ_BIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" \
  S3_READ_BUNDLE_FIXTURE="$TIER2_BUNDLE_FIXTURE" S3_READ_LOG="$S3_READ_LOG" \
  bash "$READ" 'https://artifacts.example/codex/private/s3-doc/' 2>"$WORK/err") || fails=$((fails+1))
if grep -qxF '_history/codex/private/s3-doc.bundle' "$S3_READ_LOG" \
   && [ -f "$S3_CACHE_BUNDLE" ] && cmp -s "$TIER2_BUNDLE_FIXTURE" "$S3_CACHE_BUNDLE" \
   && ! printf '%s' "$s3_out" | grep -q 'etag:'; then
  echo "PASS tier 2 S3 syncs history.bundle cleanly without polluting stdout"
else
  echo "FAIL: tier 2 S3 bundle sync (out='$s3_out')"; cat "$S3_READ_LOG"; sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

# Oversized bundle (> 10 MiB) is skipped without failing HTML read.
TIER2_BIG_BUNDLE="$WORK/tier2-big.bundle"
python3 -c 'import sys; f=open(sys.argv[1],"wb"); f.seek(10*1024*1024); f.write(b"\x00"); f.close()' "$TIER2_BIG_BUNDLE"
rm -f "$S3_CACHE_BUNDLE"
env HOME="$S3_READ_HOME" PATH="$S3_READ_BIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" \
  S3_READ_BUNDLE_FIXTURE="$TIER2_BIG_BUNDLE" S3_READ_LOG="$S3_READ_LOG" \
  bash "$READ" 'https://artifacts.example/codex/private/s3-doc/' >/dev/null 2>"$WORK/err" || fails=$((fails+1))
if [ ! -e "$S3_CACHE_BUNDLE" ]; then
  echo "PASS tier 2 discards oversized bundle without failing HTML read"
else
  echo "FAIL: tier 2 cached oversized bundle"; fails=$((fails+1))
fi

# Stalling remote bundle download is bounded so HTML read still succeeds well under 20s.
cat > "$S3_READ_BIN/python3" <<S3SLOW
#!/usr/bin/env bash
case "\$1" in
  */s3_helper.py)
    op=\$2
    if [ "\$op" = "get" ]; then
      cp "\$TIER2_FIXTURE" "\$4"
      exit 0
    elif [ "\$op" = "get_bundle" ]; then
      sleep 10
      exit 0
    fi
    exit 4
    ;;
  *) exec "$REAL_PY" "\$@" ;;
esac
S3SLOW
chmod +x "$S3_READ_BIN/python3"
rm -f "$S3_READ_HOME/.cache/artifact-sftp/remote-s3/codex/private/s3-slow/index.html" "$S3_READ_HOME/.cache/artifact-sftp/remote-s3/codex/private/s3-slow/history.bundle"
t0=$(date +%s)
slow_rc=0
slow_out=$(env HOME="$S3_READ_HOME" PATH="$S3_READ_BIN:$PATH" TIER2_FIXTURE="$TIER2_FIXTURE" \
  bash "$READ" 'https://artifacts.example/codex/private/s3-slow/' 2>"$WORK/err") || slow_rc=$?
elapsed_slow=$(( $(date +%s) - t0 ))
if [ "$slow_rc" -eq 0 ] && [ -f "$slow_out" ] && [ "$elapsed_slow" -lt 8 ]; then
  echo "PASS tier 2 bounds stalling bundle sync (${elapsed_slow}s < 8s)"
else
  echo "FAIL: tier 2 slow bundle sync (rc=$slow_rc elapsed=${elapsed_slow}s out='$slow_out')"; sed 's/^/  | /' "$WORK/err"; fails=$((fails+1))
fi

if [ "$fails" -eq 0 ]; then
  echo "ALL CHECKS PASSED"
else
  exit 1
fi
