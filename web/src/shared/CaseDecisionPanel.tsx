import { hasNewSpendBasis, marginLabel, marginValue } from "./decisionSummary";
import { candidateName, candidateExplanation } from "./CandidateComparison";
import { preparationMessage, revisionFloor, suggestedRevisionMargin, validRevisionMargin } from "@workbench/casePreparation";
import {
  caseOutcomeLabel,
  approverLabel,
  type ApprovalGate,
  effectiveChecks,
  dueWindow,
  formatCurrency,
  formatDateTime,
  formatQuantity,
  marginFloor,
  orderCount,
  planNewSpend,
  stateTone,
  uniqueActionDocuments,
  type CaseMode,
} from "./caseUi";
import { useI18n } from "@workbench/i18n";
import type { CaseFile, ProductPlan } from "@workbench/types";
import { ExecutionReceipt } from "./CaseExecutionEvidence";
import { PolicyChecks } from "./CasePolicyChecks";

function RejectionReceipt({ caseFile }: { caseFile: CaseFile }) {
  const { t, lang } = useI18n();
  if (caseFile.state !== "rejected") return null;
  const rejection = (caseFile.audit ?? []).slice().reverse().find((row): row is Record<string, unknown> => !!row && typeof row === "object" && "action" in row && (row.action === "rejected" || row.action === "authorization_denied"));
  return (
    <section className="decision-block" data-rejection-receipt="true">
      <h3>{t("case.state.rejected")}</h3>
      {rejection?.action === "authorization_denied" ? (
        <p data-authorization-denied="true">{t("review.authorizationDenied")}</p>
      ) : (
        <><p>{typeof rejection?.comment === "string" ? rejection.comment : t("runs.notRecorded")}</p>
          <dl className="facts"><dt>{t("decision.receiptApprover")}</dt>
            <dd>{typeof rejection?.actor_label === "string" ? rejection.actor_label : t("runs.notRecorded")}</dd></dl></>
      )}
      <dl className="facts"><dt>{t("decision.receiptTime")}</dt>
        <dd>{formatDateTime(typeof rejection?.at === "string" ? rejection.at : null, lang)}</dd></dl>
    </section>
  );
}

function PlanMetrics({ caseFile, plan, checks }: {
  caseFile: CaseFile;
  plan: ProductPlan;
  checks: ReturnType<typeof effectiveChecks>["checks"];
}) {
  const { t } = useI18n();
  const floor = marginFloor(plan);
  const spend = planNewSpend(plan);
  const orders = orderCount(caseFile.order);
  const dateCheck = checks.find(
    (check) =>
      check.code === "on_time" ||
      check.code === "date" ||
      check.code.includes("date"),
  );
  const datePlanChecked = dateCheck?.status === "pass";
  return (
    <div className="kpi-grid">
      <div className="kpi" data-kpi="new-spend">
        <span className="kpi-label">{t("decision.newSpend")}</span>
        <strong className="kpi-value">{formatCurrency(spend)}</strong>
        <span className="kpi-note sr-only">{t("decision.newSpendNote")}</span>
      </div>
      <div className="kpi" data-kpi="margin" data-margin-verified={hasNewSpendBasis(plan) && checks.some(check => check.code.includes("margin") && check.status === "pass") ? "true" : "false"}>
        <span className="kpi-label">{marginLabel(plan, t)}</span>
        <strong className="kpi-value">{marginValue(plan, t)}</strong>
        {floor !== null ? (
          <span className="kpi-note">
            {t("decision.marginFloor", { floor })}
          </span>
        ) : (
          <span className="kpi-note is-planned">
            {t("decision.marginPlanned")}
          </span>
        )}
        <span className="kpi-note sr-only">{t(hasNewSpendBasis(plan) ? "decision.marginBasis" : "decision.marginLegacyNote")}</span>
      </div>
      <div className="kpi" data-kpi="due">
        <span className="kpi-label">{t("decision.due")}</span>
        <strong className="kpi-value">
          {dueWindow(caseFile, t)}
        </strong>
        <span className="kpi-note">
          {plan.on_time
            ? datePlanChecked
              ? t("case.onTimeVerified")
              : t("case.onTimePlanned")
            : plan.on_time === false ? t("v9.onTimeFailed") : t("v11.dueUnmeasured")}
        </span>
      </div>
      <div className="kpi" data-kpi="units">
        <span className="kpi-label">{t("decision.units")}</span>
        <strong className="kpi-value">
          {formatQuantity(caseFile.order.units)}
        </strong>
        <span className="kpi-note sr-only">
          {orders
            ? t("decision.unitsValue", {
                units: formatQuantity(caseFile.order.units),
                orders,
              })
            : t("decision.unitsValuePlain", {
                units: formatQuantity(caseFile.order.units),
              })}
        </span>
      </div>
    </div>
  );
}

export function DecisionPanel({
  caseFile,
  gate,
  checksInfo,
  mode,
  busy,
  approver,
  comment,
  canPrepare,
  canDecide,
  decisionPending,
  nextCaseId,
  onComment,
  onApprove,
  onRequestChanges,
  onReject,
  onPrepare,
  onNext,
  onViewAudit,
}: {
  caseFile: CaseFile;
  mode: CaseMode;
  busy: "approving" | "preparing" | null;
  approver: string;
  gate: ApprovalGate;
  checksInfo: ReturnType<typeof effectiveChecks>;
  comment: string;
  canPrepare: boolean;
  canDecide: boolean;
  decisionPending: boolean;
  nextCaseId: string | null;
  onComment: (value: string) => void;
  onApprove: () => void;
  onRequestChanges: () => void;
  onReject: () => void;
  onPrepare: () => void;
  onNext: () => void;
  onViewAudit: () => void;
}) {
  const { t } = useI18n();
  const plan = caseFile.plan;
  const state = caseFile.state;
  const execution = caseFile.execution;
  const fixture = mode === "fixture";
  const awaiting = state === "awaiting_approval";
  const authorizationPending = caseFile.decision?.authorization_pending === true;
  const { canApprove, block } = gate;

  if (execution) {
    return (
      <div className="decision-panel" data-decision-panel="true">
        <ExecutionReceipt
          caseFile={caseFile}
          nextCaseId={nextCaseId}
          onNext={onNext}
          onViewAudit={onViewAudit}
        />
      </div>
    );
  }

  if (!plan) {
    return (
      <div className="decision-panel" data-decision-panel="true">
        <section className="decision-block">
          <div className="decision-block-head">
            <h3>{t(state === "awaiting_selection" ? "candidate.awaiting" : state === "rejected" ? "case.state.rejected" : "case.noPlanTitle")}</h3>
            <span className={`case-state-pill is-${stateTone(state)}`}>
              {caseOutcomeLabel(caseFile, t)}
            </span>
          </div>
          <p className="decision-note">
            {state === "rejected" && caseFile.comparison ? t("candidate.recordedNote") : preparationMessage(caseFile, t)}
          </p>
          {mode === "live" && state === "preparing" && !caseFile.decision?.repreparation_pending ? (
            <button
              className="secondary decision-secondary"
              type="button"
              onClick={onPrepare}
              disabled={busy !== null || !canPrepare || caseFile.decision?.can_resume_preparation === false}
              data-prepare-case="true"
            >
              {busy === "preparing" ? t("case.preparingPlan") : t(caseFile.decision?.preparation_pending ? "v10.resumePreparation" : "case.retryPrepare")}
            </button>
          ) : null}
        </section>
        <RejectionReceipt caseFile={caseFile} />
      </div>
    );
  }

  const scopeBody = t("decision.scopeBody", {
    documents: uniqueActionDocuments(caseFile),
    units: formatQuantity(caseFile.order.units),
    due: dueWindow(caseFile, t),
  });

  return (
    <div className="decision-panel" data-decision-panel="true">
      {plan.objective && <p data-selected-candidate="true">{caseFile.decision?.selection_pending ? `${t("candidate.lastConfirmed")}: ${candidateName(plan, t)}` : t("candidate.selectedScope", { name: candidateName(plan, t) })}</p>}
      {plan.objective && <p className="sr-only" data-selected-objective="true">{candidateExplanation(plan, t)} {t("candidate.preferenceNote")}</p>}
      {caseFile.decision?.revision_pending && <p className="decision-note" data-displayed-plan="true">{t("v10.oldPlanVersion", { version: caseFile.revision?.version ?? 1 })}</p>}
      <PlanMetrics caseFile={caseFile} plan={plan} checks={checksInfo.checks} />

      <section className="decision-block" data-decision-scope="true">
        <div className="decision-block-head">
          <h3>{t("decision.scopeTitle")}</h3>
        </div>
        <p className="decision-scope">{scopeBody}</p>
      </section>

      <PolicyChecks checks={checksInfo.checks} derived={checksInfo.derived} unknownChecks={caseFile.decision?.unknown_checks} />
      <RejectionReceipt caseFile={caseFile} />

      <section className="decision-block" data-decision-approval="true">
        <div className="field">
          <label htmlFor={`case-approver-${caseFile.case_id}`}>
            {t("decision.approver")}
          </label>
          <input
            id={`case-approver-${caseFile.case_id}`}
            value={approverLabel(approver, t)}
            title={approver}
            readOnly
            aria-readonly="true"
            autoComplete="name"
          />
        </div>
        <div className="field">
          <label htmlFor={`case-comment-${caseFile.case_id}`}>
            {t("decision.comment")}
          </label>
          <textarea
            id={`case-comment-${caseFile.case_id}`}
            value={comment}
            onChange={(event) => onComment(event.target.value)}
            placeholder={t("decision.commentPlaceholder")}
            disabled={!canApprove || authorizationPending}
            maxLength={2000}
            rows={2}
          />
        </div>
        {authorizationPending && <p className="decision-note" data-authorization-pending="true">{t("v10.authorizationPending")}</p>}

        <div className="decision-actions">
          <button
            className="primary decision-primary"
            type="button"
            onClick={onApprove}
            disabled={!canApprove}
            data-case-approve="true"
          >
            {busy === "approving" ? t(state === "executing" ? "decision.approving" : "v10.submittingApproval") : t(authorizationPending ? "v10.continueApproval" : "decision.approve")}
          </button>
          <button
            className="secondary"
            type="button"
            onClick={onRequestChanges}
            disabled={fixture || !canPrepare || !awaiting || busy !== null || caseFile.decision?.can_request_changes !== true || !validRevisionMargin(suggestedRevisionMargin(caseFile), revisionFloor(caseFile))}
            title={!validRevisionMargin(suggestedRevisionMargin(caseFile), revisionFloor(caseFile)) ? t(revisionFloor(caseFile) === null ? "v10.marginUnknown" : "v10.invalidMargin") : caseFile.decision?.can_request_changes === true ? undefined : !awaiting ? caseOutcomeLabel(caseFile, t) : t("v9.reviseUnavailable")}
            data-case-request-changes="true"
          >
            {t("decision.requestChanges")}
          </button>
          <button
            className="secondary decision-reject"
            type="button"
            onClick={onReject}
            disabled={fixture || !canDecide || busy !== null || caseFile.decision?.can_reject !== true}
            data-case-reject="true"
          >
            {t("decision.reject")}
          </button>
        </div>

        {fixture ? null : busy !== null || decisionPending ? (
          <p className="decision-note" data-decision-in-progress="true">
            {t("v10.operationPending")}
          </p>
        ) : !canApprove && block ? (
          <div className="decision-disabled" data-decision-disabled="true" data-block-kind={block.kind}>
            <p className="decision-disabled-reason">{block.reason}</p>
            {block.also ? <p className="decision-disabled-also" data-decision-block-also="true">{block.also}</p> : null}
            {block.recovery ? <p className="decision-disabled-recovery" data-block-recovery="true">{block.recovery}</p> : null}
          </div>
        ) : null}
      </section>

    </div>
  );
}

export function StickyApproval({ caseFile, gate, onApprove }: {
  caseFile: CaseFile;
  gate: ApprovalGate;
  onApprove: () => void;
}) {
  const { t } = useI18n();
  return (
    <div
      className={`case-sticky-decision${gate.canApprove ? "" : " is-blocked"}`}
      data-case-sticky-decision="true"
      data-sticky-blocked={gate.canApprove ? undefined : "true"}
    >
      <div>
        <strong>{t(gate.canApprove ? "v11.stickyTitle" : "v13.stickyBlockedTitle")}</strong>
        <span>{t("v11.stickyScope", { documents: uniqueActionDocuments(caseFile), units: formatQuantity(caseFile.order.units) })}</span>
        {!gate.canApprove && gate.block ? <span className="sticky-block-reason" data-sticky-block-reason="true">{gate.block.reason}</span> : null}
        {!gate.canApprove && gate.block?.also ? <span className="sticky-block-also" data-sticky-block-also="true">{gate.block.also}</span> : null}
        {!gate.canApprove && gate.block?.recovery ? <span className="sticky-block-recovery" data-sticky-block-recovery="true">{gate.block.recovery}</span> : null}
      </div>
      <button type="button" className="primary" data-case-approve-sticky="true"
        disabled={!gate.canApprove}
        title={gate.canApprove ? undefined : gate.block?.reason}
        onClick={onApprove}>
        {t("decision.approve")}
      </button>
    </div>
  );
}
