"""Interpret the original ERP-Bench rule rows shared by run and product receipts."""

from __future__ import annotations


def rule_projection(reward: dict | None) -> dict | None:
    """Summarize original rule rows without inventing applicability.

    Returns ``None`` when the reward carries no parseable rule rows, so callers
    keep "unknown" instead of treating missing rules as a pass. Skipped (NA)
    rules stay out of the applicable count, and a failed rule is never dropped.
    Declared summary totals are checked against the rows; a contradictory
    receipt becomes an invalid projection rather than a pass.
    """
    rules = reward.get("rules") if isinstance(reward, dict) else None
    if not isinstance(rules, dict) or not isinstance(rules.get("by_dimension"), dict):
        return None
    groups = list(rules["by_dimension"].values())
    if not all(isinstance(group, list) for group in groups):
        return None
    rows = [row for group in groups for row in group]
    if not rows or not all(
        isinstance(row, dict) and row.get("status") in ("PASS", "FAIL", "NA") for row in rows
    ):
        return None
    issue = None
    for row in rows:
        status = row["status"]
        if "applicable" in row and row["applicable"] != (status != "NA"):
            issue = "Rule applicability flags disagree with rule statuses."
            break
        if "passed" in row and (type(row["passed"]) is not bool or row["passed"] != (status == "PASS")):
            issue = "Rule passed flags disagree with rule statuses."
            break
    applicable = [row for row in rows if row.get("applicable", row["status"] != "NA")]
    declared = {
        "total": len(rows),
        "applicable": len(applicable),
        "passed": sum(row["status"] == "PASS" for row in applicable),
        "failed": sum(row["status"] == "FAIL" for row in applicable),
        "not_applicable": sum(row["status"] == "NA" for row in rows),
    }
    for key, expected in declared.items():
        if key not in rules:
            continue
        value = rules[key]
        if type(value) is not int or value != expected:
            issue = "Rule summary disagrees with its rows."
            break
    return {
        "applicable": len(applicable),
        "passed": declared["passed"],
        "failed": declared["failed"] if applicable else None,
        "all_pass": all(row["status"] == "PASS" for row in applicable) if applicable else None,
        "issue": issue,
    }
