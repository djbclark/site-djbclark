"""Tests for bin/fleet_watch_checks_d.py (fleet-watch executable checks.d/ drop-in runner)."""
from __future__ import annotations

import fcntl
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "bin" / "fleet_watch_checks_d.py"


def _make_script(path: Path, body: str, mode: int = 0o755) -> Path:
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _make_fake_hermes(tmp_path: Path, *, sleep_s: float = 0.0) -> tuple[Path, Path]:
    log = tmp_path / "hermes.log"
    bin_path = tmp_path / "fake-hermes"
    bin_path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json, sys, time
            from pathlib import Path
            if {sleep_s!r} > 0:
                time.sleep({sleep_s!r})
            with Path({str(log)!r}).open("a", encoding="utf-8") as f:
                f.write(json.dumps(sys.argv[1:]) + "\\n")
            """
        ),
        encoding="utf-8",
    )
    bin_path.chmod(0o755)
    return bin_path, log


def _run(args: list[str], *, env: dict[str, str] | None = None, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        capture_output=True,
        text=True,
        env=merged,
        timeout=timeout,
    )


def _setup_state(tmp_path: Path) -> tuple[Path, Path]:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    state_dir.chmod(0o700)
    checks_dir = state_dir / "checks.d"
    checks_dir.mkdir(mode=0o700)
    checks_dir.chmod(0o700)
    return state_dir, checks_dir


def test_missing_checks_d_is_noop(tmp_path: Path):
    # Missing explicit state root itself must also be a quiet no-op (not a fatal error).
    missing_state = tmp_path / "does-not-exist" / "nested"
    r_missing = _run(["--state-dir", str(missing_state), "--scheduled"])
    assert r_missing.returncode == 0, r_missing.stderr
    assert r_missing.stdout == ""
    r_missing_ls = _run(["--state-dir", str(missing_state), "ls"])
    assert r_missing_ls.returncode == 0
    assert "none" in r_missing_ls.stdout

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    r_run = _run(["--state-dir", str(state_dir), "--scheduled"])
    assert r_run.returncode == 0, r_run.stderr
    assert r_run.stdout == ""
    r_ls = _run(["--state-dir", str(state_dir), "ls"])
    assert r_ls.returncode == 0
    assert "none" in r_ls.stdout


def test_sorted_execution_regular_and_symlink_and_env(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    order_log = tmp_path / "order.log"
    ext_dir = tmp_path / "ext-repo"
    ext_dir.mkdir(mode=0o755)
    ext_dir.chmod(0o755)

    _make_script(
        checks_dir / "10-first.sh",
        f'printf "first|%s|%s|%s\\n" "$FLEET_WATCH_STATE_DIR" "$FLEET_WATCH_CHECKS_D_DIR" "$FLEET_WATCH_SCHEDULED" >> {str(order_log)!r}',
        mode=0o700,
    )
    target = _make_script(
        ext_dir / "repin-check.sh",
        f'printf "second\\n" >> {str(order_log)!r}',
        mode=0o755,
    )
    (checks_dir / "20-symlink.sh").symlink_to(target)
    _make_script(checks_dir / ".hidden.sh", 'exit 99')
    _make_script(checks_dir / "99-disabled.sh.disabled", 'exit 99')
    (checks_dir / "README.md").write_text("notes\n", encoding="utf-8")

    # Dry-run must list plan without executing scripts.
    r_dry = _run(["--state-dir", str(state_dir), "run", "--dry-run"])
    assert r_dry.returncode == 0, r_dry.stderr
    assert "would-run\t10-first.sh" in r_dry.stdout
    assert "would-run\t20-symlink.sh" in r_dry.stdout
    assert not order_log.exists()

    # Actual run executes in sorted order with resolved env.
    r_run = _run(["--state-dir", str(state_dir), "--scheduled"])
    assert r_run.returncode == 0, r_run.stderr
    lines = order_log.read_text(encoding="utf-8").splitlines()
    resolved_state = state_dir.resolve()
    assert lines == [
        f"first|{resolved_state}|{resolved_state / 'checks.d'}|1",
        "second",
    ]


def test_rejects_unsafe_dir_lock_and_entries(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    ran_log = tmp_path / "ran.log"

    _make_script(checks_dir / "01-nonexec.sh", f'echo bad >> {str(ran_log)!r}', mode=0o600)
    _make_script(checks_dir / "02-writable.sh", f'echo bad >> {str(ran_log)!r}', mode=0o775)
    writable_dir = tmp_path / "writable-dir"
    writable_dir.mkdir(mode=0o777)
    writable_dir.chmod(0o777)
    bad_target = _make_script(writable_dir / "evil.sh", f'echo bad >> {str(ran_log)!r}', mode=0o755)
    (checks_dir / "03-bad-anc.sh").symlink_to(bad_target)
    _make_script(checks_dir / "04-good.sh", f'echo good >> {str(ran_log)!r}', mode=0o700)

    r_ls = _run(["--state-dir", str(state_dir), "ls"])
    assert r_ls.returncode == 0
    assert "skip\t01-nonexec.sh\tnot owner-executable" in r_ls.stdout
    assert "skip\t02-writable.sh\tgroup/world writable" in r_ls.stdout
    assert "skip\t03-bad-anc.sh\tgroup/world writable" in r_ls.stdout
    assert "ok\t04-good.sh" in r_ls.stdout

    r_run = _run(["--state-dir", str(state_dir), "run"])
    assert r_run.returncode == 0, r_run.stderr
    assert ran_log.read_text(encoding="utf-8").splitlines() == ["good"]

    # Unsafe pre-existing lock file (0644) must be rejected without modifying its mode.
    lock_path = state_dir / "checks.d.lock"
    lock_path.chmod(0o644)
    r_bad_lock = _run(["--state-dir", str(state_dir), "run"])
    assert r_bad_lock.returncode == 1
    assert "unsafe checks.d.lock permissions" in r_bad_lock.stderr
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o644
    lock_path.chmod(0o600)

    # Group-writable checks.d must fail closed.
    checks_dir.chmod(0o770)
    r_bad_dir = _run(["--state-dir", str(state_dir), "run"])
    assert r_bad_dir.returncode == 1
    assert "group/world writable" in r_bad_dir.stderr
    checks_dir.chmod(0o700)

    # Symlinked checks.d must fail closed.
    real_other = tmp_path / "other"
    real_other.mkdir(mode=0o700)
    state2 = tmp_path / "state2"
    state2.mkdir(mode=0o700)
    (state2 / "checks.d").symlink_to(real_other)
    r_sym_dir = _run(["--state-dir", str(state2), "run"])
    assert r_sym_dir.returncode == 1
    assert "not a real directory" in r_sym_dir.stderr

    # State dir reached via a writable parent must fail closed on the writable hop.
    (writable_dir / "link-state").symlink_to(state_dir)
    r_sym_state = _run(["--state-dir", str(writable_dir / "link-state"), "run"])
    assert r_sym_state.returncode == 1
    assert "group/world writable" in r_sym_state.stderr

    # Terminal symlink state dir even inside a trusted parent must fail closed.
    (tmp_path / "direct-link-state").symlink_to(state_dir)
    r_direct_sym = _run(["--state-dir", str(tmp_path / "direct-link-state"), "run"])
    assert r_direct_sym.returncode == 1
    assert "symlink not allowed" in r_direct_sym.stderr


def test_failure_isolation_no_raw_output_in_scheduled_log_and_recovery(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    hermes_bin, hermes_log = _make_fake_hermes(tmp_path)
    flag = tmp_path / "should_pass"
    ran2 = tmp_path / "ran2"

    _make_script(
        checks_dir / "10-flaky.sh",
        f'if [[ -f {str(flag)!r} ]]; then exit 0; fi\necho "SECRET_TOKEN_XYZ_123" >&2\nexit 7',
        mode=0o700,
    )
    _make_script(checks_dir / "20-after.sh", f'echo ok >> {str(ran2)!r}', mode=0o700)

    env = {
        "HERMES_BIN": str(hermes_bin),
        "HERMES_PING_TARGET": "telegram:test",
        "FLEET_WATCH_CHECKS_D_FAIL_AFTER": "2",
    }

    # Failure 1: no ping yet, raw secret output must NOT appear in scheduled stderr, script 2 still ran.
    r1 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r1.returncode == 1
    assert "SECRET_TOKEN_XYZ_123" not in r1.stderr
    assert "10-flaky.sh exit 7" in r1.stderr
    assert not hermes_log.exists()
    assert len(ran2.read_text(encoding="utf-8").splitlines()) == 1

    # Failure 2: crosses fail_after=2 -> one sanitized ping (no raw output in ping OR stderr!).
    r2 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r2.returncode == 1
    assert "SECRET_TOKEN_XYZ_123" not in r2.stderr
    pings = hermes_log.read_text(encoding="utf-8").splitlines()
    assert len(pings) == 1
    assert "checks.d: 10-flaky.sh failed 2x (exit 7)" in pings[0]
    assert "SECRET_TOKEN_XYZ_123" not in pings[0]

    # Manual --show-output explicitly surfaces the sanitized excerpt for interactive debugging.
    r_show = _run(["--state-dir", str(state_dir), "run", "--show-output"], env=env)
    assert r_show.returncode == 1
    assert "SECRET_TOKEN_XYZ_123" in r_show.stderr
    assert len(hermes_log.read_text(encoding="utf-8").splitlines()) == 1

    # Recovery -> one recovery ping.
    flag.write_text("ok", encoding="utf-8")
    r4 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r4.returncode == 0, r4.stderr
    pings = hermes_log.read_text(encoding="utf-8").splitlines()
    assert len(pings) == 2
    assert "checks.d: 10-flaky.sh recovered" in pings[1]
    assert stat.S_IMODE((state_dir / "checks-d-state.json").stat().st_mode) == 0o600


def test_timeout_kills_surviving_pgrp_children_after_leader_exits(tmp_path: Path):
    """P2 regression: even if the leader traps SIGTERM and exits early, surviving group members are SIGKILLed."""
    state_dir, checks_dir = _setup_state(tmp_path)
    child_pid_file = tmp_path / "child.pid"
    after_log = tmp_path / "after.log"

    # Spawn a grandchild that ignores SIGTERM; leader exits immediately on SIGTERM, leaving grandchild behind.
    _make_script(
        checks_dir / "10-orphan-child.sh",
        textwrap.dedent(
            f"""\
            python3 -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)' &
            echo $! > {str(child_pid_file)!r}
            trap 'exit 0' TERM
            while true; do sleep 0.1; done
            """
        ),
        mode=0o700,
    )
    _make_script(checks_dir / "20-fast.sh", f'echo fast >> {str(after_log)!r}', mode=0o700)

    r = _run(["--state-dir", str(state_dir), "run", "--timeout", "1"])
    assert r.returncode == 1
    assert "10-orphan-child.sh timeout" in r.stderr
    assert after_log.read_text(encoding="utf-8").splitlines() == ["fast"]

    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    # Give kernel a brief moment to finish reaping, then verify the grandchild is truly dead.
    alive = True
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert not alive, f"surviving pgrp grandchild pid={child_pid} was not killed"


def test_live_bounded_output_drains_large_stream_and_budget_covers_pings(tmp_path: Path):
    """P2 regressions: large output streams drain cleanly in memory, and queued pings do not starve later scripts."""
    state_dir, checks_dir = _setup_state(tmp_path)
    hermes_bin, hermes_log = _make_fake_hermes(tmp_path, sleep_s=0.1)
    ran2 = tmp_path / "ran2.log"

    # Emit 256 KiB to both stdout and stderr (well over 64 KiB pipe buffer and 32 KiB cap), then exit 1.
    _make_script(
        checks_dir / "10-noisy.sh",
        'python3 -c \'import sys; sys.stdout.write("A"*262144); sys.stderr.write("B"*262144)\'; exit 1',
        mode=0o700,
    )
    _make_script(checks_dir / "20-second.sh", f'echo ok >> {str(ran2)!r}', mode=0o700)

    env = {
        "HERMES_BIN": str(hermes_bin),
        "HERMES_PING_TARGET": "telegram:test",
        "FLEET_WATCH_CHECKS_D_FAIL_AFTER": "1",
    }
    r = _run(["--state-dir", str(state_dir), "run", "--timeout", "5", "--total-timeout", "5"], env=env)
    assert r.returncode == 1
    assert ran2.read_text(encoding="utf-8").splitlines() == ["ok"]
    assert hermes_log.exists() and "10-noisy.sh failed 1x (exit 1)" in hermes_log.read_text(encoding="utf-8")


def test_corrupt_state_surfaces_warning_and_scheduled_skips_when_locked(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    marker = tmp_path / "ran.marker"
    _make_script(checks_dir / "10-job.sh", f'touch {str(marker)!r}', mode=0o700)

    # Corrupt state file surfaces explicit warning rather than silently resetting.
    state_file = state_dir / "checks-d-state.json"
    state_file.write_text("{corrupt", encoding="utf-8")
    state_file.chmod(0o600)
    r_corrupt = _run(["--state-dir", str(state_dir), "--scheduled"])
    assert r_corrupt.returncode == 0
    assert "corrupt checks-d-state.json" in r_corrupt.stderr
    assert marker.exists()
    marker.unlink()

    # Locked run skips quietly in --scheduled mode.
    lock_path = state_dir / "checks.d.lock"
    with lock_path.open("w+", encoding="utf-8") as lf:
        lock_path.chmod(0o600)
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            r = _run(["--state-dir", str(state_dir), "--scheduled"])
            assert r.returncode == 0, r.stderr
            assert not marker.exists()
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def test_repeated_budget_exhaustion_still_delivers_deferred_alert(tmp_path: Path):
    """P2 regression: a script that exhausts --total-timeout every pass still delivers its alert on the next pass."""
    state_dir, checks_dir = _setup_state(tmp_path)
    hermes_bin, hermes_log = _make_fake_hermes(tmp_path)
    _make_script(checks_dir / "10-hang.sh", "sleep 30", mode=0o700)

    env = {
        "HERMES_BIN": str(hermes_bin),
        "HERMES_PING_TARGET": "telegram:test",
        "FLEET_WATCH_CHECKS_D_FAIL_AFTER": "1",
    }
    # Pass 1: total-timeout 1s exhausted by hanging script -> stays bounded by pass deadline and defers alert.
    t0 = time.monotonic()
    r1 = _run(["--state-dir", str(state_dir), "run", "--timeout", "1", "--total-timeout", "1"], env=env)
    elapsed1 = time.monotonic() - t0
    assert r1.returncode == 1
    assert "10-hang.sh timeout" in r1.stderr
    assert elapsed1 < 2.0, f"1s total-timeout pass overran teardown bound ({elapsed1:.2f}s)"

    # Pass 2: even though 10-hang.sh times out again, deferred alert is flushed at pass start within budget.
    r2 = _run(["--state-dir", str(state_dir), "run", "--timeout", "1", "--total-timeout", "2"], env=env)
    assert r2.returncode == 1
    assert hermes_log.exists(), "expected deferred alert ping to be delivered across passes"
    pings = hermes_log.read_text(encoding="utf-8").splitlines()
    assert len(pings) == 1
    assert "checks.d: 10-hang.sh failed 1x (timeout)" in pings[0]
