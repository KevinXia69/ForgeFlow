import { useEffect, useRef, useState } from "react";
import { Modal } from "@forgeflow/dsh-primitives";
import { ActivityPanel } from "./Activity";
import { PreparationStatus } from "./PreparationStatus";
import { downloadReceipt } from "@workbench/receipt";
import { CandidateComparison } from "./CandidateComparison";
import { canContinuePreparation } from "@workbench/casePreparation";
import {
  caseOutcomeLabel,
  isExecutionUnknown,
  approvalGate,
  effectiveChecks,
  type CaseMode,
} from "./caseUi";
import { CaseReview } from "@workbench/caseDetailView";
import { useI18n } from "@workbench/i18n";
import type { CaseFile, Capabilities } from "@workbench/types";
import { useWorkspace } from "@workbench/workspace";
import { CaseHeader, CaseFacts, DecisionSummary, Timeline } from "./CaseOverview";
import { InboxPanel } from "./CaseExecutionEvidence";
import { DecisionPanel, StickyApproval } from "./CaseDecisionPanel";
import { PolicyChecks } from "./CasePolicyChecks";
import { ApprovalDialog, DecisionDialog } from "./CaseDecisionDialogs";
import { ActionDiff, PlanChanges, PlanOutcomes } from "./CasePlanChanges";
import { useCaseOperations } from "./useCaseOperations";

type Props = {
  caseFile: CaseFile;
  mode: CaseMode;
  capabilities: Capabilities | null;
  caseReadBlocked?: boolean;
  evidenceOpen?: boolean;
  impactOpen?: boolean;
  nextCaseId: string | null;
  onBack: () => void;
  onAsk: () => void;
  onUpdated: (next: CaseFile) => void;
  onOperationPendingChange?: (pending: boolean) => void;
  onNext: () => void;
  onOpenEvidence: () => void;
  /** When this page last re-read the case. Page metadata, not a case fact. */
  lastReadAt?: string | null;
};

export function CaseDetail({
  caseFile,
  mode,
  capabilities,
  caseReadBlocked = false,
  evidenceOpen = false,
  impactOpen = false,
  nextCaseId,
  onBack,
  onAsk,
  onUpdated,
  onOperationPendingChange,
  onNext,
  onOpenEvidence,
  lastReadAt = null,
}: Props) {
  const { t, lang } = useI18n();
  const [tab, setTab] = useState<"decision" | "inbox">("decision");
  const { display_name: approver } = useWorkspace();
  const operations = useCaseOperations({ caseFile, mode, capabilities, caseReadBlocked, onUpdated, onOperationPendingChange });
  const { busy, decisionBusy, pending, writesBlocked, error, approval, decision, cancellation, runPrepare, runSelect } = operations;
  const plan = caseFile.plan;
  const mainActiveActivity = operations.activity?.active ? operations.activity : null;
  const approveDisabled = writesBlocked || pending || capabilities?.case_approve !== true;
  const prepareDisabled = writesBlocked || busy !== null || capabilities?.case_prepare !== true;
  const evidenceRef = useRef<HTMLDivElement | null>(null);
  const auditRef = useRef<HTMLDetailsElement | null>(null);

  useEffect(() => {
    if (evidenceOpen) { setTab("inbox"); window.setTimeout(() => evidenceRef.current?.scrollIntoView({ block: "start" }), 0); }
  }, [evidenceOpen]);
  useEffect(() => {
    if (!impactOpen) return;
    const timer = window.setTimeout(() => {
      if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
      const target = document.querySelector<HTMLElement>("[data-impact-chain]");
      target?.scrollIntoView({ block: "start" });
      target?.querySelector<HTMLElement>("h2")?.focus({ preventScroll: true });
    }, 0);
    return () => window.clearTimeout(timer);
  }, [impactOpen, caseFile.plan?.plan_id]);

  const viewAudit = () => {
    if (caseFile.execution?.status === "not_started" && auditRef.current) {
      auditRef.current.open = true;
      auditRef.current.querySelector("summary")?.focus();
      return;
    }
    setTab("inbox");
    window.setTimeout(() => {
      evidenceRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 0);
  };

  // The sticky decision bar uses the same gate as the decision panel, so the
  // reason it shows can never drift from the reason the panel shows.
  const checksInfo = effectiveChecks(caseFile, t);
  const gate = approvalGate({
    caseFile,
    checks: checksInfo.checks,
    fixture: mode === "fixture",
    live: mode === "live",
    awaiting: caseFile.state === "awaiting_approval",
    canDecide: !writesBlocked && capabilities?.case_approve === true,
    approvalCapable: capabilities?.case_approve === true,
    capabilities,
    busy: pending,
    t,
  });

  return (
    <article className="case-detail" data-case-detail="true" data-case-mode={mode}>
      <div className="case-detail-nav">
        <button className="case-back" type="button" onClick={onBack}>
          <span aria-hidden="true">←</span> {t("case.back")}
        </button>
        <div className="case-detail-actions">
          <button
            className="secondary case-ask"
            type="button"
            onClick={onAsk}
            data-ask-case="true"
          >
            <span aria-hidden="true">✦</span> {t("case.ask")}
          </button>
          <button className="secondary" type="button" data-export-receipt="true"
            onClick={() => downloadReceipt(caseFile, lang, capabilities?.deployment ?? "local")}>{t("v11.exportReceipt")}</button>
        </div>
      </div>
      <CaseHeader caseFile={caseFile} mode={mode} lastReadAt={lastReadAt} />

      {error ? (
        <p className="case-error" role="alert">{error}</p>
      ) : null}

      <DecisionSummary caseFile={caseFile} onEvidence={() => { setTab("inbox"); window.setTimeout(() => { evidenceRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }); evidenceRef.current?.focus(); }, 0); }} />

      <div className="case-detail-grid">
        <div className="case-detail-main">
          <section className="case-section" data-case-timeline-section="true">
            <div className="case-section-head">
              <h2>{t("case.whatHappened")}</h2>
              {/* The header pill already states the outcome; repeat it only when
                  the execution outcome itself is unknown, which needs saying. */}
              {isExecutionUnknown(caseFile) ? (
                <span className="case-state-caption">{caseOutcomeLabel(caseFile, t)}</span>
              ) : null}
            </div>
            <Timeline caseFile={caseFile} />
          </section>

          <PreparationStatus caseFile={caseFile}
            disabled={prepareDisabled || mode !== "live" || decisionBusy}
            canContinue={canContinuePreparation(caseFile)} onContinue={() => void runPrepare()}
            onReprepare={() => decision.show("reprepare")} />

          <CandidateComparison caseFile={caseFile} readOnly={mode !== "live"}
            disabled={approveDisabled}
            onSelect={planId => void runSelect(planId)} onResume={() => void runSelect()}
            onReject={() => decision.show("reject")}
            renderPlan={candidate => {
              const { checks, derived } = effectiveChecks({ ...caseFile, plan: candidate }, t);
              return <><ActionDiff plan={candidate} /><PolicyChecks checks={checks} derived={derived} /></>;
            }} />

          <CaseReview key={caseFile.case_id} caseFile={caseFile} onUpdated={onUpdated}
            disabled={approveDisabled || mode !== "live"} />
          <CaseFacts caseFile={caseFile} mode={mode} />

          <PlanChanges caseFile={caseFile} mode={mode} preparing={busy === "preparing"}
            prepareDisabled={prepareDisabled}
            onPrepare={runPrepare} />

          {mainActiveActivity ? (
            <ActivityPanel
              state={mainActiveActivity}
              lang={lang}
              className="case-main-activity"
            />
          ) : null}
          <PlanOutcomes caseFile={caseFile} />
        </div>

        <aside className="case-detail-rail">
          <div className="rail-tabs" role="tablist" aria-label={t("decision.title")}>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "decision"}
              className={tab === "decision" ? "is-active" : ""}
              onClick={() => setTab("decision")}
              data-rail-tab="decision"
            >
              {t("decision.tab")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "inbox"}
              className={tab === "inbox" ? "is-active" : ""}
              onClick={() => setTab("inbox")}
              data-rail-tab="inbox"
            >
              {t("inbox.tab")}
              {caseFile.execution ? <span className="rail-tab-dot" aria-hidden="true" /> : null}
            </button>
          </div>

          {tab === "decision" ? (
            <DecisionPanel
              caseFile={caseFile}
              checksInfo={checksInfo}
              gate={gate}
              mode={mode}
              busy={busy}
              decisionPending={decisionBusy}
              approver={approver}
              comment={approval.comment}
              canPrepare={!writesBlocked && !decisionBusy && capabilities?.case_prepare === true}
              canDecide={!writesBlocked && !decisionBusy && capabilities?.case_approve === true}
              nextCaseId={nextCaseId}
              onComment={approval.setComment}
              onApprove={approval.show}
              onRequestChanges={() => decision.show("revision")}
              onReject={() => decision.show("reject")}
              onPrepare={() => void runPrepare()}
              onNext={onNext}
              onViewAudit={viewAudit}
            />
          ) : (
            <InboxPanel
              caseFile={caseFile}
              mode={mode}
              activity={operations.activity}
              evidenceRef={evidenceRef}
              onOpenEvidence={onOpenEvidence}
            />
          )}
        </aside>
      </div>

      <ApprovalDialog caseFile={caseFile} approval={approval} />
      <DecisionDialog caseFile={caseFile} decision={decision} pending={decisionBusy} error={error} />
      {caseFile.decision?.can_reconcile && mode !== "fixture" && <button className="secondary" disabled={writesBlocked || decisionBusy} onClick={operations.reconcile}>{t("v9.reconcile")}</button>}
      {caseFile.decision?.can_cancel_unstarted && mode === "live" && <button type="button" className="secondary" data-cancel-unstarted="true" disabled={approveDisabled} onClick={cancellation.show}>{t("v10.cancelUnstarted")}</button>}
      <Modal open={cancellation.open} closeLabel={t("v9.cancel")} title={t("v10.cancelUnstarted")} onClose={cancellation.close}>
        <p>{t("v10.cancelUnstartedBody")}</p>
        {error && <p role="alert" className="error">{error}</p>}
        <button type="button" className="primary" disabled={approveDisabled || !caseFile.decision?.can_cancel_unstarted} onClick={cancellation.confirm}>{t("v10.cancelUnstartedConfirm")}</button>
      </Modal>
      {(caseFile.audit?.length || caseFile.history?.length) ? <details ref={auditRef} className="case-audit"><summary>{t("v9.audit")}</summary><pre>{JSON.stringify({ revision: caseFile.revision, audit: caseFile.audit, history: caseFile.history }, null, 2)}</pre></details> : null}

      {plan && mode === "live" && caseFile.state === "awaiting_approval" && (
        <StickyApproval caseFile={caseFile} gate={gate} onApprove={approval.show} />
      )}
    </article>
  );
}
