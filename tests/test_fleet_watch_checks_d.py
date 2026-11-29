"""Tests for bin/fleet_watch_checks_d.py (fleet-watch executable checks.d/ drop-in runner)."""
from __future__ import annotations

import fcntl
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "bin" / "fleet_watch_checks_d.py"


def _make_script(path: Path, body: str, mode: int = 0o755) -> Path:
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _make_fake_hermes(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "hermes.log"
    bin_path = tmp_path / "fake-hermes"
    bin_path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json, sys
            from pathlib import Path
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
    # Hidden and suffix files must be silently skipped.
    _make_script(checks_dir / ".hidden.sh", 'exit 99')
    _make_script(checks_dir / "99-disabled.sh.disabled", 'exit 99')
    (checks_dir / "README.md").write_text("notes\n", encoding="utf-8")

    # Dry-run must list plan without executing scripts.
    r_dry = _run(["--state-dir", str(state_dir), "run", "--dry-run"])
    assert r_dry.returncode == 0, r_dry.stderr
    assert "would-run\t10-first.sh" in r_dry.stdout
    assert "would-run\t20-symlink.sh" in r_dry.stdout
    assert not order_log.exists()

    # Actual run executes in sorted order with expected env.
    r_run = _run(["--state-dir", str(state_dir), "--scheduled"])
    assert r_run.returncode == 0, r_run.stderr
    lines = order_log.read_text(encoding="utf-8").splitlines()
    assert lines == [
        f"first|{state_dir}|{checks_dir}|1",
        "second",
    ]


def test_rejects_unsafe_dir_and_unsafe_entries(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    ran_log = tmp_path / "ran.log"

    # Non-executable, group-writable, and writable-target symlink must be skipped while valid script still runs.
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
    assert "skip\t03-bad-anc.sh\twritable ancestor" in r_ls.stdout
    assert "ok\t04-good.sh" in r_ls.stdout

    r_run = _run(["--state-dir", str(state_dir), "run"])
    assert r_run.returncode == 0, r_run.stderr
    assert ran_log.read_text(encoding="utf-8").splitlines() == ["good"]

    # Group-writable checks.d must fail closed for the whole directory.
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


def test_failure_isolation_threshold_ping_and_recovery(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    hermes_bin, hermes_log = _make_fake_hermes(tmp_path)
    flag = tmp_path / "should_pass"
    ran2 = tmp_path / "ran2"

    _make_script(
        checks_dir / "10-flaky.sh",
        f'if [[ -f {str(flag)!r} ]]; then exit 0; fi\necho "secret-output-must-not-ping" >&2\nexit 7',
        mode=0o700,
    )
    _make_script(checks_dir / "20-after.sh", f'echo ok >> {str(ran2)!r}', mode=0o700)

    env = {
        "HERMES_BIN": str(hermes_bin),
        "HERMES_PING_TARGET": "telegram:test",
        "FLEET_WATCH_CHECKS_D_FAIL_AFTER": "2",
    }

    # Failure 1: no ping yet, script 2 still ran.
    r1 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r1.returncode == 1
    assert not hermes_log.exists()
    assert len(ran2.read_text(encoding="utf-8").splitlines()) == 1

    # Failure 2: crosses fail_after=2 -> one sanitized ping (no raw script output!).
    r2 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r2.returncode == 1
    pings = hermes_log.read_text(encoding="utf-8").splitlines()
    assert len(pings) == 1
    assert "checks.d: 10-flaky.sh failed 2x (exit 7)" in pings[0]
    assert "secret-output-must-not-ping" not in pings[0]

    # Failure 3: already alerted -> no duplicate ping.
    r3 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r3.returncode == 1
    assert len(hermes_log.read_text(encoding="utf-8").splitlines()) == 1

    # Recovery -> one recovery ping.
    flag.write_text("ok", encoding="utf-8")
    r4 = _run(["--state-dir", str(state_dir), "--scheduled"], env=env)
    assert r4.returncode == 0, r4.stderr
    pings = hermes_log.read_text(encoding="utf-8").splitlines()
    assert len(pings) == 2
    assert "checks.d: 10-flaky.sh recovered" in pings[1]
    assert stat.S_IMODE((state_dir / "checks-d-state.json").stat().st_mode) == 0o600


def test_timeout_kills_process_group_and_continues(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    after_log = tmp_path / "after.log"
    _make_script(checks_dir / "10-slow.sh", "sleep 30", mode=0o700)
    _make_script(checks_dir / "20-fast.sh", f'echo fast >> {str(after_log)!r}', mode=0o700)

    r = _run(["--state-dir", str(state_dir), "run", "--timeout", "1"])
    assert r.returncode == 1
    assert "10-slow.sh timeout" in r.stderr
    assert after_log.read_text(encoding="utf-8").splitlines() == ["fast"]


def test_scheduled_skips_quietly_when_locked(tmp_path: Path):
    state_dir, checks_dir = _setup_state(tmp_path)
    marker = tmp_path / "ran.marker"
    _make_script(checks_dir / "10-job.sh", f'touch {str(marker)!r}', mode=0o700)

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
