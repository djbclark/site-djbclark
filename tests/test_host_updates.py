"""Tests for host-updates modular .d drop-in runner template (never touches brew/host)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

RUNNER_TMPL = Path(__file__).resolve().parents[1] / "roles/site_agents/templates/host-updates.sh.j2"


def _render_runner(tmp_path: Path, primary: Path, state: Path) -> Path:
    text = RUNNER_TMPL.read_text(encoding="utf-8")
    text = text.replace("{{ site_agents_homebrew_prefix }}", "/opt/homebrew")
    text = text.replace("{{ site_agents_bin_dir }}", str(tmp_path / "bin"))
    text = text.replace("{{ site_agents_host_updates_dir }}", str(primary))
    text = text.replace("{{ site_agents_state_dir }}", str(state))
    text = text.replace("{{ site_agents_home }}", str(tmp_path / "home"))
    text = text.replace("{% raw %}\n", "").replace("{% endraw %}\n", "")
    out = tmp_path / "host-updates"
    out.write_text(text, encoding="utf-8")
    out.chmod(out.stat().st_mode | stat.S_IXUSR)
    return out


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


# The runner is a macOS script: it calls the Homebrew coreutils by their g-prefixed names (gsort,
# greadlink, gstat, gtee, gdate). Without them (a plain Linux box) `--list` prints nothing.
_G_TOOLS = ("gsort", "greadlink", "gstat", "gtee", "gdate")
_MISSING_G_TOOLS = [tool for tool in _G_TOOLS if shutil.which(tool) is None]


@pytest.mark.skipif(bool(_MISSING_G_TOOLS), reason=f"host-updates needs Homebrew coreutils; missing {_MISSING_G_TOOLS}")
def test_host_updates_discovery_ordering_masking_and_isolation(tmp_path: Path) -> None:
    primary = tmp_path / "host-updates.d"
    override = tmp_path / "override.d"
    state = tmp_path / "state"
    primary.mkdir()
    override.mkdir()

    _write_exec(primary / "10-first", "#!/usr/bin/env bash\necho FIRST dry=$HOST_UPDATES_DRY_RUN\n")
    _write_exec(primary / "20-fail", "#!/usr/bin/env bash\necho FAILING\nexit 1\n")
    _write_exec(primary / "30-after", "#!/usr/bin/env bash\necho AFTER\n")
    _write_exec(primary / "40-masked", "#!/usr/bin/env bash\necho SHOULD_NOT_RUN\n")
    _write_exec(primary / "bad.sh", "#!/usr/bin/env bash\necho BAD_EXT\n")
    (override / "40-masked").symlink_to("/dev/null")

    runner = _render_runner(tmp_path, primary, state)
    env = dict(os.environ, HOST_UPDATES_OVERRIDE_DIR=str(override), HOST_UPDATES_LOG_DIR=str(state / "logs"))

    lst = subprocess.run([str(runner), "--list"], env=env, capture_output=True, text=True, check=True)
    lines = [line.split("\t")[:2] for line in lst.stdout.strip().splitlines()]
    assert lines == [
        ["10-first", "repo"],
        ["20-fail", "repo"],
        ["30-after", "repo"],
        ["40-masked", "masked"],
    ]

    res = subprocess.run([str(runner), "--dry-run"], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert "FIRST dry=1" in res.stdout
    assert "AFTER" in res.stdout
    assert "SHOULD_NOT_RUN" not in res.stdout
    assert "BAD_EXT" not in res.stdout

    only = subprocess.run([str(runner), "--dry-run", "--only", "after"], env=env, capture_output=True, text=True, check=True)
    assert "AFTER" in only.stdout
    assert "FIRST" not in only.stdout
