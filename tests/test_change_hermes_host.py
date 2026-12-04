"""change-hermes runs locally only on the Hermes host (site_hermes_host), else over ssh."""

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("ruamel.yaml")
P = Path(__file__).resolve().parents[1] / "bin" / "change-hermes"


def load():
    loader = importlib.machinery.SourceFileLoader("change_hermes_host", str(P))
    spec = importlib.util.spec_from_loader("change_hermes_host", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["change_hermes_host"] = mod
    loader.exec_module(mod)
    return mod


def test_host_read_from_inventory(monkeypatch):
    monkeypatch.delenv("HERMES_HOST", raising=False)
    ch = load()
    inv = (P.parents[1] / "inventory" / "group_vars" / "all.yml").read_text()
    want = [
        line.split(":", 1)[1].strip()
        for line in inv.splitlines()
        if line.startswith("site_hermes_host:")
    ]
    assert ch.hermes_host() == want[0].lower()


def test_env_overrides_inventory(monkeypatch):
    ch = load()
    monkeypatch.setenv("HERMES_HOST", "Other")
    assert ch.hermes_host() == "other"


@pytest.mark.parametrize(
    "name,expect",
    [("bigmac", True), ("BigMac.local", True), ("mac", False), ("mac.local", False)],
)
def test_is_hermes_host(monkeypatch, name, expect):
    ch = load()
    monkeypatch.setenv("HERMES_HOST", "bigmac")
    monkeypatch.setattr(ch.socket, "gethostname", lambda: name)
    assert ch.is_hermes_host() is expect


def run_main(ch, monkeypatch, argv, host):
    monkeypatch.setenv("HERMES_HOST", "bigmac")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(ch.socket, "gethostname", lambda: host)
    calls = []
    monkeypatch.setattr(ch, "remote", lambda fwd: calls.append(fwd) or 0)
    monkeypatch.setattr(ch, "check", lambda args: 11)
    monkeypatch.setattr(sys, "argv", ["change-hermes", *argv])
    return ch.main(), calls


def test_other_mac_goes_remote_even_on_darwin(monkeypatch):
    ch = load()
    monkeypatch.setattr(ch.sys, "platform", "darwin")
    rc, calls = run_main(ch, monkeypatch, ["--check"], "mac")
    assert rc == 0 and calls == [["--check"]]


def test_hermes_host_runs_locally(monkeypatch):
    ch = load()
    rc, calls = run_main(ch, monkeypatch, ["--check"], "bigmac")
    assert rc == 11 and calls == []


def test_explicit_config_stays_local_off_host(monkeypatch):
    ch = load()
    rc, calls = run_main(ch, monkeypatch, ["--check", "--config", "/tmp/x.yaml"], "mac")
    assert rc == 11 and calls == []


def test_remote_default_ssh_alias_is_hermes_host(monkeypatch):
    ch = load()
    monkeypatch.setenv("HERMES_HOST", "bigmac")
    monkeypatch.delenv("CHANGE_HERMES_SSH", raising=False)
    seen = []

    class R:
        returncode = 0

    monkeypatch.setattr(ch.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or R())
    assert ch.remote(["--check"]) == 0
    assert seen[0][-3:] == ["bigmac", "--", "--check"]
