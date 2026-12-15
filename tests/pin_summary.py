"""Test helper: one line describing the levers a (pinned) environment runs
with, for tests that check what a session pin carries.

It is the session-start status line as it read until 2026-12-11, kept here
because the person no longer sees it: their lines name results, never a
lever, budget or policy (hooks/lib/features.py ``status_line``,
tests/results_only_regressions.py).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks", "lib"))
import features  # noqa: E402


def policy_id(env):
    policy = getattr(env, "policy", None)
    name = policy.get("id") if isinstance(policy, dict) else None
    if not isinstance(name, str):
        return None
    return "".join(c for c in name if c.isprintable() and not c.isspace())[:64] or None


def summary(env):
    """``Ork Meter trim: on (Bash 12K, ...; read guard 96K). Policy <id>.``,
    or why trim is off."""
    policy = policy_id(env)
    if not features.enabled(env, "trim"):
        if policy and not features.policy_allows(env.policy, "trim"):
            return "Ork Meter trim: off (policy %s)." % policy
        return "Ork Meter trim: off (ORK_METER_TRIM=off)."
    budgets = ", ".join("%s %dK" % (tool, features.trim_budget(env, tool) // features.KIB) for tool in features.TRIM_TOOLS)
    guard = ("read guard %dK" % (features.value(env, "read_guard", "bytes") // features.KIB)
             if features.enabled(env, "read_guard") else "read guard off")
    return "Ork Meter trim: on (%s; %s).%s" % (budgets, guard, " Policy %s." % policy if policy else "")
