import { useEffect, useState } from "react";
import {
  approveProductCase,
  getProductCase,
  prepareProductCase,
  reprepareProductCase,
  rejectProductCase,
  reviseProductCase,
  reconcileProductCase,
  cancelUnstartedProductCase,
  selectProductCandidate,
} from "./api";
import { environmentAccessNotice } from "@workbench/environmentAccess";
import {
  canContinuePreparation,
  preparationFailure,
  preparationMessage,
  revisionFloor,
  suggestedRevisionMargin,
  validRevisionMargin,
} from "@workbench/casePreparation";
import { errorDetail, type CaseMode } from "./caseUi";
import { useI18n } from "@workbench/i18n";
import type { CaseFile, Capabilities } from "@workbench/types";
import { useWorkspace } from "@workbench/workspace";
import { useApprovalActivity } from "./useApprovalActivity";

type OperationInputs = {
  caseFile: CaseFile;
  mode: CaseMode;
  capabilities: Capabilities | null;
  caseReadBlocked: boolean;
  onUpdated: (next: CaseFile) => void;
  onOperationPendingChange?: (pending: boolean) => void;
};

export function useCaseOperations({
  caseFile, mode, capabilities, caseReadBlocked, onUpdated, onOperationPendingChange,
}: OperationInputs) {
  const { t } = useI18n();
  const { scope_id } = useWorkspace();
  const [busy, setBusy] = useState<"approving" | "preparing" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [decisionDialog, setDecisionDialog] = useState<"reject" | "revision" | "reprepare" | null>(null);
  const [decisionTarget, setDecisionTarget] = useState<{ version: number; planId: string | null } | null>(null);
  const [decisionReason, setDecisionReason] = useState("");
  const [revisionMargin, setRevisionMargin] = useState(0);
  const [decisionBusy, setDecisionBusy] = useState(false);
  useEffect(() => {
    onOperationPendingChange?.(busy !== null || decisionBusy);
    return () => onOperationPendingChange?.(false);
  }, [busy, decisionBusy, onOperationPendingChange]);
  const [riskOpen, setRiskOpen] = useState(false);
  const [cancelUnstartedOpen, setCancelUnstartedOpen] = useState(false);
  const [riskAcknowledged, setRiskAcknowledged] = useState(false);
  const [confirmedPlan, setConfirmedPlan] = useState<string | null>(null);
  const [caseReadRequired, setCaseReadRequired] = useState(false);
  const writesBlocked = caseReadRequired || caseReadBlocked
    || (mode === "live" && environmentAccessNotice(t, capabilities, caseFile) !== null);
  useEffect(() => { setCaseReadRequired(false); }, [caseFile]);
  const [comment, setComment] = useState("");
  useEffect(() => {
    setRiskOpen(false); setRiskAcknowledged(false); setConfirmedPlan(null);
    setCancelUnstartedOpen(false);
  }, [caseFile.plan?.plan_id, caseFile.state, caseFile.decision?.selection_pending]);
  useEffect(() => { setComment(caseFile.approval?.comment ?? ""); }, [caseFile.plan?.plan_id]);

  useEffect(() => {
    if (writesBlocked) {
      setRiskOpen(false); setRiskAcknowledged(false); setConfirmedPlan(null);
      setDecisionDialog(null);
      setCancelUnstartedOpen(false);
    }
  }, [writesBlocked]);

  const plan = caseFile.plan;
  const comparison = caseFile.comparison;
  const decisionPlanId = plan?.plan_id ?? (comparison?.status === "ready" ? comparison.plans[0]?.plan_id ?? null : null);
  const dialogTargetMatches = decisionTarget?.version === (caseFile.revision?.version ?? 1)
    && decisionTarget?.planId === decisionPlanId;
  const dialogPermitted = mode === "live" && (decisionDialog === "reject"
    ? capabilities?.case_approve === true && caseFile.decision?.can_reject === true
    : capabilities?.case_prepare === true && (decisionDialog === "reprepare"
      ? caseFile.decision?.can_reprepare === true
      : caseFile.decision?.can_request_changes === true && validRevisionMargin(revisionMargin, revisionFloor(caseFile))));

  const pending = busy !== null || decisionBusy;
  const canWrite = !writesBlocked && mode === "live" && !pending;
  const canConfirmApproval = riskAcknowledged && !writesBlocked && busy === null
    && capabilities?.case_approve === true && caseFile.state === "awaiting_approval"
    && caseFile.decision?.can_approve === true && confirmedPlan === plan?.plan_id;
  const canSubmitDecision = !writesBlocked && !pending && dialogTargetMatches && dialogPermitted;
  const approvalActivity = useApprovalActivity(caseFile, busy === "approving", scope_id, t);

  // A failed write may already have reached the server. Only a fresh case can
  // confirm the outcome; if the read fails all further writes wait for a refresh.
  async function readAfterFailedWrite(onRead: (refreshed: CaseFile) => void) {
    try {
      const refreshed = await getProductCase(caseFile.case_id);
      onUpdated(refreshed);
      onRead(refreshed);
    } catch {
      setCaseReadRequired(true);
      setError(t("v9.refreshBeforeDecision"));
    }
  }

  const runApprove = async () => {
    if (!plan || !canConfirmApproval || !canWrite) return;
    setBusy("approving");
    setError(null);
    const stopProgress = approvalActivity.start();
    try {
      const updated = await approveProductCase(caseFile.case_id, plan.plan_id, comment);
      onUpdated(updated);
      approvalActivity.complete(updated);
    } catch (failure) {
      setError(t("decision.approveFailed", { detail: errorDetail(failure) }));
      approvalActivity.markFailed();
      await readAfterFailedWrite(refreshed => {
        approvalActivity.discard();
        if (refreshed.execution) setError(t("v9.approvalReceiptReloaded"));
      });
    } finally {
      stopProgress();
      setBusy(null);
    }
  };

  const runPrepare = async () => {
    if (!canWrite || capabilities?.case_prepare !== true || !canContinuePreparation(caseFile)) return;
    setBusy("preparing");
    setError(null);
    try {
      onUpdated(await prepareProductCase(caseFile.case_id));
    } catch (failure) {
      await readAfterFailedWrite(refreshed => {
        setError(refreshed.decision?.revision_pending || refreshed.decision?.repreparation_pending || refreshed.decision?.preparation_pending
          ? preparationMessage(refreshed, t) : refreshed.plan || refreshed.comparison?.status === "ready" ? null : preparationFailure(refreshed.reason ?? errorDetail(failure), t));
      });
    } finally {
      setBusy(null);
    }
  };

  const runSelect = async (planId?: string) => {
    if (!canWrite || capabilities?.case_approve !== true || comparison?.status !== "ready") return;
    const pending = caseFile.decision?.selection_pending === true;
    const saved = caseFile.selection_request;
    if (pending ? !caseFile.decision?.can_resume_selection || !saved
      : !caseFile.decision?.can_select_candidate || !comparison.plans.some(candidate => candidate.plan_id === planId)) return;
    const request = pending && saved
      ? { plan_id: saved.plan_id, comparison_id: saved.comparison_id, selection_revision: saved.selection_revision }
      : { plan_id: planId!, comparison_id: comparison.comparison_id, selection_revision: comparison.selection_revision };
    setDecisionBusy(true); setError(null); setRiskOpen(false); setRiskAcknowledged(false); setConfirmedPlan(null);
    try {
      onUpdated(await selectProductCandidate(caseFile.case_id, request));
    } catch {
      await readAfterFailedWrite(refreshed => {
        const confirmed = refreshed.comparison?.status === "ready"
          && refreshed.comparison.comparison_id === request.comparison_id
          && refreshed.comparison.selected_plan_id === request.plan_id
          && refreshed.comparison.selection_revision > request.selection_revision;
        setError(confirmed || refreshed.decision?.selection_pending
          ? null : t("candidate.unconfirmed"));
      });
    } finally { setDecisionBusy(false); }
  };

  const submitDecision = async () => {
    const reprepare = decisionDialog === "reprepare";
    if (!decisionDialog || !decisionTarget || !canSubmitDecision || (!reprepare && !decisionPlanId)) return;
    if (!decisionReason.trim()) { setError(t("v9.reasonRequired")); return; }
    setDecisionBusy(true); setError(null);
    try {
      const next = reprepare ? await reprepareProductCase(caseFile.case_id, decisionTarget.version, decisionReason.trim())
        : decisionDialog === "reject"
        ? await rejectProductCase(caseFile.case_id, decisionPlanId!, decisionReason.trim())
        : await reviseProductCase(caseFile.case_id, plan!.plan_id, decisionReason.trim(), { minimum_margin_pct: revisionMargin });
      onUpdated(next); setDecisionDialog(null); setDecisionReason("");
    } catch (failure) {
      await readAfterFailedWrite(refreshed => {
        setDecisionDialog(null);
        const confirmed = decisionDialog === "reject" ? refreshed.state === "rejected"
          : (refreshed.plan !== null || refreshed.comparison?.status === "ready") && (refreshed.revision?.version ?? 1) > decisionTarget.version;
        setError(confirmed ? null : refreshed.decision?.revision_pending || refreshed.decision?.repreparation_pending
          ? preparationMessage(refreshed, t) : decisionDialog === "reject" ? t("v10.decisionUnconfirmed")
          : preparationFailure(refreshed.reason ?? errorDetail(failure), t));
      });
    }
    finally { setDecisionBusy(false); }
  };
  const openDecision = (kind: "reject" | "revision" | "reprepare") => {
    setError(null); setDecisionReason("");
    setDecisionTarget({ version: caseFile.revision?.version ?? 1, planId: decisionPlanId });
    setRevisionMargin(suggestedRevisionMargin(caseFile)); setDecisionDialog(kind);
  };
  const reconcile = async () => {
    if (writesBlocked || decisionBusy || mode === "fixture" || !caseFile.decision?.can_reconcile) return;
    setDecisionBusy(true); setError(null);
    try { onUpdated(await reconcileProductCase(caseFile.case_id)); }
    catch (failure) { setError(errorDetail(failure)); }
    finally { setDecisionBusy(false); }
  };
  const cancelUnstarted = async () => {
    if (writesBlocked || decisionBusy || busy || mode !== "live" || !plan || capabilities?.case_approve !== true || !caseFile.decision?.can_cancel_unstarted) return;
    setDecisionBusy(true); setError(null);
    try {
      onUpdated(await cancelUnstartedProductCase(caseFile.case_id, plan.plan_id));
      setCancelUnstartedOpen(false);
    } catch (failure) {
      setError(t(errorDetail(failure).includes("product_dispatch_present") ? "v10.dispatchPresent" : "v10.cancellationUnknown"));
    } finally { setDecisionBusy(false); }
  };

  return {
    busy, decisionBusy, pending, writesBlocked, error,
    activity: approvalActivity.shownActivity,
    runPrepare, runSelect, reconcile,
    approval: {
      open: riskOpen, acknowledged: riskAcknowledged, canConfirm: canConfirmApproval,
      comment, setComment, setAcknowledged: setRiskAcknowledged,
      show() {
        setConfirmedPlan(plan?.plan_id ?? null);
        setRiskAcknowledged(false);
        setRiskOpen(true);
      },
      close() { setRiskOpen(false); },
      confirm() { setRiskOpen(false); void runApprove(); },
    },
    decision: {
      dialog: decisionDialog, reason: decisionReason, setReason: setDecisionReason,
      revisionMargin, setRevisionMargin, canSubmit: canSubmitDecision && Boolean(decisionReason.trim()),
      show: openDecision, submit: submitDecision,
      close() { if (!decisionBusy) setDecisionDialog(null); },
    },
    cancellation: {
      open: cancelUnstartedOpen,
      show() { setError(null); setCancelUnstartedOpen(true); },
      close() { if (!decisionBusy) setCancelUnstartedOpen(false); },
      confirm: cancelUnstarted,
    },
  };
}

export type CaseOperations = ReturnType<typeof useCaseOperations>;
