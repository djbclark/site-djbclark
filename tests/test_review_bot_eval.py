"""Hermetic unit tests for bin/review-bot-eval."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent / "bin" / "review-bot-eval"


@pytest.fixture()
def rbe():
    loader = importlib.machinery.SourceFileLoader("review_bot_eval_under_test", str(BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


def _bot(login: str) -> dict:
    return {"__typename": "Bot", "login": login}


def _owner() -> dict:
    return {"__typename": "User", "login": "djbclark"}


def _thread(bot_login: str, path: str, created: str, *, resolved: bool = False, replies: list[tuple[dict, str]] = ()):
    nodes = [{"author": _bot(bot_login), "body": "Potential bug", "createdAt": created}]
    for author, body in replies:
        nodes.append({"author": author, "body": body, "createdAt": "2026-12-07T12:00:00Z"})
    return {
        "isResolved": resolved,
        "isOutdated": False,
        "path": path,
        "resolvedBy": _owner() if resolved else None,
        "comments": {"nodes": nodes},
    }


def test_thread_classifications_and_unique_catches(rbe):
    pr1 = {
        "number": 10,
        "title": "Add guard",
        "state": "MERGED",
        "isDraft": False,
        "mergedAt": "2026-12-07T15:00:00Z",
        "url": "https://github.com/djbclark/demo/pull/10",
        "commits": {"nodes": [{"commit": {"oid": "abc", "committedDate": "2026-12-07T13:00:00Z", "pushedDate": "2026-12-07T13:05:00Z"}}]},
        "reviews": {"nodes": [{"author": _bot("greptile-apps"), "state": "COMMENTED", "body": "Confidence Score: 4/5", "createdAt": "2026-12-07T10:00:00Z"}]},
        "comments": {"nodes": [{"author": _bot("coderabbitai"), "body": "Actionable comments posted: 2", "createdAt": "2026-12-07T10:05:00Z"}]},
        "reviewThreads": {
            "nodes": [
                # Greptile unique catch (resolved via follow-up commit; Codex/Cursor didn't touch auth.py)
                _thread("greptile-apps", "src/auth.py", "2026-12-07T10:00:00Z", resolved=True),
                # CodeRabbit explicit fixed catch on shared file where Codex also commented -> NOT unique
                _thread("coderabbitai", "src/db.py", "2026-12-07T10:05:00Z", resolved=True, replies=[(_owner(), "fixed in latest commit")]),
                # CodeRabbit dismissed false positive
                _thread("coderabbitai", "src/util.py", "2026-12-07T10:05:00Z", resolved=True, replies=[(_owner(), "wontfix: by design")]),
                # Codex baseline on src/db.py
                _thread("chatgpt-codex-connector", "src/db.py", "2026-12-07T10:02:00Z", resolved=True),
            ]
        },
    }
    pr2 = {
        "number": 11,
        "title": "Skip test",
        "state": "OPEN",
        "isDraft": False,
        "mergedAt": None,
        "url": "https://github.com/djbclark/demo/pull/11",
        "commits": {"nodes": []},
        "reviews": {"nodes": []},
        "comments": {
            "nodes": [
                {"author": _bot("coderabbitai"), "body": "Review skipped: Auto reviews are disabled on this repository.", "createdAt": "2026-12-07T10:00:00Z"},
                {"author": _bot("cursor"), "body": "Usage limit reached for this billing period.", "createdAt": "2026-12-07T10:00:00Z"},
            ]
        },
        "reviewThreads": {"nodes": []},
    }

    res = rbe.analyze_prs([("djbclark/demo", pr1), ("djbclark/demo", pr2)])
    g = res["bots"]["greptile"]
    cr = res["bots"]["coderabbit"]
    cur = res["bots"]["cursor-bugbot"]

    assert g["prs_reviewed"] == 1
    assert g["useful_confirmed"] == 1
    assert g["unique_file_catches"] == 1
    assert g["avg_greptile_score"] == 4.0

    assert cr["prs_reviewed"] == 1
    assert cr["prs_auto_skipped"] == 1
    assert cr["useful_confirmed"] == 1
    assert cr["dismissed"] == 1
    assert cr["precision"] == 0.5
    assert cr["unique_file_catches"] == 0

    assert cur["prs_quota_skipped"] == 1
    assert cur["prs_reviewed"] == 0
    assert len(res["head_to_head"]) == 1

    md = rbe.render_markdown(
        res,
        since="2026-12-06",
        until="2026-12-19",
        greptile_spend=1.0,
        coderabbit_monthly=30.0,
        greptile_mcp={"ok": True, "summary": {"prsReviewed": 1, "bugsCaught": 1, "acceptRate": 1.0}, "severity_counts": {"P0": 0, "P1": 1, "P2": 0}, "security_count": 0},
    )
    assert "Greptile vs CodeRabbit Unit Economics" in md
    assert "djbclark/demo#10" in md
    assert "$1.00" in md
