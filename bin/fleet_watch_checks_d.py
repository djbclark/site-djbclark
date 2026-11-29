#!/usr/bin/env python3
"""Run caller-owned executable drop-in scripts from <state-dir>/checks.d/ on fleet-watch's schedule.
No model, stdlib only.

  fleet-watch checks-d [--state-dir D] ls
  fleet-watch checks-d [--state-dir D] run [--dry-run] [--show-output] [--timeout SECS] [--total-timeout SECS]
  fleet-watch checks-d [--state-dir D] --scheduled

Environment:
  FLEET_WATCH_STATE                   state directory (default ~/.local/state/fleet-watch)
  FLEET_WATCH_CHECKS_D_TIMEOUT        per-script timeout in seconds (default 60, 1..300)
  FLEET_WATCH_CHECKS_D_TOTAL_TIMEOUT  total pass timeout in seconds (default 180, 1..600)
  FLEET_WATCH_CHECKS_D_FAIL_AFTER     consecutive failures before Hermes alert (default 3, 1..100)
  HERMES_BIN / HERMES_PING_TARGET     Hermes binary and target (inherited from fleet-watch)

Security and isolation invariants:
  - Every component of <state-dir> is validated (any symlink prefix such as macOS /var ->
    /private/var must be caller- or root-owned in a trusted parent), and <state-dir> itself
    is pinned to an open O_DIRECTORY|O_NOFOLLOW descriptor (`state_fd`) owned by the caller
    with (mode & 0o022) == 0. All lock, state, and checks.d operations use `dir_fd=state_fd`.
  - <state-dir>/checks.d must be a real directory (O_NOFOLLOW), owned by the caller, with
    (mode & 0o022) == 0.
  - Each drop-in name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ (dotfiles and backup/doc
    suffixes such as .tmp, .bak, .disabled, .md, .txt, .json are skipped).
  - Regular files and caller-owned symlinks to regular files are supported; every ancestor
    directory of the resolved target must be caller- or root-owned and non-group/world-writable
    (root-owned sticky higher ancestors such as /tmp on Linux are allowed; immediate parents
    must never be group/world-writable). The target itself must be a regular file opened with
    O_NOFOLLOW|O_NONBLOCK, owned by the caller, non-group/world-writable, and owner-executable.
  - Scripts run one at a time in sorted name order under an exclusive flock on checks.d.lock
    (0600, O_NOFOLLOW, dir_fd=state_fd; unsafe existing lock files are rejected before chmod).
  - Each script runs in its own session (start_new_session=True) with live bounded stdout/stderr
    draining (32 KiB cap per stream in memory, excess discarded on the fly — no unbounded temp
    files). On timeout, SIGTERM is sent to the entire process group, followed by waiting until
    the whole group exits (killpg(pgid, 0) -> ESRCH) or SIGKILLing remaining group members.
  - Scheduled and default diagnostics print only generated status (script name + exit code or
    timeout), never raw script output; pass --show-output on manual `run` to inspect output.
  - Total pass budget (--total-timeout) covers both script execution and queued Hermes pings.
  - State persistence (<state-dir>/checks-d-state.json, 0600, atomic dir_fd replace) is bounded
    to MAX_TRACKED_SCRIPTS and MAX_STATE_BYTES, and surfaces load/save errors explicitly.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import json
import math
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
SKIP_SUFFIXES = (".tmp", ".bak", ".disabled", ".orig", ".swp", ".md", ".txt", ".json", "~")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")

DEFAULT_SCRIPT_TIMEOUT = 60.0
MIN_SCRIPT_TIMEOUT = 1.0
MAX_SCRIPT_TIMEOUT = 300.0
DEFAULT_TOTAL_TIMEOUT = 180.0
MAX_TOTAL_TIMEOUT = 600.0
DEFAULT_FAIL_AFTER = 3
MAX_OUTPUT_BYTES = 32 * 1024
MAX_STATE_BYTES = 256 * 1024
MAX_TRACKED_SCRIPTS = 500
TERM_GRACE_SECS = 2.0
KILL_REAP_SECS = 2.0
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


def _verify_dir_mode(st: os.stat_result, path_label: str, *, uid: int, allow_root: bool, allow_root_sticky: bool) -> str | None:
    if not stat.S_ISDIR(st.st_mode):
        return f"not a directory: {path_label}"
    allowed = {uid, 0} if allow_root else {uid}
    if st.st_uid not in allowed:
        return f"untrusted owner uid={st.st_uid} on {path_label}"
    if (st.st_mode & 0o022) != 0:
        if not (allow_root_sticky and st.st_uid == 0 and (st.st_mode & stat.S_ISVTX) != 0):
            return f"group/world writable mode={oct(stat.S_IMODE(st.st_mode))} on {path_label}"
    return None


def _verify_path_components_and_ancestors(path: Path, *, allow_terminal_symlink: bool = False) -> str | None:
    """Verify every component along the supplied path (including intermediate symlinks) and its resolved ancestors."""
    uid = os.geteuid()
    abs_path = Path(os.path.abspath(str(path)))
    parts = abs_path.parts
    cur = Path(parts[0])
    for idx in range(1, len(parts)):
        is_last = idx == len(parts) - 1
        cur = cur / parts[idx]
        try:
            lst = os.lstat(cur)
        except OSError as exc:
            return f"cannot lstat {cur}: {exc.strerror}"
        if stat.S_ISLNK(lst.st_mode):
            if is_last and not allow_terminal_symlink:
                return f"symlink not allowed: {cur}"
            if lst.st_uid not in (uid, 0):
                return f"untrusted symlink owner uid={lst.st_uid} on {cur}"
            parent_st = os.lstat(cur.parent)
            p_err = _verify_dir_mode(parent_st, str(cur.parent), uid=uid, allow_root=True, allow_root_sticky=True)
            if p_err is not None:
                return p_err
    return None


def _verify_ancestors_trusted(resolved_file: Path) -> str | None:
    """Verify every ancestor directory of resolved_file is owned by caller or root and safe.

    The immediate parent must not be group/world writable. Higher ancestors may be root-owned
    sticky directories (e.g. /tmp with mode 1777 on Linux).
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
        err = _verify_dir_mode(
            st,
            str(cur),
            uid=uid,
            allow_root=True,
            allow_root_sticky=(cur != immediate_parent),
        )
        if err is not None:
            return err
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _open_pinned_state_dir(state_dir: Path) -> tuple[int | None, Path | None, str | None]:
    """Validate state_dir (rejecting untrusted symlink prefixes) and return an anchored O_DIRECTORY fd."""
    comp_err = _verify_path_components_and_ancestors(state_dir, allow_terminal_symlink=False)
    if comp_err is not None:
        return None, None, f"state dir {state_dir}: {comp_err}"
    resolved = Path(os.path.realpath(str(state_dir)))
    anc_err = _verify_ancestors_trusted(resolved / "placeholder")
    if anc_err is not None:
        return None, None, f"state dir {state_dir}: {anc_err}"
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(str(resolved), flags)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as exc:
        return None, None, f"state dir {state_dir}: cannot open ({exc.strerror})"
    try:
        st = os.fstat(fd)
        err = _verify_dir_mode(st, str(state_dir), uid=os.geteuid(), allow_root=False, allow_root_sticky=False)
        if err is not None:
            os.close(fd)
            return None, None, f"state dir {state_dir}: {err}"
        return fd, resolved, None
    except OSError as exc:
        os.close(fd)
        return None, None, f"state dir {state_dir}: stat failed ({exc.strerror})"


def _open_verified_target(path: Path) -> tuple[int | None, os.stat_result | None, str | None]:
    uid = os.geteuid()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        return None, None, f"cannot open target ({exc.strerror})"
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        return None, None, f"cannot stat target ({exc.strerror})"
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        return None, None, "not a regular file"
    if st.st_uid != uid:
        os.close(fd)
        return None, None, f"untrusted owner uid={st.st_uid}"
    if (st.st_mode & 0o022) != 0:
        os.close(fd)
        return None, None, f"group/world writable mode={oct(stat.S_IMODE(st.st_mode))}"
    if (st.st_mode & 0o100) == 0:
        os.close(fd)
        return None, None, "not owner-executable"
    return fd, st, None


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
        fd, _, file_err = _open_verified_target(resolved)
        if fd is not None:
            os.close(fd)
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
    resolved = checks_dir / name
    return CheckEntry(name=name, valid=True, resolved=str(resolved))


def discover_checks_anchored(state_dir: Path) -> tuple[int | None, Path | None, list[CheckEntry], str | None]:
    """Pin state_dir to an fd, validate checks.d relative to it, and list sorted entries.

    Returns (state_fd, resolved_state_dir, entries, fatal_error). Caller must close state_fd
    if not None. Missing state_dir or missing checks.d returns (None, None, [], None).
    """
    state_fd, resolved_state, state_err = _open_pinned_state_dir(state_dir)
    if state_err == "missing":
        return None, None, [], None
    if state_err is not None or state_fd is None or resolved_state is None:
        return None, None, [], state_err or "state dir unavailable"

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        checks_fd = os.open("checks.d", flags, dir_fd=state_fd)
    except FileNotFoundError:
        os.close(state_fd)
        return None, None, [], None
    except OSError as exc:
        os.close(state_fd)
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return None, None, [], f"checks.d {resolved_state / 'checks.d'}: not a real directory ({exc.strerror})"
        return None, None, [], f"checks.d {resolved_state / 'checks.d'}: cannot open ({exc.strerror})"

    try:
        st = os.fstat(checks_fd)
        err = _verify_dir_mode(
            st,
            str(resolved_state / "checks.d"),
            uid=os.geteuid(),
            allow_root=False,
            allow_root_sticky=False,
        )
        if err is not None:
            os.close(state_fd)
            return None, None, [], f"checks.d {resolved_state / 'checks.d'}: {err}"
        checks_dir = resolved_state / "checks.d"
        names = sorted(os.listdir(checks_fd))
        entries: list[CheckEntry] = []
        for name in names:
            entry = _inspect_entry(checks_dir, checks_fd, name)
            if entry is not None:
                entries.append(entry)
        return state_fd, resolved_state, entries, None
    except OSError as exc:
        os.close(state_fd)
        return None, None, [], f"checks.d scan failed: {exc.strerror}"
    finally:
        os.close(checks_fd)


def _acquire_lock(state_fd: int, *, nonblocking: bool) -> tuple[int | None, str | None]:
    """Acquire exclusive flock on checks.d.lock anchored to state_fd; reject unsafe existing locks before chmod."""
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open("checks.d.lock", flags, 0o600, dir_fd=state_fd)
    except OSError as exc:
        return None, f"cannot open checks.d.lock: {exc.strerror}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            os.close(fd)
            return None, "unsafe checks.d.lock (non-regular or wrong owner)"
        if (st.st_mode & 0o077) != 0:
            os.close(fd)
            return None, f"unsafe checks.d.lock permissions mode={oct(stat.S_IMODE(st.st_mode))}"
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


def _load_state(state_fd: int) -> tuple[dict[str, dict[str, Any]], str | None]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open("checks-d-state.json", flags, dir_fd=state_fd)
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"cannot open checks-d-state.json ({exc.strerror})"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            return {}, "unsafe checks-d-state.json (non-regular or wrong owner)"
        if (st.st_mode & 0o077) != 0:
            return {}, f"unsafe checks-d-state.json mode={oct(stat.S_IMODE(st.st_mode))}"
        if st.st_size > MAX_STATE_BYTES:
            return {}, f"checks-d-state.json exceeds {MAX_STATE_BYTES} byte cap"
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(MAX_STATE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_STATE_BYTES:
        return {}, f"checks-d-state.json exceeds {MAX_STATE_BYTES} byte cap"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return {}, f"corrupt checks-d-state.json ({exc})"
    if not isinstance(data, dict) or not isinstance(data.get("scripts"), dict):
        return {}, "malformed checks-d-state.json structure"
    out: dict[str, dict[str, Any]] = {}
    for k, v in data["scripts"].items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k] = {
                "failures": int(v.get("failures", 0)) if isinstance(v.get("failures"), int) and not isinstance(v.get("failures"), bool) else 0,
                "alerted": bool(v.get("alerted", False)),
            }
    return out, None


def _save_state(state_fd: int, scripts: dict[str, dict[str, Any]]) -> str | None:
    """Bound and atomically persist state anchored to state_fd."""
    # Keep failing/alerted entries first, then alphabetically up to MAX_TRACKED_SCRIPTS.
    if len(scripts) > MAX_TRACKED_SCRIPTS:
        prioritized = sorted(
            scripts.items(),
            key=lambda kv: (0 if (kv[1].get("alerted") or kv[1].get("failures", 0) > 0) else 1, kv[0]),
        )[:MAX_TRACKED_SCRIPTS]
        bounded = dict(prioritized)
    else:
        bounded = dict(scripts)
    payload_bytes = (json.dumps({"version": 1, "scripts": bounded}, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(payload_bytes) > MAX_STATE_BYTES:
        return f"serialized state ({len(payload_bytes)}B) exceeds {MAX_STATE_BYTES}B cap"

    tmp_name = f".checks-d-state.{os.getpid()}.{time.monotonic_ns()}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = -1
    try:
        fd = os.open(tmp_name, flags, 0o600, dir_fd=state_fd)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(payload_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, "checks-d-state.json", src_dir_fd=state_fd, dst_dir_fd=state_fd)
        return None
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=state_fd)
        except OSError:
            pass
        return f"cannot save checks-d-state.json ({exc.strerror})"


def _resolve_hermes(budget_s: float) -> tuple[str | None, str]:
    hermes = os.environ.get("HERMES_BIN") or os.environ.get("FLEET_WATCH_HERMES") or ""
    if not hermes:
        hermes = shutil.which("hermes") or str(Path.home() / ".local" / "bin" / "hermes")
    target = os.environ.get("HERMES_PING_TARGET") or os.environ.get("FLEET_WATCH_TO") or ""
    if not target and budget_s > 0.5:
        inbox_bin = Path(__file__).resolve().parent / "inbox-target"
        if inbox_bin.is_file() and os.access(str(inbox_bin), os.X_OK):
            try:
                r = subprocess.run(
                    [str(inbox_bin)],
                    capture_output=True,
                    text=True,
                    timeout=min(5.0, budget_s),
                )
                if r.returncode == 0 and r.stdout.strip():
                    target = r.stdout.strip().splitlines()[0].strip()
            except (OSError, subprocess.SubprocessError):
                pass
    return (hermes if hermes and os.path.isfile(hermes) and os.access(hermes, os.X_OK) else None), (target or DEFAULT_TARGET)


def _send_ping(message: str, *, deadline_mono: float) -> bool:
    rem = deadline_mono - time.monotonic()
    if rem <= 0.5:
        print(f"checks.d: pass budget exhausted; deferred ping: {_sanitize(message, 160)}", file=sys.stderr)
        return False
    hermes, target = _resolve_hermes(min(5.0, rem))
    if not hermes:
        print(f"checks.d: hermes binary unavailable; skipped ping: {_sanitize(message, 160)}", file=sys.stderr)
        return False
    rem = deadline_mono - time.monotonic()
    if rem <= 0.5:
        print(f"checks.d: pass budget exhausted; deferred ping: {_sanitize(message, 160)}", file=sys.stderr)
        return False
    try:
        r = subprocess.run(
            [hermes, "send", target, message],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=min(20.0, rem),
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _pgrp_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_pgrp(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the entire process group, waiting until ALL group members exit or SIGKILLing survivors."""
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    grace_end = time.monotonic() + TERM_GRACE_SECS
    while time.monotonic() < grace_end:
        if proc.poll() is None:
            try:
                proc.wait(timeout=min(0.05, max(0.01, grace_end - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is not None and not _pgrp_alive(pgid):
            return
        time.sleep(0.05)

    # Leader or surviving children are still alive in the process group -> SIGKILL the whole group.
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass

    reap_end = time.monotonic() + KILL_REAP_SECS
    while time.monotonic() < reap_end:
        if proc.poll() is None:
            try:
                proc.wait(timeout=min(0.05, max(0.01, reap_end - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is not None and not _pgrp_alive(pgid):
            return
        time.sleep(0.05)


def _run_one_script(
    entry: CheckEntry,
    *,
    state_dir: Path,
    timeout: float,
    scheduled: bool,
) -> tuple[bool, str, str]:
    """Execute one validated drop-in script with live bounded output capture and full pgrp teardown.

    Returns (ok, status_label, bounded_output_excerpt).
    """
    assert entry.resolved is not None
    target = Path(entry.resolved)
    anc_err = _verify_ancestors_trusted(target)
    if anc_err is not None:
        return False, "skipped", anc_err
    tfd, tst, file_err = _open_verified_target(target)
    if file_err is not None or tfd is None or tst is None:
        if tfd is not None:
            os.close(tfd)
        return False, "skipped", file_err or "invalid target"

    env = dict(os.environ)
    env["FLEET_WATCH_STATE_DIR"] = str(state_dir)
    env["FLEET_WATCH_CHECKS_D_DIR"] = str(state_dir / "checks.d")
    env["FLEET_WATCH_DRY_RUN"] = "0"
    env["FLEET_WATCH_SCHEDULED"] = "1" if scheduled else "0"

    try:
        # Confirm pathname still refers to the exact pinned inode right before spawn.
        lst = os.lstat(entry.resolved)
        if lst.st_dev != tst.st_dev or lst.st_ino != tst.st_ino:
            return False, "skipped", "target changed before exec"
        proc = subprocess.Popen(
            [entry.resolved],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        return False, "exec-error", _sanitize(str(exc), 120)
    finally:
        os.close(tfd)

    assert proc.stdout is not None and proc.stderr is not None
    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)

    out_buf = bytearray()
    err_buf = bytearray()
    open_fds = {out_fd: out_buf, err_fd: err_buf}
    deadline = time.monotonic() + timeout
    timed_out = False

    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            if open_fds:
                ready, _, _ = select.select(list(open_fds.keys()), [], [], min(0.1, rem))
                for fd in ready:
                    try:
                        chunk = os.read(fd, 8192)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        open_fds.pop(fd, None)
                    else:
                        buf = open_fds[fd]
                        if len(buf) < MAX_OUTPUT_BYTES:
                            take = MAX_OUTPUT_BYTES - len(buf)
                            buf.extend(chunk[:take])
            if proc.poll() is not None and not open_fds:
                break
            if not open_fds and proc.poll() is None:
                try:
                    proc.wait(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    pass
    finally:
        if timed_out:
            _terminate_pgrp(proc)
        try:
            proc.stdout.close()
        except OSError:
            pass
        try:
            proc.stderr.close()
        except OSError:
            pass

    if timed_out:
        return False, "timeout", f"timed out after {timeout:g}s"

    rc = proc.poll()
    if rc == 0:
        return True, "ok", ""
    err_txt = err_buf.decode("utf-8", errors="replace").strip()
    out_txt = out_buf.decode("utf-8", errors="replace").strip()
    first_line = (err_txt or out_txt).splitlines()[:1]
    detail = _sanitize(first_line[0], 120) if first_line else ""
    return False, f"exit {rc}", detail


def cmd_ls(state_dir: Path) -> int:
    state_fd, resolved, entries, fatal = discover_checks_anchored(state_dir)
    if state_fd is not None:
        os.close(state_fd)
    if fatal is not None:
        print(f"checks.d: error: {fatal}", file=sys.stderr)
        return 1
    if not entries:
        loc = (resolved / "checks.d") if resolved else (state_dir / "checks.d")
        print(f"checks.d: none in {loc}")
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
    show_output: bool,
    script_timeout: float,
    total_timeout: float,
    fail_after: int,
) -> int:
    state_fd, resolved_state, entries, fatal = discover_checks_anchored(state_dir)
    if fatal is not None:
        if state_fd is not None:
            os.close(state_fd)
        print(f"checks.d: error: {fatal}", file=sys.stderr)
        return 1
    if state_fd is None or resolved_state is None or not entries:
        if state_fd is not None:
            os.close(state_fd)
        return 0

    if dry_run:
        os.close(state_fd)
        for e in entries:
            if e.valid:
                print(f"would-run\t{e.name}\t{e.resolved}\ttimeout={script_timeout:g}s")
            else:
                print(f"skip\t{e.name}\t{e.reason}", file=sys.stderr)
        return 0

    try:
        lock_fd, lock_err = _acquire_lock(state_fd, nonblocking=scheduled)
        if lock_err == "locked":
            return 0
        if lock_err is not None or lock_fd is None:
            print(f"checks.d: error: {lock_err}", file=sys.stderr)
            return 1

        try:
            state, load_err = _load_state(state_fd)
            if load_err is not None:
                print(f"checks.d: warning: {load_err}; starting fresh state", file=sys.stderr)
            valid_names = {e.name for e in entries if e.valid}
            state = {k: v for k, v in state.items() if k in valid_names}

            pass_deadline = time.monotonic() + total_timeout
            had_failure = False
            pending_pings: list[tuple[str, str, str]] = []  # (script_name, kind, message)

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
                    state_dir=resolved_state,
                    timeout=per_timeout,
                    scheduled=scheduled,
                )
                rec = state.setdefault(e.name, {"failures": 0, "alerted": False})
                if ok:
                    was_alerted = bool(rec.get("alerted"))
                    rec["failures"] = 0
                    if was_alerted:
                        pending_pings.append((e.name, "recover", f"checks.d: {e.name} recovered"))
                    if not scheduled:
                        print(f"ok\t{e.name}")
                else:
                    had_failure = True
                    rec["failures"] = int(rec.get("failures", 0)) + 1
                    # Scheduled/default diagnostics never emit raw script output (rule 3).
                    if show_output and not scheduled and detail:
                        print(f"checks.d: {e.name} {status_label}: {detail}", file=sys.stderr)
                    else:
                        print(f"checks.d: {e.name} {status_label}", file=sys.stderr)
                    if rec["failures"] >= fail_after and not rec.get("alerted"):
                        pending_pings.append(
                            (e.name, "alert", f"checks.d: {e.name} failed {rec['failures']}x ({status_label})")
                        )

            # Deliver queued pings within the same total pass deadline so notifications never starve checks.
            for script_name, kind, msg in pending_pings:
                if _send_ping(msg, deadline_mono=pass_deadline):
                    rec = state.get(script_name)
                    if rec is not None:
                        rec["alerted"] = (kind == "alert")

            save_err = _save_state(state_fd, state)
            if save_err is not None:
                print(f"checks.d: error: {save_err}", file=sys.stderr)
                return 1
            return 1 if had_failure else 0
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
    finally:
        os.close(state_fd)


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
    p_run.add_argument("--show-output", action="store_true", help="Include sanitized first line of failed script output on stderr (manual run only)")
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
            show_output=False,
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
            show_output=bool(args.show_output and not args.scheduled),
            script_timeout=script_timeout,
            total_timeout=total_timeout,
            fail_after=fail_after,
        )
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
