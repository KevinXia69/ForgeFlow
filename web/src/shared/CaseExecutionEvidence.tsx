import { originalScoreThresholdMiss } from "./verificationExplanation";
import { RecordedRules, productRuleEvaluation } from "./RecordedRules";
import { useState, type RefObject } from "react";
import { ActivityPanel } from "./Activity";
import {
  caseOutcomeLabel,
  isCaseVerified,
  isExecutionUnknown,
  actionKindLabel,
  verifierKindKey,
  approverLabel,
  formatDateTime,
  formatQuantity,
  friendlyDocument,
  shortId,
  stateTone,
  verifierSummary,
  verifierSummaryText,
  type CaseMode,
} from "./caseUi";
import { ReadbackState, executionStatusLabel } from "@workbench/caseDetailView";
import { useI18n } from "@workbench/i18n";
import type { ActivityState, CaseFile } from "@workbench/types";

export function VerificationSection({ caseFile }: { caseFile: CaseFile }) {
  const { t } = useI18n();
  const [recordView, setRecordView] = useState<"writes" | "readback">("readback");
  const execution = caseFile.execution;
  if (!execution || execution.status === "not_started") return null;
  const summary = verifierSummary(execution, t, caseFile.result);
  const records = execution.readback?.records ?? [];
  const writes = execution.writes;
  const showingReadback = recordView === "readback";
  return (
    <section className="case-section" data-case-verification="true">
      <div className="case-section-head">
        <h2>{t("case.verificationTitle")}</h2>
        <span
          className={`case-verifier is-${summary.tone}`}
          data-verifier-status={summary.status}
        >
          {summary.label}
        </span>
      </div>
      <div className="verification-grid">
        <div className="verification-block">
          <h3>{t(execution.verifier?.source === "synthetic_executor" ? "v9.simulatedCheck" : "case.verifierTitle")}</h3>
          {/* The rule counts live once, in the recorded-rules block below; this
              line states the status only. */}
          <p className="verification-primary" data-verification-verifier="true" data-verification-counts="moved">
            {summary.label}
          </p>
          {originalScoreThresholdMiss(execution) && <p className="decision-note" data-score-threshold-explanation="true">{t("case.scoreThresholdFailure")}</p>}
          {execution.verifier?.checks?.length ? (
            <ul className="case-checks">
              {execution.verifier.checks.map((check, index) => {
                // Some verifiers report the aggregate score in the document slot;
                // it is not a document, and the score is already stated once.
                const raw = (check.document ?? "").trim();
                const scoreLike = /^\d+(\.\d+)?\/\d+$/.test(raw);
                return (
                  <li key={`${raw || "check"}-${index}`}>
                    <span
                      className={check.passed === false ? "is-failed" : check.passed === true ? "is-success" : "is-unknown"}
                      aria-hidden="true"
                    >
                      {check.passed === false ? "✗" : check.passed === true ? "✓" : "—"}
                    </span>
                    <span className={scoreLike ? undefined : "mono"}>
                      {scoreLike ? t("v13.verifierAggregate") : raw || "—"}
                    </span>
                    <span>{t(verifierKindKey(check.kind))}</span>

                  </li>
                );
              })}
            </ul>
          ) : null}
        </div>
        <div className="verification-block" data-record-view={recordView}>
          <div className="verification-block-head">
            <h3>{t("case.recordsTitle")}</h3>
            <div className="segmented" role="group" aria-label={t("case.recordsTitle")}>
              <button type="button" className={showingReadback ? "" : "is-active"} aria-pressed={!showingReadback}
                onClick={() => setRecordView("writes")} data-record-view-button="writes">
                {t("v13.recordViewWrites", { count: writes.length })}
              </button>
              <button type="button" className={showingReadback ? "is-active" : ""} aria-pressed={showingReadback}
                onClick={() => setRecordView("readback")} data-record-view-button="readback">
                {t("v13.recordViewReadback", { count: records.length })}
              </button>
            </div>
          </div>
          <p className="verification-primary" data-records-summary="true">
            {showingReadback
              ? execution.readback
                ? t(Array.isArray(execution.readback.records) ? "decision.receiptReadbackValue" : "decision.receiptReadbackUnknown", {
                  count: records.length,
                  steps: execution.readback.verified_steps ?? "—",
                })
                : t("runs.notRecorded")
              : isExecutionUnknown(caseFile)
                ? t("v9.writeScopeUnknown")
                : t("case.writesCount", { count: writes.length })}
          </p>
          {showingReadback ? (
            records.length > 0 ? (
              <ul className="case-readback" data-record-list="readback">
                {records.map((record, index) => (
                  <li key={`${record.document ?? "record"}-${index}`}>
                    <span className="mono">{friendlyDocument(record.document, t, caseFile.plan?.actions)}</span>
                    <span>{actionKindLabel(record.kind, t)}</span>
                    <ReadbackState state={record.state} t={t} />
                  </li>
                ))}
              </ul>
            ) : null
          ) : writes.length > 0 ? (
            <ul className="case-readback" data-record-list="writes">
              {writes.map((write, index) => (
                <li key={`${write.document ?? "write"}-${index}`}>
                  <span className="mono">{friendlyDocument(write.document, t, caseFile.plan?.actions)}</span>
                  <span>{actionKindLabel(write.kind, t)}</span>
                  <span>{formatQuantity(write.quantity)}</span>
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      </div>
      {execution.verifier?.source !== "synthetic_executor" && <RecordedRules evaluation={productRuleEvaluation(execution.verifier)} />}
    </section>
  );
}

function EvidencePanel({
  caseFile,
  mode,
  evidenceRef,
}: {
  caseFile: CaseFile;
  mode: CaseMode;
  evidenceRef: RefObject<HTMLDivElement | null>;
}) {
  const { t, lang } = useI18n();
  const plan = caseFile.plan;
  const dataType =
    mode === "fixture"
      ? t("case.evidenceSynthetic")
      : caseFile.synthetic
        ? t("case.dataSyntheticLive")
        : t("case.evidenceLive");
  return (
    <section
      className="case-evidence"
      id="case-evidence"
      tabIndex={-1}
      data-case-evidence="true"
      ref={evidenceRef}
    >
      <div className="decision-block-head">
        <h3>{t("inbox.evidenceTitle")}</h3>
        <span className="case-data-type">{dataType}</span>
      </div>
      <dl className="case-evidence-facts">
        <dt>{t("case.evidenceCaseId")}</dt>
        <dd className="mono">{caseFile.case_id}</dd>
        <dt>{t("case.evidenceDataType")}</dt>
        <dd>{dataType}</dd>
        <dt>{t("case.evidencePlanId")}</dt>
        <dd className="mono" title={plan?.plan_id}>
          {plan ? shortId(plan.plan_id, 24) : "—"}
        </dd>
        <dt>{t("case.evidencePolicy")}</dt>
        <dd className="mono" title={plan?.policy_sha256}>
          {plan ? shortId(plan.policy_sha256, 20) : "—"}
        </dd>
        <dt>{t("case.evidenceSnapshot")}</dt>
        <dd className="mono" title={plan?.snapshot_sha256}>
          {plan ? shortId(plan.snapshot_sha256, 20) : "—"}
        </dd>
        <dt>{t("case.evidencePrepared")}</dt>
        <dd>{formatDateTime(plan?.prepared_at, lang)}</dd>
        <dt>{t("case.evidenceApproval")}</dt>
        <dd className="mono">
          {caseFile.approval ? formatDateTime(caseFile.approval.issued_at, lang) : t("case.evidenceNone")}
        </dd>
        <dt>{t("case.evidenceExpires")}</dt>
        <dd>
          {caseFile.approval?.expires_at
            ? formatDateTime(caseFile.approval.expires_at, lang)
            : t("case.evidenceNone")}
        </dd>
        <dt>{t("case.evidenceCreated")}</dt>
        <dd>{formatDateTime(caseFile.created_at, lang)}</dd>
        <dt>{t("case.evidenceUpdated")}</dt>
        <dd>{formatDateTime(caseFile.updated_at, lang)}</dd>
        {caseFile.reason ? (
          <>
            <dt>{t("case.evidenceReason")}</dt>
            <dd className="mono">{caseFile.reason}</dd>
          </>
        ) : null}
      </dl>
    </section>
  );
}

export function ExecutionReceipt({
  caseFile,
  nextCaseId,
  onNext,
  onViewAudit,
}: {
  caseFile: CaseFile;
  nextCaseId: string | null;
  onNext: () => void;
  onViewAudit: () => void;
}) {
  const { t, lang } = useI18n();
  const execution = caseFile.execution;
  const plan = caseFile.plan;
  if (!execution) return null;
  const summary = verifierSummary(execution, t, caseFile.result);
  const success = isCaseVerified(caseFile);
  const simulationPassed = caseFile.result?.simulation_passed === true;
  const records = execution.readback?.records ?? [];
  if (execution.status === "not_started") return (
    <section className="execution-receipt" data-execution-receipt="true" data-receipt-state="not-started">
      <h3>{t("v10.unstartedClosed")}</h3>
      <p className="muted">{formatDateTime(caseFile.updated_at, lang)}</p>
      {((caseFile.audit?.length ?? 0) > 0 || (caseFile.history?.length ?? 0) > 0) &&
        <button type="button" className="secondary" onClick={onViewAudit}>{t("v9.audit")}</button>}
    </section>
  );
  return (
    <section
      className={`execution-receipt ${success ? "is-success" : simulationPassed ? "is-simulated" : caseFile.result?.strict_success === false ? "is-failed" : "is-unknown"}`}
      data-execution-receipt="true"
      data-receipt-state={success ? "success" : simulationPassed ? "simulated" : caseFile.result?.strict_success === false ? "failed" : "unknown"}
    >
      <div className="receipt-head">
        <span className="receipt-mark" aria-hidden="true">
          {success || simulationPassed ? "✓" : "!"}
        </span>
        <div>
          <h3>
            {caseOutcomeLabel(caseFile, t)}
          </h3>
          <p className="receipt-sub">
            {executionStatusLabel(execution.status, t)} · {formatDateTime(caseFile.updated_at, lang)}
          </p>
        </div>
        <span className={`case-verifier is-${summary.tone}`}>
          {summary.label}
        </span>
      </div>

      <dl className="receipt-facts">
        <dt>{t(execution.verifier?.source === "synthetic_executor" ? "v9.simulatedCheck" : "decision.receiptVerifier")}</dt>
        <dd data-receipt-verifier="true">{summary.label}</dd>
        <dt>{t("decision.receiptWrites")}</dt>
        <dd data-receipt-writes="true">
          {isExecutionUnknown(caseFile) ? t("v9.writeScopeUnknown") : t("decision.receiptWritesValue", { count: execution.writes.length })}
        </dd>
        <dt>{t(execution.verifier?.source === "synthetic_executor" ? "v9.simulatedReadback" : "decision.receiptReadback")}</dt>
        <dd data-receipt-readback="true">
          {execution.readback ? t(Array.isArray(execution.readback.records) ? "decision.receiptReadbackValue" : "decision.receiptReadbackUnknown", {
            count: records.length,
            steps: execution.readback.verified_steps ?? "—",
          }) : t("runs.notRecorded") }
        </dd>
        <dt>{t("decision.receiptApprover")}</dt>
        <dd data-receipt-approver="true">{approverLabel(caseFile.approval?.approver_label, t)}</dd>
        <dt>{t("decision.receiptTime")}</dt>
        <dd>{formatDateTime(caseFile.approval?.issued_at, lang)}</dd>
      </dl>
      <details className="receipt-technical" data-receipt-technical="true">
        <summary>{t("v13.technicalDetails")}</summary>
        <dl className="receipt-facts">
          <dt>{t("decision.receiptPlan")}</dt>
          <dd className="mono" title={plan?.plan_id} data-receipt-plan="true">{shortId(plan?.plan_id, 16)}</dd>
          <dt>{t("decision.receiptVerifier")}</dt>
          <dd>{verifierSummaryText(execution, t, caseFile.result)}</dd>
          <dt>{t("decision.receiptApprover")}</dt>
          <dd className="mono">{caseFile.approval?.approver_label || t("runs.notRecorded")}</dd>
          <dt>{t("decision.comment")}</dt>
          <dd data-receipt-comment="true">{caseFile.approval?.comment || "—"}</dd>
        </dl>
      </details>

      {originalScoreThresholdMiss(execution) && <p className="decision-note" data-receipt-score-explanation="true">{t("case.scoreThresholdFailure")}</p>}

      <div className="receipt-actions">
        <button className="primary" type="button" onClick={onViewAudit} data-view-audit="true">
          {t("case.viewAudit")}
        </button>
        <button className="secondary" type="button" onClick={onNext} data-next-case="true">
          {nextCaseId ? t("case.nextCase") : t("case.backToCases")}
        </button>
      </div>
    </section>
  );
}

export function InboxPanel({
  caseFile,
  mode,
  activity,
  evidenceRef,
  onOpenEvidence,
}: {
  caseFile: CaseFile;
  mode: CaseMode;
  activity: ActivityState | null;
  evidenceRef: RefObject<HTMLDivElement | null>;
  onOpenEvidence: () => void;
}) {
  const { t, lang } = useI18n();
  const execution = caseFile.execution;
  const summary = verifierSummary(execution, t, caseFile.result);
  return (
    <div className="inbox-panel" data-inbox-panel="true">
      <section className="decision-block" data-inbox-activity="true">
        <div className="decision-block-head">
          <h3>{t("inbox.activity")}</h3>
        </div>
        {activity ? (
          <ActivityPanel
            state={activity}
            lang={lang}
            className="case-inbox-activity"
            defaultOpen
          />
        ) : null}
      </section>

      <section className="decision-block" data-inbox-summary="true">
        <div className="decision-block-head">
          <h3>{t("inbox.caseSummary")}</h3>
          <span className={`case-state-pill is-${isCaseVerified(caseFile) ? "green" : caseFile.execution ? "neutral" : stateTone(caseFile.state)}`}>
            {caseOutcomeLabel(caseFile, t)}
          </span>
        </div>
        <dl className="inbox-facts">
          <dt>{t("inbox.caseId")}</dt>
          <dd className="mono">{shortId(caseFile.case_id, 12)}</dd>
          <dt>{t("inbox.planId")}</dt>
          <dd className="mono">{shortId(caseFile.plan?.plan_id, 12)}</dd>
          <dt>{t("inbox.state")}</dt>
          <dd>{caseOutcomeLabel(caseFile, t)}</dd>
          <dt>{t("inbox.data")}</dt>
          <dd>
            {mode === "fixture"
              ? t("case.dataSynthetic")
              : caseFile.synthetic
                ? t("case.dataSyntheticLive")
                : t("case.dataLive")}
          </dd>
          <dt>{t("inbox.verifier")}</dt>
          <dd>{summary.label}</dd>
        </dl>
        <button
          className="secondary"
          type="button"
          onClick={onOpenEvidence}
          data-inbox-open-evidence="true"
        >
          {t("inbox.openEvidence")}
        </button>
      </section>

      <EvidencePanel caseFile={caseFile} mode={mode} evidenceRef={evidenceRef} />
    </div>
  );
}
