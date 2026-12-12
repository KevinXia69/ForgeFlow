import { Modal } from "@forgeflow/dsh-primitives";
import { DecisionFacts } from "./DecisionFacts";
import { OrderReadiness } from "./OrderReadiness";
import { candidateName } from "./CandidateComparison";
import { revisionFloor, suggestedRevisionMargin } from "@workbench/casePreparation";
import {
  actionCountsLabel,
  effectiveChecks,
  formatCurrency,
  planNewSpend,
  shortId,
  uniqueActionDocuments,
} from "./caseUi";
import { useI18n } from "@workbench/i18n";
import type { CaseFile } from "@workbench/types";
import type { CaseOperations } from "./useCaseOperations";
import { PolicyChecks } from "./CasePolicyChecks";

export function ApprovalDialog({ caseFile, approval }: {
  caseFile: CaseFile;
  approval: CaseOperations["approval"];
}) {
  const { t } = useI18n();
  const plan = caseFile.plan;
  const { checks, derived } = effectiveChecks(caseFile, t);
  return (
    <Modal className="decision-confirm" open={approval.open} onClose={approval.close} closeLabel={t("v9.cancel")}
      title={t(caseFile.decision?.authorization_pending ? "v10.continueApproval" : "decision.approve")}
      description={caseFile.decision?.authorization_pending ? t("v10.authorizationPending") : (plan?.objective ? t("candidate.confirmScope", { name: candidateName(plan, t) }) + " " : "") + t("v9.confirmBody", { actions: actionCountsLabel(plan?.actions ?? [], t), plan: shortId(plan?.plan_id, 12), count: uniqueActionDocuments(caseFile), spend: formatCurrency(planNewSpend(plan)) }) + (plan?.costs ? ` ${t("cost.confirmNote")}` : "")}
      contentClassName="decision-confirm-content"
      footer={<><button type="button" data-modal-autofocus className="secondary" onClick={approval.close}>{t("v9.cancel")}</button>
        <button type="button" className="primary" data-confirm-approval="true"
          disabled={!approval.canConfirm}
          onClick={approval.confirm}>{t(caseFile.decision?.authorization_pending ? "v10.continueApproval" : "decision.approve")}</button></>}>
      {plan && <><DecisionFacts plan={plan} /><OrderReadiness plan={plan} />
        <PolicyChecks checks={checks} derived={derived} unknownChecks={caseFile.decision?.unknown_checks} /></>}
      <h3>{t(caseFile.decision?.authorization_pending ? "decisionFacts.choice" : "decisionFacts.choiceDraft")}</h3>
      <p data-approval-reason="true">{(caseFile.decision?.authorization_pending ? caseFile.approval?.comment : approval.comment)?.trim() || t("decisionFacts.choiceEmpty")}</p>
      <label className="approval-acknowledgement"><input type="checkbox"
        checked={approval.acknowledged} onChange={event => approval.setAcknowledged(event.target.checked)} />{t("v9.acknowledge")}</label>
    </Modal>
  );
}

export function DecisionDialog({ caseFile, decision, pending, error }: {
  caseFile: CaseFile;
  decision: CaseOperations["decision"];
  pending: boolean;
  error: string | null;
}) {
  const { t } = useI18n();
  const { dialog, revisionMargin } = decision;
  if (!dialog) return null;
  return (
    <Modal open closeLabel={t("v9.cancel")} title={t(dialog === "reject" ? "v9.rejectTitle" : dialog === "reprepare" ? "v10.reprepare" : "v9.reviseTitle")} onClose={decision.close}>
      {dialog === "revision" && <div className="field">
        {caseFile.revision_limits && <p data-original-margin="true">{t("v10.originalMargin", { floor: caseFile.revision_limits.original_margin_pct })}</p>}
        <p data-effective-margin="true">{revisionFloor(caseFile) === null ? t("v10.marginUnknown") : t("v10.effectiveMargin", { floor: revisionFloor(caseFile)! })}</p>
        <label htmlFor="revision-margin">{t("v9.revisionMargin")}</label>
        <input id="revision-margin" type="number" min={suggestedRevisionMargin(caseFile)} max={99.99} step="0.01" value={revisionMargin} disabled={pending} onChange={event => decision.setRevisionMargin(Number(event.target.value))} />
        <p>{t("v10.marginEffect")}</p><p>{t("v10.invalidMargin")}</p>
      </div>}
      {dialog === "reprepare" && <div data-reprepare-summary="true"><p>{t("v10.reprepareBody")}</p>
        <p>{t("v10.reprepareConstraints", { version: (caseFile.revision?.version ?? 1) + 1 })}</p>
        {caseFile.revision_limits && <><p>{t("v10.originalMargin", { floor: caseFile.revision_limits.original_margin_pct })}</p><p>{t("v10.effectiveMargin", { floor: caseFile.revision_limits.effective_margin_pct })}</p></>}
      </div>}
      <label htmlFor="decision-reason">{t("v9.reason")}</label>
      <textarea id="decision-reason" rows={4} maxLength={2000} value={decision.reason} onChange={event => decision.setReason(event.target.value)} disabled={pending} />
      {error && <p role="alert" className="error">{error}</p>}
      <button type="button" className="primary" disabled={!decision.canSubmit} onClick={decision.submit}>{t(pending ? "v10.busyPreparing" : dialog === "reprepare" ? "v10.reprepareSubmit" : "v9.submit")}</button>
    </Modal>
  );
}
