"""Unit tests for roles/paseo_desktop D1.9a optional daemon password wiring."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
ROLE_DIR = REPO / "roles" / "paseo_desktop"
VALID_BCRYPT_COST12 = "$2b$12$" + ("a" * 53)
WEAK_BCRYPT_COST10 = "$2b$10$" + ("a" * 53)


def _extract_auth_script() -> str:
    tasks = yaml.safe_load((ROLE_DIR / "tasks" / "main.yml").read_text(encoding="utf-8"))
    for task in tasks:
        if "daemon auth password hash" in str(task.get("name", "")).lower():
            assert task.get("no_log") is True, "auth task must set no_log: true"
            argv = task["ansible.builtin.command"]["argv"]
            assert argv[:3] == ["python3", "-I", "-c"]
            return argv[3]
    raise AssertionError("missing D1.9a daemon auth password hash task in roles/paseo_desktop/tasks/main.yml")


def test_paseo_desktop_defaults_opt_in_and_no_secrets():
    defaults = yaml.safe_load((ROLE_DIR / "defaults" / "main.yml").read_text(encoding="utf-8"))
    assert defaults["paseo_desktop_auth_enabled"] is False
    assert defaults["paseo_desktop_password_hash_env"] == "PASEO_BIGMAC_DAEMON_PASSWORD_HASH"
    assert "password" not in json.dumps(defaults["paseo_desktop_config"]).lower()


def test_paseo_desktop_auth_script_writes_0600_idempotently_and_rejects_bad_hashes(tmp_path: Path):
    script = _extract_auth_script()
    cfg = tmp_path / ".paseo" / "config.json"
    cfg.parent.mkdir(mode=0o700)
    cfg.write_text(json.dumps({"daemon": {"listen": "127.0.0.1:7263"}}) + "\n", encoding="utf-8")

    # Reject missing, plaintext, or weak-cost (<12) hashes without modifying config.json.
    for bad_val in ("", "plaintext-secret", WEAK_BCRYPT_COST10):
        env = dict(os.environ, PASEO_BIGMAC_DAEMON_PASSWORD_HASH=bad_val)
        r = subprocess.run([sys.executable, "-I", "-c", script, str(cfg), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH"], capture_output=True, text=True, env=env)
        assert r.returncode == 2
        assert "auth" not in json.loads(cfg.read_text(encoding="utf-8"))["daemon"]

    # Valid cost-12 bcrypt writes atomically with 0600, preserves existing keys, and is idempotent.
    env_ok = dict(os.environ, PASEO_BIGMAC_DAEMON_PASSWORD_HASH=VALID_BCRYPT_COST12)
    r1 = subprocess.run([sys.executable, "-I", "-c", script, str(cfg), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH"], capture_output=True, text=True, env=env_ok)
    assert r1.returncode == 0, r1.stderr
    assert "changed" in r1.stdout
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    doc = json.loads(cfg.read_text(encoding="utf-8"))
    assert doc["daemon"]["listen"] == "127.0.0.1:7263"
    assert doc["daemon"]["auth"]["password"] == VALID_BCRYPT_COST12

    r2 = subprocess.run([sys.executable, "-I", "-c", script, str(cfg), "PASEO_BIGMAC_DAEMON_PASSWORD_HASH"], capture_output=True, text=True, env=env_ok)
    assert r2.returncode == 0, r2.stderr
    assert "changed" not in r2.stdout
