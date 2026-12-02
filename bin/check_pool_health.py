#!/usr/bin/env python3
"""Pool health: alert when a ClinePass or OpenCode account stops working.

A fleet-watch checks.d drop-in (djbclark, 2026-12-01: "alert me if any of the clinepass or opencode
accounts stops working; I think I need to / will need to update debit cards on some of them"; widened the
same day to every provider aiuse reports, since any of them can be a lapsed card). No model, stdlib only,
~1 s (aiuse serves a cache).

WHY IT IS STATEFUL. `aiuse` reports "exhausted" for two very different things: a quota you have spent
and will get back (it carries `available_at`), and an account that has stopped working (it carries no
reset time at all) — the second is what a lapsed card looks like. Alerting on every broken pool would
therefore page forever about the one account that is already known-broken, which is how a check trains
its reader to ignore it. So this script keeps the last-seen verdict per pool and reports a pool **only
when it transitions into a card-shaped failure**, once, then stays quiet until it recovers.

Card-shaped means any of:
  * a pool that is not usable and has NO `available_at` (no reset time: not a spent quota);
  * an unavailable pool whose reason mentions auth/payment/credit/billing;
  * a pool that was seen working last run and is now absent from the report entirely;
  * every account of a watched provider falling broken at once (its whole subscription went).

HOW IT ALERTS. It cannot use fleet-watch's own "failed N times in a row" rule: a degradation is a
*transition*, so the check would fail once and be healthy afterwards, never reaching the default
three-consecutive threshold. So it sends its own `hermes-ping` on a transition and exits 0. The one
thing it does hand to the runner is a persistent inability to read aiuse: that exits 2 every pass and
therefore does alert through the normal path after three passes, which is the right shape for "the tool
we depend on is broken".

Usage:
  check_pool_health.py [--state FILE] [--json] [--reset-state]

Exit codes: 0 healthy, a transition already reported, or nothing watched changed; 2 could not read
aiuse at all.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

# Every provider aiuse reports is watched (widened 2026-12-01 at djbclark's word). Pools whose account
# is not a card at all are still watched — a vanished pool is worth knowing about either way.
IGNORE_PROVIDERS: tuple[str, ...] = ()
AIUSE_TIMEOUT = 45
STATE_DEFAULT = os.path.expanduser("~/.local/state/fleet-watch/pool-health.json")

AUTH_HINTS = ("auth", "unauthor", "forbidden", "payment", "credit", "billing", "card", "subscription",
              "invalid", "revoked", "expired")


def read_aiuse() -> dict:
    """Run aiuse once. Raises RuntimeError with a short reason on any failure."""
    try:
        proc = subprocess.run(
            ["aiuse", "--available", "--json"],
            capture_output=True, text=True, timeout=AIUSE_TIMEOUT, check=False,
        )
    except FileNotFoundError:
        raise RuntimeError("aiuse not on PATH")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"aiuse timed out after {AIUSE_TIMEOUT}s")
    if proc.returncode != 0:
        first = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(f"aiuse exit {proc.returncode}" + (f": {first[0][:120]}" if first else ""))
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise RuntimeError("aiuse output is not JSON")


def pool_key(pool: dict) -> str:
    return f"{pool.get('provider')}/{pool.get('account')}/{pool.get('pool_id')}"


def verdict(pool: dict) -> str:
    """'usable', 'quota' (waiting on a published reset), or 'broken' (card-shaped).

    A pool below its floor but WITH an `available_at` is a waiting state, not a payment
    problem: codex's weekly quota sits at 3% against a 5% floor until 2026-12-06, and calling
    that "broken" sends a human to hunt a card that is fine (Dann 12, 2026-12-02).
    """
    headroom = pool.get("headroom_percent")
    floor = pool.get("floor_percent")
    above_floor = headroom is None or floor is None or headroom > floor
    if pool.get("usable_now", True) and (headroom or 0) > 0 and above_floor:
        return "usable"
    # aiuse 5.9.0 / schema 1.9 publishes the publisher's own recovery class, which is better
    # than anything we can infer: reset = a published reset, top_up = money, operator = a
    # human decision, unknown = the collector could not tell. Prefer it when present.
    recovery = str(pool.get("recovery") or "").lower()
    if recovery == "reset":
        return "quota"
    if recovery in ("top_up", "operator"):
        return "broken"
    if recovery == "unknown":
        return "unknown"
    reason = str(pool.get("reason") or "").lower()
    if any(hint in reason for hint in AUTH_HINTS):
        return "broken"
    if pool.get("available_at"):
        return "quota"
    if not above_floor and pool.get("available_at") is None:
        return "broken"
    return "quota" if pool.get("available_at") else "broken"


def survey(report: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for section in ("available", "unavailable"):
        for pool in report.get(section) or []:
            if not isinstance(pool, dict):
                continue
            out[pool_key(pool)] = {
                "pool_id": pool.get("pool_id"),
                "provider": pool.get("provider"),
                "account": pool.get("account"),
                "usable": verdict(pool),
                "reason": pool.get("reason"),
                "available_at": pool.get("available_at"),
                "recovery": pool.get("recovery"),
                "headroom": pool.get("headroom_percent"),
                "window": pool.get("binding_window"),
            }
    return out


def degradations(current: dict, previous: dict) -> list[tuple[str, str]]:
    """Only transitions and whole-provider losses. 'quota' is never a degradation."""
    found: list[tuple[str, str]] = []
    watched = providers(current)
    for key, now in current.items():
        if now["provider"] not in watched:
            continue
        was = (previous.get(key) or {}).get("usable")
        if now["usable"] == "broken" and was != "broken":
            detail = f"{now['reason'] or 'no reason'}"
            if not now["available_at"]:
                detail += ", no reset time"
            found.append((key, f"stopped working ({detail})"))
    for provider in providers(current):
        now_pools = [v for v in current.values() if v["provider"] == provider]
        was_pools = [v for v in previous.values() if v.get("provider") == provider]
        if was_pools and not now_pools:
            found.append((provider, "vanished from the aiuse report entirely"))
    return found


def providers(current: dict) -> list[str]:
    """Every provider in the report, minus the ignore list, sorted for stable output."""
    return sorted({v["provider"] for v in current.values() if v["provider"]} - set(IGNORE_PROVIDERS))


def summary(current: dict) -> str:
    """One line: overall counts, the lowest usable headroom, then only the pools that are broken."""
    every = [v for v in current.values() if v["provider"] in providers(current)]
    usable = [p for p in every if p["usable"] == "usable"]
    lowest = min((p["headroom"] for p in usable if p["headroom"] is not None), default=None)
    line = f"{len(usable)}/{len(every)} pools usable"
    if lowest is not None:
        line += f" (lowest {lowest:.0f}%)"
    # Name the POOL, not just the account: one account can hold several pools (codex has a
    # weekly quota that resets and an API-credit pool that does not), and calling the account
    # "broken" sent a reader looking for a payment problem that did not exist.
    broken = sorted(
        f"{p['provider']}/{p['account']}:{(p.get('pool_id') or '?').split(':')[-1]}"
        f"({p.get('reason') or 'no reason'}"
        f"{', ' + str(p['recovery']) if p.get('recovery') else ('' if p.get('available_at') else ', no reset')})"
        for p in every if p["usable"] == "broken"
    )
    unknown = sorted(
        f"{p['provider']}/{p['account']}:{(p.get('pool_id') or '?').split(':')[-1]}"
        for p in every if p["usable"] == "unknown"
    )
    waiting = sorted(
        f"{p['provider']}/{p['account']}:{(p.get('pool_id') or '?').split(':')[-1]}"
        f"(resets {str(p.get('available_at'))[:10]})"
        for p in every if p["usable"] == "quota"
    )
    if waiting:
        line += "; waiting on a reset: " + ", ".join(waiting[:4])
    if unknown:
        line += "; cannot judge: " + ", ".join(unknown[:4])
    if broken:
        shown = broken[:6]
        line += "; broken: " + ", ".join(shown)
        if len(broken) > len(shown):
            line += f" (+{len(broken) - len(shown)} more)"
    return line


def summary_by_provider(current: dict) -> str:
    parts = []
    for provider in providers(current):
        pools = [v for v in current.values() if v["provider"] == provider]
        if not pools:
            parts.append(f"{provider}: none reported")
            continue
        usable = [p for p in pools if p["usable"] == "usable"]
        lowest = min((p["headroom"] for p in usable if p["headroom"] is not None), default=None)
        note = f"{provider} {len(usable)}/{len(pools)} usable"
        if lowest is not None:
            note += f" (lowest {lowest:.0f}%)"
        broken = [f"{p['account']}" for p in pools if p["usable"] == "broken"]
        if broken:
            note += f"; broken: {', '.join(broken)}"
        parts.append(note)
    return "; ".join(parts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(add_help=True, description=__doc__.splitlines()[0])
    ap.add_argument("--state", default=STATE_DEFAULT)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--reset-state", action="store_true", help="forget what was seen before")
    args = ap.parse_args(argv)

    previous: dict = {}
    if not args.reset_state:
        try:
            with open(args.state, encoding="utf-8") as fh:
                previous = (json.load(fh) or {}).get("pools") or {}
        except (OSError, ValueError):
            previous = {}

    try:
        report = read_aiuse()
    except RuntimeError as exc:
        print(f"pool-health: cannot read aiuse: {exc}")
        return 2

    current = survey(report)
    baseline = not previous
    found = [] if baseline else degradations(current, previous)
    line = summary(current)

    payload = {
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "aiuse_age_seconds": report.get("age_seconds"),
        "summary": line,
        "degradations": [{"pool": k, "why": w} for k, w in found],
    }
    if baseline:
        payload["baseline"] = True
        already_broken = sorted(
            f"{v['provider']}/{v['account']}" for v in current.values() if v["usable"] == "broken"
        )
        payload["already_broken"] = already_broken
    if args.json:
        print(json.dumps(payload, indent=1))
    else:
        print(f"pool-health: {line}")
        if baseline and payload.get("already_broken"):
            print("pool-health: BASELINE — recording these as already broken, not alerting: "
                  + ", ".join(payload["already_broken"][:8]))
        for key, why in found:
            print(f"pool-health: DEGRADED {key}: {why}")

    # A degradation is a transition, so it is reported exactly once, here: fleet-watch's own
    # "failed N times in a row" rule would never fire for something that fails a single pass.
    # Re-arm by recovering and breaking again, which is the semantics wanted for "has this
    # account stopped working".
    if found:
        line_one = "; ".join(f"{k}: {w}" for k, w in found)[:400]
        try:
            subprocess.run(["hermes-ping", f"pool-health: {line_one}"],
                           capture_output=True, text=True, timeout=30, check=False)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            print("pool-health: cannot reach hermes-ping; degradation printed only", file=sys.stderr)

    try:
        os.makedirs(os.path.dirname(args.state), exist_ok=True)
        tmp = args.state + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"updated_at": payload["checked_at"], "pools": current}, fh, indent=1)
        os.replace(tmp, args.state)
    except OSError as exc:
        print(f"pool-health: cannot write state {args.state}: {exc.strerror}", file=sys.stderr)

    # Exit 0 even after a ping: the alert has been sent, and failing here would also make
    # fleet-watch report "failed Nx" for something already reported. Exit 2 is reserved for a
    # persistent inability to read aiuse, which SHOULD accumulate and alert through the runner.
    return 0


if __name__ == "__main__":
    sys.exit(main())
