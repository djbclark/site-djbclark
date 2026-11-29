#!/usr/bin/env python3
"""Run caller-owned executable drop-in scripts from <state-dir>/checks.d/ on fleet-watch's schedule.
No model, stdlib only.

  fleet-watch checks-d [--state-dir D] ls
  fleet-watch checks-d [--state-dir D] run [--dry-run] [--timeout SECS] [--total-timeout SECS]
  fleet-watch checks-d [--state-dir D] --scheduled

Security and isolation invariants:
  - <state-dir> and <state-dir>/checks.d must be real directories (O_NOFOLLOW), owned by
    the current effective UID, and not group- or world-writable (mode & 0o022 == 0).
  - Each drop-in name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ (hidden dotfiles and
    backup/doc suffixes such as .tmp, .bak, .disabled, .md, .txt, .json are skipped).
  - Regular files and symlinks to regular files are supported: symlinks must be owned by
    the current effective UID, and every ancestor directory of the resolved target must be
    owned by the current effective UID or root with (mode & 0o022) == 0. The target itself
    must be a regular file (S_ISREG, opened with O_NOFOLLOW | O_NONBLOCK), owned by the
    current effective UID, not group/world-writable, and owner-executable (mode & 0o100).
  - Scripts run one at a time in sorted name order under an exclusive flock on
    <state-dir>/checks.d.lock (0600, O_NOFOLLOW). In --scheduled mode, an already-held lock
    exits 0 quietly so overlapping launchd runs never pile up.
  - Each script runs in its own process group (start_new_session=True) with bounded
    per-script and total-pass timeouts (SIGTERM then SIGKILL on the process group if
    exceeded) and bounded stdout/stderr capture (32 KiB per stream).
  - Zero secrets on argv. Scripts receive FLEET_WATCH_STATE_DIR, FLEET_WATCH_CHECKS_D_DIR,
    FLEET_WATCH_DRY_RUN, FLEET_WATCH_SCHEDULED, plus inherited HERMES_BIN / HERMES_PING_TARGET.
  - --dry-run validates and prints the execution plan without executing arbitrary scripts.
  - Failure of one script never stops later scripts. Consecutive failures are tracked in
    <state-dir>/checks-d-state.json (0600, atomic write): after FLEET_WATCH_CHECKS_D_FAIL_AFTER
    consecutive failures (default 3), one sanitized Hermes ping is sent (script name + exit
    code / timeout only, never raw script output), and one recovery ping when it succeeds again.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SKIP_SUFFIXES = (".tmp", ".bak", ".disabled", ".orig", ".swp", ".md", ".txt", ".json", "~")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")

DEFAULT_SCRIPT_TIMEOUT = 60.0
MIN_SCRIPT_TIMEOUT = 1.0
MAX_SCRIPT_TIMEOUT = 300.0
DEFAULT_TOTAL_TIMEOUT = 180.0
MAX_TOTAL_TIMEOUT = 600.0
DEFAULT_FAIL_AFTER = 3
MAX_OUTPUT_BYTES = 32 * 1024
MAX_STATE_BYTES = 256 * 1024
TERM_GRACE_SECS = 2.0
DEFAULT_TARGET = "telegram:838808636:44130"


@dataclass
class CheckEntry:
    name: str
    valid: bool
    resolved: str | None = None
    reason: str = ""


def _sanitize(text: str, limit: int = 120) -> str:
    cleaned = CTRL_RE.sub(" ", text).strip()
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(lo, min(hi, val))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(lo, min(hi, val))


def _default_state_dir() -> Path:
    raw = os.environ.get("FLEET_WATCH_STATE", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "state" / "fleet-watch"


def _open_dir_nofollow(path: Path) -> tuple[int | None, os.stat_result | None, str | None]:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return None, None, f"not a real directory ({exc.strerror})"
        return None, None, f"cannot open directory ({exc.strerror})"
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        return None, None, f"cannot stat directory ({exc.strerror})"
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        return None, None, "not a directory"
    return fd, st, None


def _check_owned_dir(path: Path, *, allow_root: bool = False) -> str | None:
    uid = os.geteuid()
    fd, st, err = _open_dir_nofollow(path)
    if err is not None or fd is None or st is None:
        return err or "unavailable"
    try:
        allowed_uids = {uid, 0} if allow_root else {uid}
        if st.st_uid not in allowed_uids:
            return f"untrusted owner uid={st.st_uid}"
        if (st.st_mode & 0o022) != 0:
            return f"group/world writable mode={oct(stat.S_IMODE(st.st_mode))}"
        return None
    finally:
        os.close(fd)


def _verify_ancestors_trusted(resolved_file: Path) -> str | None:
    """Verify every ancestor directory of resolved_file is owned by caller or root and safe.

    The immediate parent must not be group/world writable. Higher ancestors may be root-owned
    sticky directories (e.g. /tmp with mode 1777 on Linux) because the sticky bit prevents
    non-owners from replacing an owned child directory.
    """
    uid = os.geteuid()
    immediate_parent = resolved_file.parent
    cur = immediate_parent
    seen: set[Path] = set()
    while True:
        if cur in seen:
            break
        seen.add(cur)
        try:
            st = os.lstat(cur)
        except OSError as exc:
            return f"cannot stat ancestor {cur}: {exc.strerror}"
        if stat.S_ISLNK(st.st_mode):
            return f"unexpected symlink ancestor {cur}"
        if not stat.S_ISDIR(st.st_mode):
            return f"non-directory ancestor {cur}"
        if st.st_uid not in (uid, 0):
            return f"untrusted ancestor owner uid={st.st_uid} on {cur}"
        if (st.st_mode & 0o022) != 0:
            is_root_sticky_higher = (
                cur != immediate_parent
                and st.st_uid == 0
                and (st.st_mode & stat.S_ISVTX) != 0
            )
            if not is_root_sticky_higher:
                return f"writable ancestor {cur} mode={oct(stat.S_IMODE(st.st_mode))}"
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _verify_target_file(path: Path) -> str | None:
    uid = os.geteuid()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return f"cannot open target ({exc.strerror})"
    try:
        st = os.fstat(fd)
    except OSError as exc:
        return f"cannot stat target ({exc.strerror})"
    finally:
        os.close(fd)
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if st.st_uid != uid:
        return f"untrusted owner uid={st.st_uid}"
    if (st.st_mode & 0o022) != 0:
        return f"group/world writable mode={oct(stat.S_IMODE(st.st_mode))}"
    if (st.st_mode & 0o100) == 0:
        return "not owner-executable"
    return None


def _inspect_entry(checks_dir: Path, dir_fd: int, name: str) -> CheckEntry | None:
    if name.startswith(".") or name.endswith(SKIP_SUFFIXES):
        return None
    if not NAME_RE.match(name):
        return CheckEntry(name=_sanitize(name, 60), valid=False, reason="invalid filename")

    uid = os.geteuid()
    try:
        lst = os.lstat(name, dir_fd=dir_fd)
    except OSError as exc:
        return CheckEntry(name=name, valid=False, reason=f"lstat failed ({exc.strerror})")

    if stat.S_ISLNK(lst.st_mode):
        if lst.st_uid != uid:
            return CheckEntry(name=name, valid=False, reason=f"symlink untrusted owner uid={lst.st_uid}")
        raw_path = checks_dir / name
        resolved = Path(os.path.realpath(str(raw_path)))
        anc_err = _verify_ancestors_trusted(resolved)
        if anc_err is not None:
            return CheckEntry(name=name, valid=False, resolved=str(resolved), reason=anc_err)
        file_err = _verify_target_file(resolved)
        if file_err is not None:
            return CheckEntry(name=name, valid=False, resolved=str(resolved), reason=file_err)
        return CheckEntry(name=name, valid=True, resolved=str(resolved))

    if not stat.S_ISREG(lst.st_mode):
        return CheckEntry(name=name, valid=False, reason="not a regular file or symlink")

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        return CheckEntry(name=name, valid=False, reason=f"open failed ({exc.strerror})")
    try:
        st = os.fstat(fd)
    except OSError as exc:
        return CheckEntry(name=name, valid=False, reason=f"fstat failed ({exc.strerror})")
    finally:
        os.close(fd)

    if not stat.S_ISREG(st.st_mode):
        return CheckEntry(name=name, valid=False, reason="not a regular file")
    if st.st_uid != uid:
        return CheckEntry(name=name, valid=False, reason=f"untrusted owner uid={st.st_uid}")
    if (st.st_mode & 0o022) != 0:
        return CheckEntry(name=name, valid=False, reason=f"group/world writable mode={oct(stat.S_IMODE(st.st_mode))}")
    if (st.st_mode & 0o100) == 0:
        return CheckEntry(name=name, valid=False, reason="not owner-executable")
    resolved = Path(os.path.realpath(str(checks_dir / name)))
    return CheckEntry(name=name, valid=True, resolved=str(resolved))


def discover_checks(state_dir: Path) -> tuple[list[CheckEntry], str | None]:
    """Validate state_dir and checks.d, then return sorted discovered entries.

    Returns (entries, fatal_error). Missing checks.d returns ([], None).
    """
    checks_dir = state_dir / "checks.d"
    if not checks_dir.exists() and not checks_dir.is_symlink():
        return [], None

    state_err = _check_owned_dir(state_dir, allow_root=False)
    if state_err is not None:
        return [], f"state dir {state_dir}: {state_err}"

    dir_fd, st, open_err = _open_dir_nofollow(checks_dir)
    if open_err == "missing":
        return [], None
    if open_err is not None or dir_fd is None or st is None:
        return [], f"checks.d {checks_dir}: {open_err}"
    try:
        uid = os.geteuid()
        if st.st_uid != uid:
            return [], f"checks.d {checks_dir}: untrusted owner uid={st.st_uid}"
        if (st.st_mode & 0o022) != 0:
            return [], f"checks.d {checks_dir}: group/world writable mode={oct(stat.S_IMODE(st.st_mode))}"
        anc_err = _verify_ancestors_trusted(Path(os.path.realpath(str(checks_dir))) / "placeholder")
        if anc_err is not None:
            return [], f"checks.d {checks_dir}: {anc_err}"
        names = sorted(os.listdir(dir_fd))
        entries: list[CheckEntry] = []
        for name in names:
            entry = _inspect_entry(checks_dir, dir_fd, name)
            if entry is not None:
                entries.append(entry)
        return entries, None
    finally:
        os.close(dir_fd)


def _acquire_lock(state_dir: Path, *, nonblocking: bool) -> tuple[int | None, str | None]:
    lock_path = state_dir / "checks.d.lock"
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        return None, f"cannot open lock {lock_path}: {exc.strerror}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            os.close(fd)
            return None, f"unsafe lock file {lock_path}"
        os.fchmod(fd, 0o600)
        op = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        try:
            fcntl.flock(fd, op)
        except BlockingIOError:
            os.close(fd)
            return None, "locked"
        return fd, None
    except OSError as exc:
        os.close(fd)
        return None, f"lock failed: {exc.strerror}"


def _load_state(state_path: Path) -> dict[str, dict[str, Any]]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(str(state_path), flags)
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_size > MAX_STATE_BYTES:
            return {}
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_STATE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_STATE_BYTES:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    scripts = data.get("scripts")
    if not isinstance(scripts, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in scripts.items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k] = {
                "failures": int(v.get("failures", 0)) if isinstance(v.get("failures"), int) else 0,
                "alerted": bool(v.get("alerted", False)),
            }
    return out


def _save_state(state_path: Path, scripts: dict[str, dict[str, Any]]) -> None:
    payload = json.dumps({"version": 1, "scripts": scripts}, sort_keys=True, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".checks-d-state.", suffix=".tmp", dir=str(state_path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(state_path))
    except OSError:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_hermes() -> tuple[str | None, str]:
    hermes = os.environ.get("HERMES_BIN") or os.environ.get("FLEET_WATCH_HERMES") or ""
    if not hermes:
        hermes = shutil.which("hermes") or str(Path.home() / ".local" / "bin" / "hermes")
    target = os.environ.get("HERMES_PING_TARGET") or os.environ.get("FLEET_WATCH_TO") or ""
    if not target:
        inbox_bin = Path(__file__).resolve().parent / "inbox-target"
        if inbox_bin.is_file() and os.access(str(inbox_bin), os.X_OK):
            try:
                r = subprocess.run([str(inbox_bin)], capture_output=True, text=True, timeout=5)
                if r.returncode == 0 and r.stdout.strip():
                    target = r.stdout.strip().splitlines()[0].strip()
            except (OSError, subprocess.SubprocessError):
                pass
    return (hermes if hermes and os.path.isfile(hermes) and os.access(hermes, os.X_OK) else None), (target or DEFAULT_TARGET)


def _send_ping(message: str) -> bool:
    hermes, target = _resolve_hermes()
    if not hermes:
        print(f"checks.d: hermes binary unavailable; skipped ping: {_sanitize(message, 160)}", file=sys.stderr)
        return False
    try:
        r = subprocess.run(
            [hermes, "send", target, message],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _terminate_pgrp(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=TERM_GRACE_SECS)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=TERM_GRACE_SECS)
    except subprocess.TimeoutExpired:
        pass


def _read_bounded_file(fobj, limit: int) -> str:
    fobj.seek(0)
    raw = fobj.read(limit + 1)
    truncated = len(raw) > limit
    text = raw[:limit].decode("utf-8", errors="replace")
    return text + (" [truncated]" if truncated else "")


def _run_one_script(
    entry: CheckEntry,
    *,
    state_dir: Path,
    timeout: float,
    scheduled: bool,
) -> tuple[bool, str, str]:
    """Execute one validated drop-in script with bounded timeout and output.

    Returns (ok, status_label, detail).
    """
    assert entry.resolved is not None
    # Re-verify target permissions right before exec to narrow any race window.
    target = Path(entry.resolved)
    anc_err = _verify_ancestors_trusted(target)
    if anc_err is not None:
        return False, "skipped", anc_err
    file_err = _verify_target_file(target)
    if file_err is not None:
        return False, "skipped", file_err

    env = dict(os.environ)
    env["FLEET_WATCH_STATE_DIR"] = str(state_dir)
    env["FLEET_WATCH_CHECKS_D_DIR"] = str(state_dir / "checks.d")
    env["FLEET_WATCH_DRY_RUN"] = "0"
    env["FLEET_WATCH_SCHEDULED"] = "1" if scheduled else "0"

    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        try:
            proc = subprocess.Popen(
                [entry.resolved],
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            return False, "exec-error", _sanitize(str(exc), 120)

        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_pgrp(proc)
            return False, "timeout", f"timed out after {timeout:g}s"

        if rc == 0:
            return True, "ok", ""
        err_txt = _read_bounded_file(err_f, MAX_OUTPUT_BYTES).strip()
        out_txt = _read_bounded_file(out_f, MAX_OUTPUT_BYTES).strip()
        first_line = (err_txt or out_txt).splitlines()[:1]
        detail = _sanitize(first_line[0], 120) if first_line else ""
        return False, f"exit {rc}", detail


def cmd_ls(state_dir: Path) -> int:
    entries, fatal = discover_checks(state_dir)
    if fatal is not None:
        print(f"checks.d: error: {fatal}", file=sys.stderr)
        return 1
    if not entries:
        print(f"checks.d: none in {state_dir / 'checks.d'}")
        return 0
    for e in entries:
        if e.valid:
            print(f"ok\t{e.name}\t{e.resolved}")
        else:
            print(f"skip\t{e.name}\t{e.reason}")
    return 0


def cmd_run(
    state_dir: Path,
    *,
    dry_run: bool,
    scheduled: bool,
    script_timeout: float,
    total_timeout: float,
    fail_after: int,
) -> int:
    entries, fatal = discover_checks(state_dir)
    if fatal is not None:
        print(f"checks.d: error: {fatal}", file=sys.stderr)
        return 1
    if not entries:
        return 0

    if dry_run:
        for e in entries:
            if e.valid:
                print(f"would-run\t{e.name}\t{e.resolved}\ttimeout={script_timeout:g}s")
            else:
                print(f"skip\t{e.name}\t{e.reason}", file=sys.stderr)
        return 0

    lock_fd, lock_err = _acquire_lock(state_dir, nonblocking=scheduled)
    if lock_err == "locked":
        return 0
    if lock_err is not None or lock_fd is None:
        print(f"checks.d: error: {lock_err}", file=sys.stderr)
        return 1

    try:
        state_path = state_dir / "checks-d-state.json"
        state = _load_state(state_path)
        valid_names = {e.name for e in entries if e.valid}
        # Prune state for removed scripts so stale entries do not accumulate forever.
        state = {k: v for k, v in state.items() if k in valid_names}

        pass_deadline = time.monotonic() + total_timeout
        had_failure = False

        for e in entries:
            if not e.valid:
                print(f"checks.d: skip {e.name}: {e.reason}", file=sys.stderr)
                continue
            rem = pass_deadline - time.monotonic()
            if rem <= 0:
                print(
                    f"checks.d: total pass budget ({total_timeout:g}s) exhausted before {e.name}",
                    file=sys.stderr,
                )
                had_failure = True
                break
            per_timeout = min(script_timeout, rem)
            ok, status_label, detail = _run_one_script(
                e,
                state_dir=state_dir,
                timeout=per_timeout,
                scheduled=scheduled,
            )
            rec = state.setdefault(e.name, {"failures": 0, "alerted": False})
            if ok:
                was_alerted = bool(rec.get("alerted"))
                rec["failures"] = 0
                if was_alerted:
                    if _send_ping(f"checks.d: {e.name} recovered"):
                        rec["alerted"] = False
                if not scheduled:
                    print(f"ok\t{e.name}")
            else:
                had_failure = True
                rec["failures"] = int(rec.get("failures", 0)) + 1
                msg_line = f"checks.d: {e.name} {status_label}" + (f": {detail}" if detail else "")
                print(msg_line, file=sys.stderr)
                if rec["failures"] >= fail_after and not rec.get("alerted"):
                    if _send_ping(f"checks.d: {e.name} failed {rec['failures']}x ({status_label})"):
                        rec["alerted"] = True

        _save_state(state_path, state)
        return 1 if had_failure else 0
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fleet-watch checks-d",
        description="List or run executable drop-in scripts in <state-dir>/checks.d/.",
    )
    parser.add_argument("--state-dir", default=None, help="State directory (default: $FLEET_WATCH_STATE or ~/.local/state/fleet-watch)")
    parser.add_argument("--scheduled", action="store_true", help="Scheduled run mode (non-blocking lock, quiet on success)")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("ls", help="List checks.d drop-in scripts and validation status")
    p_run = sub.add_parser("run", help="Run valid executable drop-in scripts")
    p_run.add_argument("--dry-run", action="store_true", help="Validate and print execution plan without running scripts")
    p_run.add_argument("--timeout", type=float, default=None, help="Per-script timeout in seconds (1..300)")
    p_run.add_argument("--total-timeout", type=float, default=None, help="Total pass timeout in seconds (1..600)")

    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir) if args.state_dir else _default_state_dir()

    script_timeout = _env_float("FLEET_WATCH_CHECKS_D_TIMEOUT", DEFAULT_SCRIPT_TIMEOUT, MIN_SCRIPT_TIMEOUT, MAX_SCRIPT_TIMEOUT)
    total_timeout = _env_float("FLEET_WATCH_CHECKS_D_TOTAL_TIMEOUT", DEFAULT_TOTAL_TIMEOUT, MIN_SCRIPT_TIMEOUT, MAX_TOTAL_TIMEOUT)
    fail_after = _env_int("FLEET_WATCH_CHECKS_D_FAIL_AFTER", DEFAULT_FAIL_AFTER, 1, 100)

    if args.scheduled and args.cmd is None:
        return cmd_run(
            state_dir,
            dry_run=False,
            scheduled=True,
            script_timeout=script_timeout,
            total_timeout=total_timeout,
            fail_after=fail_after,
        )
    if args.cmd == "ls":
        return cmd_ls(state_dir)
    if args.cmd == "run":
        if args.timeout is not None:
            if not math.isfinite(args.timeout):
                print("checks.d: error: --timeout must be finite", file=sys.stderr)
                return 2
            script_timeout = max(MIN_SCRIPT_TIMEOUT, min(MAX_SCRIPT_TIMEOUT, args.timeout))
        if args.total_timeout is not None:
            if not math.isfinite(args.total_timeout):
                print("checks.d: error: --total-timeout must be finite", file=sys.stderr)
                return 2
            total_timeout = max(MIN_SCRIPT_TIMEOUT, min(MAX_TOTAL_TIMEOUT, args.total_timeout))
        return cmd_run(
            state_dir,
            dry_run=args.dry_run,
            scheduled=args.scheduled,
            script_timeout=script_timeout,
            total_timeout=total_timeout,
            fail_after=fail_after,
        )
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
