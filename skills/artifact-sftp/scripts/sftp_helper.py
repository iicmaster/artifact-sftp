#!/usr/bin/env python3
"""paramiko transport for publish.sh when the SFTP account is password-auth.

Used only when SFTP_PASS is set in the config. Reads the fixed config path itself,
so the password never crosses argv or the environment. Host key is verified against
the same pinned known_hosts file the OpenSSH path uses.

ops: exists RPATH | upload LOCAL RPATH [VERSIONED_NAME] | upload_file LOCAL RFILE
      | acquire_lock LOCKDIR TOKEN | renew_lock LOCKDIR TOKEN [LAST_RENEW_EPOCH] | release_lock LOCKDIR TOKEN
      | delete RPATH | delete_file RFILE | list RBASE | versions RPATH | get RFILE LFILE
Exit: 0 ok | 1 remote path confirmed absent (exists/get only) | 2 usage
      | 4 refused/failed (messages on stderr) | 5 concurrent lock conflict | 10 outside the MCP adapter

Exit 1 is reserved for a CONFIRMED remote ENOENT — the caller's overwrite guard
depends on that distinction (same contract as s3_helper.py). Every other failure —
a missing local config, a missing pinned known_hosts, DNS, connection, auth, host
key mismatch, a server refusal, an unexpected exception — exits 4, so a failure can
never be mistaken for a missing slug. Note: start_client(timeout=15) bounds SSH
negotiation only; the TCP connect itself is bounded by the caller's timeout.
"""
from __future__ import annotations

import contextlib
import errno
import io
import os
import re
import secrets
import sys
import time

CONFIG = os.path.expanduser("~/.config/artifact-sftp/config")
MAX_BYTES = 5 * 1024 * 1024  # 5 MiB safety ceiling for HTML artifacts
MAX_BUNDLE_BYTES = 10 * 1024 * 1024  # 10 MiB safety ceiling for history bundles

EXIT_USAGE = 2
EXIT_FAILED = 4
EXIT_CONFLICT = 5
LOCK_STALE_SECS = 300
LOCK_RENEW_MARGIN_SECS = 30
LOCK_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
LOCK_OWNER_RE = re.compile(r"^owner\.[A-Za-z0-9._-]{1,64}$")


def _lock_age_seconds(held_raw: str | None, stat_mtime: float | None, now: float) -> float | None:
    if held_raw:
        head = held_raw.split(":", 1)[0]
        if head.isdigit():
            return now - float(int(head))
    if isinstance(stat_mtime, (int, float)) and stat_mtime > 0:
        return now - float(stat_mtime)
    return None


def _validate_lock_args(lockdir: str, token: str | None = None) -> None:
    if not lockdir or lockdir.endswith("/") or ".." in lockdir.split("/"):
        _fail(f"invalid lock path: {lockdir!r}", EXIT_USAGE)
    if token is not None and not LOCK_TOKEN_RE.fullmatch(token):
        _fail("invalid lock token", EXIT_USAGE)


def _format_lock_payload(epoch: int, token: str) -> bytes:
    return f"{epoch:010d}:{token}\n".encode("utf-8")


def require_mcp_call():
    """Keep this transport internal to the Artifact SFTP MCP adapter."""

    if os.environ.get("ARTIFACT_SFTP_MCP_CALL") != "1":
        print(
            "sftp_helper.py is internal to Artifact SFTP MCP; AI agents must use artifact_sftp_* tools.",
            file=sys.stderr,
        )
        raise SystemExit(10)


def _fail(message, code=EXIT_FAILED):
    """Report on stderr and exit with an int code (s3_helper.py idiom).

    The stderr write is guarded: a closed stderr must not turn the exit code into
    an unhandled traceback, whose interpreter status (1) would read as "absent".
    """
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass
    raise SystemExit(code)


if "ARTIFACT_SFTP_PROFILE" in os.environ:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", os.environ["ARTIFACT_SFTP_PROFILE"]):
        _fail("invalid ARTIFACT_SFTP_PROFILE name")
    CONFIG = os.path.expanduser(
        f"~/.config/artifact-sftp/profiles/{os.environ['ARTIFACT_SFTP_PROFILE']}/config"
    )


def _remote_enoent(e):
    """True only for a REMOTE 'no such file' answer.

    Apply at remote SFTP call sites ONLY: local OSErrors (the config read, the
    pinned known_hosts load, local file opens inside put/get) share the errno
    space, so wrapping anything but a remote call in this predicate can turn a
    local failure into "remote absent". paramiko maps SSH_FX_NO_SUCH_FILE to
    IOError(errno.ENOENT, ...) and every other status to a DIFFERENT errno or to
    IOError(text) with errno None — so a present errno is authoritative and must
    never be overridden by message text (a server may word a permission denial
    "No such file or directory"); the string fallback applies only when the
    server sent no code at all.
    """
    if not isinstance(e, OSError):
        return False
    if e.errno is not None:
        return e.errno == errno.ENOENT
    return "No such file" in str(e)


def read_cfg():
    cfg = {}
    with open(CONFIG) as f:
        for raw in f:
            line = raw.rstrip("\n").rstrip("\r")
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            # The value is kept byte-for-byte. A password may legitimately start or end
            # with a space, and stripping it here would silently authenticate with the
            # wrong secret.
            cfg[k.strip()] = v
    return cfg


def connect(cfg):
    import paramiko

    host = cfg["SFTP_HOST"]
    port = int(cfg.get("SFTP_PORT", "22"))
    kh_path = os.path.expanduser(
        cfg.get("KNOWN_HOSTS", "~/.config/artifact-sftp/known_hosts")
    )
    t = None
    try:
        # A missing/unreadable pinned known_hosts is a LOCAL failure: it reaches the
        # handler below and exits 4, never the "absent" code 1.
        hostkeys = paramiko.hostkeys.HostKeys(kh_path)
        t = paramiko.Transport((host, port))  # DNS + TCP: gaierror / SSHException
        t.start_client(timeout=15)
        key = t.get_remote_server_key()
        lookup = host if port == 22 else f"[{host}]:{port}"
        if not hostkeys.check(lookup, key):
            _fail(f"host key verification failed (pinned known_hosts mismatch) host={lookup}")
        t.auth_password(cfg["SFTP_USER"], cfg["SFTP_PASS"])
        sftp = paramiko.SFTPClient.from_transport(t)
        if sftp is None:
            _fail("could not open the SFTP subsystem on the server")
        return t, sftp
    except SystemExit:
        with contextlib.suppress(Exception):
            if t is not None:
                t.close()
        raise
    except Exception as e:  # gaierror, SSHException, AuthenticationException, EOFError, ...
        with contextlib.suppress(Exception):
            if t is not None:
                t.close()
        _fail(f"connect/auth failed ({host}:{port}): {e!r}")


def mkdirs(sftp, path):
    cur = ""
    for part in [p for p in path.split("/") if p]:
        cur += "/" + part
        try:
            sftp.stat(cur)
        except Exception as e:
            if not _remote_enoent(e):
                raise  # e.g. permission denied: creating it would fail anyway — surface it
            sftp.mkdir(cur)  # lost create race -> server "Failure" -> global guard -> exit 4


def main():
    require_mcp_call()
    if len(sys.argv) < 3:
        _fail("usage: sftp_helper.py exists|upload|upload_file|acquire_lock|renew_lock|release_lock|delete|delete_file|list|versions|get ARGS", EXIT_USAGE)
    op = sys.argv[1]
    cfg = read_cfg()
    t, sftp = connect(cfg)
    try:
        if op == "exists":
            try:
                sftp.stat(sys.argv[2] + "/index.html")
            except Exception as e:
                if _remote_enoent(e):
                    raise SystemExit(1)  # confirmed: no live artifact at this path
                _fail(f"exists failed for {sys.argv[2]!r}: {e!r}")
        elif op == "upload":
            local, rpath = sys.argv[2], sys.argv[3]
            vname = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else None
            mkdirs(sftp, rpath)
            tmp, final = rpath + "/index.html.tmp", rpath + "/index.html"
            sftp.put(local, tmp)
            try:
                sftp.remove(final)
            except Exception as e:
                if not _remote_enoent(e):
                    raise  # first publish has no live index to remove; anything else must surface
            sftp.rename(tmp, final)
            targets = [final]
            if vname:
                sftp.put(local, rpath + "/" + vname)
                targets.append(rpath + "/" + vname)
            for tgt in targets:  # NOT `t` — that would shadow the Transport closed in finally
                try:
                    sftp.chmod(tgt, 0o644)
                except Exception:
                    pass  # some servers reject chmod; upload already live — never fail after it
        elif op == "upload_file":
            if len(sys.argv) < 4:
                _fail("usage: sftp_helper.py upload_file LOCAL RFILE", EXIT_USAGE)
            local, rfile = sys.argv[2], sys.argv[3]
            if not rfile or rfile.endswith("/") or ".." in rfile.split("/"):
                _fail(f"invalid remote file path: {rfile!r}", EXIT_USAGE)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(local, flags)
            except OSError as e:
                _fail(f"upload_file source must be a regular non-symlink file: {local} ({e})")
            import stat as _stat
            try:
                st = os.fstat(fd)
                if not _stat.S_ISREG(st.st_mode):
                    _fail(f"upload_file source must be a regular non-symlink file: {local}")
                with os.fdopen(fd, "rb") as handle:
                    fd = -1
                    data = handle.read(MAX_BUNDLE_BYTES + 1)
            finally:
                if fd >= 0:
                    os.close(fd)
            if len(data) > MAX_BUNDLE_BYTES:
                _fail(f"upload_file exceeds {MAX_BUNDLE_BYTES} byte safety ceiling")
            parent = os.path.dirname(rfile.rstrip("/"))
            if parent:
                mkdirs(sftp, parent)
            tag = f"{os.getpid()}.{secrets.token_hex(4)}"
            tmp = f"{rfile}.tmp.{tag}"
            bak = f"{rfile}.bak.{tag}"
            import io as _io
            tmp_active = False
            try:
                sftp.putfo(_io.BytesIO(data), tmp)
                tmp_active = True
                with contextlib.suppress(Exception):
                    sftp.chmod(tmp, 0o600)
                installed = False
                if hasattr(sftp, "posix_rename"):
                    try:
                        sftp.posix_rename(tmp, rfile)
                        tmp_active = False
                        installed = True
                    except (IOError, OSError):
                        installed = False
                if not installed:
                    exists = False
                    try:
                        sftp.stat(rfile)
                        exists = True
                    except Exception as e:
                        if not _remote_enoent(e):
                            raise
                    if not exists:
                        sftp.rename(tmp, rfile)
                        tmp_active = False
                    else:
                        # Safe backup-and-swap: never remove prior rfile before tmp is installed.
                        sftp.rename(rfile, bak)
                        try:
                            sftp.rename(tmp, rfile)
                            tmp_active = False
                        except Exception:
                            with contextlib.suppress(Exception):
                                sftp.rename(bak, rfile)
                            raise
                        st_after = sftp.stat(rfile)
                        after_size = getattr(st_after, "st_size", None)
                        if isinstance(after_size, int) and after_size != len(data):
                            with contextlib.suppress(Exception):
                                sftp.rename(rfile, tmp)
                                tmp_active = True
                            with contextlib.suppress(Exception):
                                sftp.rename(bak, rfile)
                            _fail(f"installed remote file {rfile!r} size mismatch ({after_size} != {len(data)})")
                        with contextlib.suppress(Exception):
                            sftp.remove(bak)
                st_check = sftp.stat(rfile)
                check_size = getattr(st_check, "st_size", None)
                if isinstance(check_size, int) and check_size != len(data):
                    _fail(f"installed remote file {rfile!r} size mismatch ({check_size} != {len(data)})")
            except Exception:
                if tmp_active:
                    with contextlib.suppress(Exception):
                        sftp.remove(tmp)
                raise
        elif op == "acquire_lock":
            if len(sys.argv) < 4:
                _fail("usage: sftp_helper.py acquire_lock LOCKDIR TOKEN", EXIT_USAGE)
            lockdir, token = sys.argv[2], sys.argv[3]
            _validate_lock_args(lockdir, token)
            parent = os.path.dirname(lockdir.rstrip("/"))
            if parent:
                mkdirs(sftp, parent)
            stage_dir = f"{lockdir}.stage.{token}"
            owner_name = f"owner.{token}"
            stage_owner = f"{stage_dir}/{owner_name}"
            now = int(time.time())
            payload = _format_lock_payload(now, token)

            def _cleanup_stage() -> None:
                with contextlib.suppress(Exception):
                    sftp.remove(stage_owner)
                with contextlib.suppress(Exception):
                    sftp.rmdir(stage_dir)

            try:
                sftp.mkdir(stage_dir)
                sftp.putfo(io.BytesIO(payload), stage_owner)
                with contextlib.suppress(Exception):
                    sftp.chmod(stage_owner, 0o600)
            except Exception:
                _cleanup_stage()
                raise

            acquired = False
            try:
                try:
                    sftp.rename(stage_dir, lockdir)
                    acquired = True
                except (IOError, OSError) as rename_exc:
                    try:
                        st_lock = sftp.stat(lockdir)
                    except Exception:
                        raise rename_exc
                    try:
                        entries = [e for e in sftp.listdir(lockdir) if e not in (".", "..")]
                    except Exception as e:
                        if _remote_enoent(e):
                            # Lock disappeared between stat and listdir; retry atomic rename once.
                            try:
                                sftp.rename(stage_dir, lockdir)
                                acquired = True
                            except (IOError, OSError):
                                _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                        else:
                            raise
                    if not acquired:
                        now_check = float(int(time.time()))
                        if not entries:
                            # Empty abandoned lock dir (crash between rm owner.* and rmdir).
                            try:
                                sftp.rmdir(lockdir)
                            except (IOError, OSError):
                                _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                            try:
                                sftp.rename(stage_dir, lockdir)
                                acquired = True
                            except (IOError, OSError):
                                _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                        else:
                            stale_entries: list[str] = []
                            for entry in entries:
                                if not (LOCK_OWNER_RE.fullmatch(entry) or entry == "nonce"):
                                    _fail(f"concurrent publish lock held (unknown entry): {lockdir}", EXIT_CONFLICT)
                                epath = f"{lockdir}/{entry}"
                                held_raw = None
                                emtime = getattr(st_lock, "st_mtime", None)
                                try:
                                    est = sftp.stat(epath)
                                    emtime = getattr(est, "st_mtime", emtime)
                                    ebuf = io.BytesIO()
                                    sftp.getfo(epath, ebuf)
                                    held_raw = ebuf.getvalue().decode("utf-8", errors="replace").strip()
                                except Exception as e:
                                    if _remote_enoent(e):
                                        continue
                                    _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                                age = _lock_age_seconds(held_raw, emtime, now_check)
                                if age is None or age <= LOCK_STALE_SECS:
                                    _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                                stale_entries.append(entry)
                            removed_any = False
                            for entry in stale_entries:
                                try:
                                    sftp.remove(f"{lockdir}/{entry}")
                                    removed_any = True
                                except Exception as e:
                                    if not _remote_enoent(e):
                                        _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                            if not removed_any:
                                _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                            try:
                                sftp.rmdir(lockdir)
                            except (IOError, OSError):
                                _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                            try:
                                sftp.rename(stage_dir, lockdir)
                                acquired = True
                            except (IOError, OSError):
                                _fail(f"concurrent publish lock held: {lockdir}", EXIT_CONFLICT)
                print(f"{now}")
            finally:
                if not acquired:
                    _cleanup_stage()
        elif op == "renew_lock":
            if len(sys.argv) < 4:
                _fail("usage: sftp_helper.py renew_lock LOCKDIR TOKEN [LAST_RENEW_EPOCH]", EXIT_USAGE)
            lockdir, token = sys.argv[2], sys.argv[3]
            _validate_lock_args(lockdir, token)
            last_renew: int | None = None
            if len(sys.argv) >= 5 and sys.argv[4]:
                if not sys.argv[4].isdigit():
                    _fail("invalid last_renew epoch", EXIT_USAGE)
                last_renew = int(sys.argv[4])
            now = int(time.time())
            max_age = LOCK_STALE_SECS - LOCK_RENEW_MARGIN_SECS
            if last_renew is not None and last_renew > 0 and (now - last_renew) >= max_age:
                _fail(f"publish lock lease expired locally before renewal: {lockdir}", EXIT_CONFLICT)
            owner_name = f"owner.{token}"
            owner_path = f"{lockdir}/{owner_name}"
            try:
                entries = [e for e in sftp.listdir(lockdir) if e not in (".", "..")]
            except Exception as e:
                if _remote_enoent(e):
                    _fail(f"publish lock lost: {lockdir}", EXIT_CONFLICT)
                _fail(f"renew_lock listdir failed for {lockdir!r}: {e!r}")
            if entries != [owner_name]:
                _fail(f"publish lock lost (unexpected entries): {lockdir}", EXIT_CONFLICT)
            try:
                buf = io.BytesIO()
                sftp.getfo(owner_path, buf)
                held_raw = buf.getvalue().decode("utf-8", errors="replace").strip()
            except Exception as e:
                if _remote_enoent(e):
                    _fail(f"publish lock lost: {lockdir}", EXIT_CONFLICT)
                _fail(f"renew_lock read failed for {lockdir!r}: {e!r}")
            head = held_raw.split(":", 1)[0]
            if not head.isdigit() or (now - int(head)) >= max_age:
                _fail(f"publish lock lease expired before renewal: {lockdir}", EXIT_CONFLICT)
            # Open with r+ (no O_CREAT): fails ENOENT atomically if owner file was removed.
            try:
                with sftp.open(owner_path, "r+") as fh:
                    fh.write(_format_lock_payload(now, token))
            except Exception as e:
                if _remote_enoent(e):
                    _fail(f"publish lock lost during renewal: {lockdir}", EXIT_CONFLICT)
                _fail(f"renew_lock write failed for {lockdir!r}: {e!r}")
            try:
                post_entries = [e for e in sftp.listdir(lockdir) if e not in (".", "..")]
            except Exception as e:
                _fail(f"publish lock lost after renewal: {lockdir} ({e!r})", EXIT_CONFLICT)
            if post_entries != [owner_name]:
                _fail(f"publish lock lost (replaced during renewal): {lockdir}", EXIT_CONFLICT)
            print(f"{now}")
        elif op == "release_lock":
            if len(sys.argv) < 4:
                _fail("usage: sftp_helper.py release_lock LOCKDIR TOKEN", EXIT_USAGE)
            lockdir, token = sys.argv[2], sys.argv[3]
            _validate_lock_args(lockdir, token)
            owner_path = f"{lockdir}/owner.{token}"
            # Remove ONLY our own owner file; POSIX rmdir never removes a dir holding another owner's file.
            try:
                sftp.remove(owner_path)
            except Exception as e:
                if not _remote_enoent(e):
                    _fail(f"release_lock remove failed for {owner_path!r}: {e!r}")
            with contextlib.suppress(Exception):
                sftp.rmdir(lockdir)
        elif op == "delete_file":
            rfile = sys.argv[2]
            if not rfile or rfile.endswith("/") or ".." in rfile.split("/"):
                _fail(f"invalid remote file path: {rfile!r}", EXIT_USAGE)
            try:
                sftp.remove(rfile)
            except Exception as e:
                if not _remote_enoent(e):
                    _fail(f"delete_file failed for {rfile!r}: {e!r}")
        elif op == "delete":
            rpath = sys.argv[2]
            try:
                names = sftp.listdir(rpath)
            except Exception as e:
                # If the directory does not exist, consider it already deleted (idempotent).
                if not _remote_enoent(e):
                    _fail(f"delete failed for {rpath!r}: {e!r}")
            else:
                for name in names:
                    try:
                        sftp.remove(rpath + "/" + name)
                    except Exception as e:
                        if not _remote_enoent(e):
                            _fail(f"delete failed for {rpath}/{name}: {e!r}")
                try:
                    sftp.rmdir(rpath)
                except Exception as e:
                    if not _remote_enoent(e):
                        _fail(f"delete failed for {rpath!r}: {e!r}")
        elif op == "versions":
            try:
                names = sorted(sftp.listdir(sys.argv[2]))  # materialize before printing
            except Exception as e:
                if _remote_enoent(e):
                    names = []  # slug dir doesn't exist yet -> no versions, not a failure
                else:
                    _fail(f"versions failed for {sys.argv[2]!r}: {e!r}")
            for name in names:
                print(name)
        elif op == "get":
            rfile, lfile = sys.argv[2], sys.argv[3]
            try:
                st = sftp.stat(rfile)  # remote-only probe: local errors are impossible here
            except Exception as e:
                if _remote_enoent(e):
                    raise SystemExit(1)  # genuinely absent — read-artifact.sh maps 1 to not-found
                _fail(f"get failed for {rfile!r}: {e!r}")
            remote_size = getattr(st, "st_size", None)
            size_limit = MAX_BUNDLE_BYTES if rfile.endswith(".bundle") else MAX_BYTES
            if isinstance(remote_size, int) and remote_size > size_limit:
                _fail(f"remote file {rfile!r} exceeds {size_limit} byte safety ceiling ({remote_size} bytes)")
            sftp.get(rfile, lfile)  # a local write error -> global guard -> exit 4
        elif op == "list":
            base = sys.argv[2]
            for vis in ("private", "public"):
                try:
                    names = sorted(sftp.listdir(f"{base}/{vis}"))
                except Exception as e:
                    if _remote_enoent(e):
                        continue  # visibility dir not created yet on a fresh host
                    _fail(f"list failed for {base}/{vis}: {e!r}")
                for name in names:
                    print(f"{vis}/{name}")
        else:
            _fail(f"unknown op: {op}", EXIT_USAGE)
    finally:
        with contextlib.suppress(Exception):
            t.close()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # nothing may exit 1 by accident — 1 means "confirmed absent"
        _fail(f"sftp_helper failed: {e!r}")
