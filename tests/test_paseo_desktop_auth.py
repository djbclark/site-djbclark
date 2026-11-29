"""Unit tests for roles/paseo_desktop D1.9a optional daemon password wiring."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import bcrypt
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE_DIR = REPO / "roles" / "paseo_desktop"
SYNTHETIC_PASSWORD = b"synthetic-paseo-test-password"
VALID_BCRYPT_COST12 = "$2b$12$7jLgI/9.9IG/T/K3iB721uxtw3NvfvomRIEo7vkmc4UWsvsD6gGWK"
WEAK_BCRYPT_COST10 = "$2b$10$7jLgI/9.9IG/T/K3iB721uxtw3NvfvomRIEo7vkmc4UWsvsD6gGWK"
EXCESSIVE_BCRYPT_COST16 = "$2b$16$7jLgI/9.9IG/T/K3iB721uxtw3NvfvomRIEo7vkmc4UWsvsD6gGWK"
INVALID_BCRYPT_COST39 = "$2b$39$7jLgI/9.9IG/T/K3iB721uxtw3NvfvomRIEo7vkmc4UWsvsD6gGWK"
NONCANONICAL_SALT_BCRYPT = "$2b$12$" + ("a" * 22) + ("a" * 30) + "."
NONCANONICAL_HASH_BCRYPT = "$2b$12$7jLgI/9.9IG/T/K3iB721uxtw3NvfvomRIEo7vkmc4UWsvsD6gGWb"


def _extract_auth_task() -> tuple[dict, str]:
    tasks = yaml.safe_load((ROLE_DIR / "tasks" / "main.yml").read_text(encoding="utf-8"))
    for task in tasks:
        if "daemon auth password hash" in str(task.get("name", "")).lower():
            assert task.get("no_log") is True, "auth task must set no_log: true"
            argv = task["ansible.builtin.command"]["argv"]
            assert argv[:3] == ["python3", "-I", "-c"]
            return task, argv[3]
    raise AssertionError("missing D1.9a daemon auth password hash task in roles/paseo_desktop/tasks/main.yml")


def _make_fake_secretspec(tmp_path: Path, *, stdout_val: str, exit_code: int = 0) -> tuple[Path, Path]:
    """Create a synthetic executable broker stand-in that logs argv and emits a fixed stdout."""
    argv_log = tmp_path / "broker-argv.json"
    val_file = tmp_path / "broker-value.txt"
    val_file.write_text(stdout_val, encoding="utf-8")
    broker = tmp_path / "fake-sudo-secretspec"
    broker.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        f"sys.stdout.write(Path({str(val_file)!r}).read_text(encoding='utf-8'))\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    broker.chmod(0o700)
    return broker, argv_log


def test_paseo_desktop_defaults_opt_in_and_no_secrets():
    defaults = yaml.safe_load((ROLE_DIR / "defaults" / "main.yml").read_text(encoding="utf-8"))
    assert defaults["paseo_desktop_auth_enabled"] is False
    assert defaults["paseo_desktop_secretspec_bin"] == "/usr/local/bin/sudo-secretspec"
    assert defaults["paseo_desktop_password_hash_secret"] == "PASEO_BIGMAC_DAEMON_PASSWORD_HASH"
    assert "password" not in json.dumps(defaults["paseo_desktop_config"]).lower()


def test_paseo_desktop_docs_do_not_wrap_playbook_in_secretspec_run():
    docs = (REPO / "docs" / "paseo.md").read_text(encoding="utf-8")
    assert "sudo-secretspec run" not in docs.split("## D1.9a Amendment", 1)[1].split("ansible-playbook", 1)[0]
    assert "ansible-playbook playbooks/paseo_desktop.yml -e paseo_desktop_auth_enabled=true" in docs


def test_paseo_desktop_auth_script_fetches_single_secret_validates_canonical_bcrypt_and_repairs_mode(
    tmp_path: Path,
):
    _, script = _extract_auth_task()
    cfg = tmp_path / ".paseo" / "config.json"
    cfg.parent.mkdir(mode=0o700)
    cfg.write_text(json.dumps({"daemon": {"listen": "127.0.0.1:7263"}}) + "\n", encoding="utf-8")

    # Minimal caller env with NO secret env vars — proves auth task fetches only via broker `get`.
    clean_env = {"PATH": os.environ.get("PATH", "")}

    # Reject broker failure, missing, plaintext, out-of-policy cost, and non-canonical bcrypt encodings.
    bad_cases = [
        ("", 1),
        ("", 0),
        ("plaintext-secret\n", 0),
        (WEAK_BCRYPT_COST10 + "\n", 0),
        (EXCESSIVE_BCRYPT_COST16 + "\n", 0),
        (INVALID_BCRYPT_COST39 + "\n", 0),
        (NONCANONICAL_SALT_BCRYPT + "\n", 0),
        (NONCANONICAL_HASH_BCRYPT + "\n", 0),
    ]
    for idx, (val, rc) in enumerate(bad_cases):
        case_dir = tmp_path / f"bad-{idx}"
        case_dir.mkdir()
        broker, _ = _make_fake_secretspec(case_dir, stdout_val=val, exit_code=rc)
        r = subprocess.run(
            [
                sys.executable, "-I", "-c", script,
                str(cfg), str(broker), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH", "test reason",
            ],
            capture_output=True, text=True, env=clean_env,
        )
        assert r.returncode == 2, f"case {idx} ({val!r}, rc={rc}) unexpectedly succeeded"
        assert "auth" not in json.loads(cfg.read_text(encoding="utf-8"))["daemon"]

    # Valid real cost-12 bcrypt writes atomically with 0600, verifies with real bcrypt, preserves keys.
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    broker, argv_log = _make_fake_secretspec(ok_dir, stdout_val=VALID_BCRYPT_COST12 + "\n", exit_code=0)
    r1 = subprocess.run(
        [
            sys.executable, "-I", "-c", script,
            str(cfg), str(broker), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH", "configure bigmac Paseo daemon password",
        ],
        capture_output=True, text=True, env=clean_env,
    )
    assert r1.returncode == 0, r1.stderr
    assert r1.stdout.strip() == "changed"
    assert json.loads(argv_log.read_text(encoding="utf-8")) == [
        "get", "PASEO_BIGMAC_DAEMON_PASSWORD_HASH", "--reason", "configure bigmac Paseo daemon password",
    ]
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    assert doc["daemon"]["listen"] == "127.0.0.1:7263"
    written_hash = doc["daemon"]["auth"]["password"]
    assert written_hash == VALID_BCRYPT_COST12
    assert bcrypt.checkpw(SYNTHETIC_PASSWORD, written_hash.encode("utf-8"))
    assert not bcrypt.checkpw(b"wrong-password", written_hash.encode("utf-8"))

    # Repeat run with matching verifier and 0600 mode is a no-op (no changed output).
    r2 = subprocess.run(
        [
            sys.executable, "-I", "-c", script,
            str(cfg), str(broker), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH", "configure bigmac Paseo daemon password",
        ],
        capture_output=True, text=True, env=clean_env,
    )
    assert r2.returncode == 0, r2.stderr
    assert "changed" not in r2.stdout

    # Mode drift with matching verifier repairs mode back to 0600 without rewriting content.
    cfg.chmod(0o644)
    before_bytes = cfg.read_bytes()
    r3 = subprocess.run(
        [
            sys.executable, "-I", "-c", script,
            str(cfg), str(broker), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH", "configure bigmac Paseo daemon password",
        ],
        capture_output=True, text=True, env=clean_env,
    )
    assert r3.returncode == 0, r3.stderr
    assert r3.stdout.strip() == "changed_mode"
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    assert cfg.read_bytes() == before_bytes
