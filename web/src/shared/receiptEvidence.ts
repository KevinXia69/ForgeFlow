import { recordedApproval } from "./decisionSummary";
import { budgetCheckBasis } from "./caseUi";
import type { CaseFile } from "@workbench/types";

function selectionMatches(caseFile: CaseFile): boolean {
  const id = caseFile.plan?.plan_id;
  return !!id && /^[a-f0-9]{64}$/.test(id)
    && (caseFile.approval?.plan_id === undefined || caseFile.approval.plan_id === id)
    && (caseFile.comparison?.status !== "ready" || caseFile.comparison.selected_plan_id === id);
}

export function consistentVerdict(caseFile: CaseFile): boolean {
  const verifier = caseFile.execution?.verifier;
  const summary = caseFile.result;
  return verifier?.evaluation_valid === true
    && (verifier.status === "passed" && verifier.strict_success === true
      || verifier.status === "failed" && verifier.strict_success === false)
    && !(verifier.strict_success === true && (verifier.original_passed === false
      || (verifier.failed_rule_count ?? 0) > 0 || verifier.checks?.some(check => check.passed === false)))
    && (!summary || (summary.verifier_status === verifier.status && summary.evaluation_valid === true
      && summary.strict_success === verifier.strict_success));
}

/** Record exactly the selected plan's preparation checks, independent of the later ERP outcome. */
export function planChecks(caseFile: CaseFile, unknown: string): string {
  const plan = caseFile.plan;
  if (!selectionMatches(caseFile) || !Array.isArray(plan?.checks) || !plan.checks.length) return unknown;
  return ["margin", "budget", "demand", "on_time", "policy"].map(code => {
    const rows = plan.checks!.filter(check => check?.code === code);
    const check = rows[0];
    const known = rows.length === 1 && ["pass", "warn", "block", "planned"].includes(check.status)
      && (code !== "budget" || budgetCheckBasis(check, plan) === "per_order");
    return code + "=" + (known ? check.status : unknown);
  }).join(", ");
}

export function originalDetails(caseFile: CaseFile, unknown: string): string {
  const verifier = caseFile.execution?.verifier;
  if (!consistentVerdict(caseFile) || !verifier
    || caseFile.result && caseFile.result.verification_source !== "original_verifier") return unknown;
  const { passed_rule_count: passed, applicable_rule_count: total, failed_rule_count: failed, score } = verifier;
  if (typeof passed !== "number" || !Number.isSafeInteger(passed) || passed < 0
    || typeof total !== "number" || !Number.isSafeInteger(total) || total < 1 || passed > total
    || failed !== total - passed || verifier.strict_success === true && passed !== total
    || typeof score !== "number" || !Number.isFinite(score) || score < 0 || score > 100) return unknown;
  return `${passed}/${total} · ${score}/100`;
}

/** An independently scored verifier can fail after successful writes and readback. */
export function executionEvidence(caseFile: CaseFile): "live" | "simulated" | "unverified" {
  const execution = caseFile.execution;
  const verifier = execution?.verifier;
  const result = caseFile.result;
  if (caseFile.approval && !recordedApproval(caseFile)) return "unverified";
  if (caseFile.state !== "succeeded" || !execution
    || !["succeeded", "success", "applied", "ok", "completed"].includes(execution.status)
    || execution.readback?.execution_validated !== true
    || !Array.isArray(execution.writes) || !execution.writes.length || !selectionMatches(caseFile)
    || !consistentVerdict(caseFile) || !verifier
    || result && (result.execution_status !== execution.status || result.readback_status !== "passed")) return "unverified";
  if (verifier.source === "synthetic_executor") {
    return verifier.strict_success && (!result || (result.simulation_passed === true && !result.verified
      && result.verification_source === "synthetic_executor")) ? "simulated" : "unverified";
  }
  if (verifier.evaluation_scope !== "product_original_verifier"
    || result && (result.verification_source !== "original_verifier" || result.verified !== verifier.strict_success
      || result.simulation_passed === true)) return "unverified";
  if (verifier.strict_success === true) return "live";
  const readback = execution.readback;
  return caseFile.approval?.plan_id === caseFile.plan?.plan_id
    && /^[a-f0-9]{64}$/.test(readback.readback_sha256 ?? "")
    && /^[a-f0-9]{64}$/.test(readback.receipt_sha256 ?? "")
    && Array.isArray(readback.records) && readback.records.length > 0
    && typeof readback.verified_steps === "number" && Number.isSafeInteger(readback.verified_steps)
    && readback.verified_steps > 0 ? "live" : "unverified";
}
