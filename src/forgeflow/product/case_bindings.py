"""Pure checks on the handoff, comparison and executor references persisted with a product case."""
from __future__ import annotations

import copy
import re
from typing import Any

from forgeflow.recovery.margin import MARGIN_BASIS

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
HEX32 = re.compile(r"[a-f0-9]{32}")
HEX64 = re.compile(r"[a-f0-9]{64}")
SUMMARY_FIELDS = {"binding_sha256", "generation", "source_case", "source_episode", "source_review_sha256",
                  "request_sha256", "policy_sha256", "task_id", "product_code", "sales_order_ids", "currency"}

REF_KEYS = {"schema_version", "artifact_sha256", "comparison_id", "version", "root_revision", "selected_plan_id"}
REVIEW_PROFILE = "recovery-review-v1"


def review_profile_fields_match(value, fields):
    return isinstance(value, dict) and (set(value) == fields or
        (set(value) == fields | {"review_profile"} and value["review_profile"] == REVIEW_PROFILE))


def valid_handoff_summary(value):
    return (review_profile_fields_match(value, SUMMARY_FIELDS)
        and all(isinstance(value[key], str) and HEX64.fullmatch(value[key]) for key in (
            "binding_sha256", "source_review_sha256", "request_sha256", "policy_sha256"))
        and all(isinstance(value[key], str) and IDENTIFIER.fullmatch(value[key]) for key in (
            "generation", "source_case", "source_episode", "task_id"))
        and isinstance(value["product_code"], str) and 0 < len(value["product_code"]) <= 512
        and isinstance(value["currency"], str) and re.fullmatch(r"[A-Z]{3}", value["currency"])
        and isinstance(value["sales_order_ids"], list) and bool(value["sales_order_ids"])
        and all(type(item) is int and item > 0 for item in value["sales_order_ids"])
        and len(set(value["sales_order_ids"])) == len(value["sales_order_ids"]))


def validate_comparison_reference(case, value):
    if (not isinstance(value, dict) or set(value) != REF_KEYS
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or type(value["version"]) is not int or value["version"] != case.revision["version"]
            or type(value["root_revision"]) is not int or not 0 < value["root_revision"] <= 10000
            or not isinstance(value["artifact_sha256"], str)
            or HEX64.fullmatch(value["artifact_sha256"]) is None
            or not isinstance(value["comparison_id"], str)
            or HEX32.fullmatch(value["comparison_id"]) is None
            or value["selected_plan_id"] is not None and (not isinstance(value["selected_plan_id"], str)
                or HEX64.fullmatch(value["selected_plan_id"]) is None)):
        raise ValueError("invalid_comparison_reference")
    return copy.deepcopy(value)


def local_plan_binding_matches(case: dict[str, Any], plan: dict[str, Any] | None) -> bool:
    if (plan or {}).get("margin_basis") != MARGIN_BASIS:
        return False
    binding = (plan or {}).get("executor_binding")
    if not isinstance(binding, dict) or set(binding) != {"revision", "product"}:
        return False
    context = binding["product"]
    return (
        type(binding["revision"]) is int and 0 < binding["revision"] <= 10000
        and isinstance(context, dict) and set(context) == {
            "schema_version", "run_id", "owner_sha256", "version", "comparison_id", "inputs_sha256"}
        and type(context["schema_version"]) is int and context["schema_version"] == 1
        and context["run_id"] == f"local-{case.get('case_id')}"
        and isinstance(case.get("_owner_sha256"), str)
        and HEX64.fullmatch(case["_owner_sha256"]) is not None
        and context["owner_sha256"] == case["_owner_sha256"]
        and type(context["version"]) is int
        and context["version"] == (case.get("revision") or {}).get("version", 1)
        and isinstance(context["comparison_id"], str)
        and HEX32.fullmatch(context["comparison_id"]) is not None
        and isinstance(context["inputs_sha256"], str)
        and HEX64.fullmatch(context["inputs_sha256"]) is not None
    )
