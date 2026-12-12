import { useEffect, useRef } from "react";
import {
  caseOutcomeLabel,
  isCaseVerified,
  caseSteps,
  caseConclusion,
  dueWindow,
  formatAge,
  formatDateTime,
  formatQuantity,
  orderCount,
  severityLabel,
  severityOf,
  stateTone,
  stepStatusIcon,
  timelineEvents,
  type CaseMode,
  type Step,
  type TimelineEvent,
} from "./caseUi";
import { useI18n, type Translate } from "@workbench/i18n";
import type { CaseFile } from "@workbench/types";
import { focusPageEntry } from "@workbench/workspace";

function disruptionLabel(kind: string, t: Translate): string {
  if (kind === "workcenter_outage") return t("case.disruptionWorkcenter");
  if (kind.includes("supplier")) return t("case.disruptionSupplier");
  return kind;
}

export function DecisionSummary({ caseFile, onEvidence }: { caseFile: CaseFile; onEvidence: () => void }) {
  const { t } = useI18n();
  const orders = orderCount(caseFile.order);
  const state = caseFile.state;
  // One plain sentence a reader can repeat: what succeeded and on what evidence.
  const conclusion = caseConclusion(caseFile, t);
  const action = state === "awaiting_approval"
    ? t("v11.decisionAwaiting")
    : state === "executing"
      ? t("v11.decisionExecuting")
      : state === "succeeded"
        ? t("v11.decisionSucceeded")
        : state === "failed"
          ? t("v11.decisionFailed")
          : state === "rejected"
            ? t("v11.decisionRejected")
            : state === "expired"
              ? t("v11.decisionExpired")
              : t("v11.decisionPreparing");
  return (
    <section className="case-decision-summary" data-case-decision-summary="true">
      <h2>{action}</h2>
      {conclusion ? <p className="case-conclusion" data-case-conclusion="true">{conclusion}</p> : null}
      <div className="case-decision-facts">
        <span><strong>{orders ?? "?"}</strong> {t("v11.decisionOrders")}</span>
        <span><strong>{formatQuantity(caseFile.order.units)}</strong> {t("v11.decisionUnits")}</span>
      </div>
      {state === "awaiting_approval" ? (
        <div className="case-decision-actions">
          <button type="button" className="secondary case-decision-action" data-review-plan="true"
            onClick={() => document.querySelector("[data-decision-panel]")?.scrollIntoView({ behavior: "smooth", block: "start" })}>
            {t("v11.reviewPlan")}
          </button>
          <button type="button" className="secondary" data-case-evidence-link="true" onClick={onEvidence}>
            {t("v11.viewEvidence")}
          </button>
        </div>
      ) : (
        <div className="case-decision-actions">
          <button type="button" className="secondary" data-case-evidence-link="true" onClick={onEvidence}>
            {t(state === "failed" ? "v11.viewFailure" : state === "executing" ? "v11.viewProgress" : "v11.viewReceipt")}
          </button>
        </div>
      )}
    </section>
  );
}

function StatusStepper({ caseFile }: { caseFile: CaseFile }) {
  const { t } = useI18n();
  const steps = caseSteps(caseFile);
  return (
    <ol className="status-stepper" data-case-stepper="true" aria-label={t("case.step.detected")}>
      {steps.map((step: Step, index: number) => (
        <li
          key={`${step.key}-${index}`}
          className={`status-step is-${step.status}`}
          data-step={step.key}
          data-step-status={step.status}
        >
          <span className="status-step-dot" aria-hidden="true">
            {stepStatusIcon(step.status)}
          </span>
          <span className="visually-hidden">{t("case.stepOf", { index: index + 1, total: steps.length })}</span>
          <span className="status-step-label">{t(step.labelKey)}</span>
          {index < steps.length - 1 ? (
            <span className="status-step-line" aria-hidden="true" />
          ) : null}
        </li>
      ))}
    </ol>
  );
}

export function Timeline({ caseFile }: { caseFile: CaseFile }) {
  const { t, lang } = useI18n();
  const events: TimelineEvent[] = timelineEvents(caseFile, t, lang);
  return (
    <ol className="case-timeline" data-case-timeline="true" aria-label={t("case.timelineAria")}>
      {events.map((event: TimelineEvent) => (
        <li
          key={event.id}
          className={`case-timeline-event is-${event.status}`}
          data-timeline-event={event.id}
          data-event-status={event.status}
        >
          <span className="case-timeline-dot" aria-hidden="true">
            {stepStatusIcon(event.status)}
          </span>
          <div className="case-timeline-body">
            <strong>{event.label}</strong>
            <p>{event.detail}</p>
          </div>
          <time className="case-timeline-time">{event.time}</time>
        </li>
      ))}
    </ol>
  );
}

export function CaseFacts({ caseFile, mode }: { caseFile: CaseFile; mode: CaseMode }) {
  const { t, lang } = useI18n();
  const orders = orderCount(caseFile.order);
  return (
    <section className="case-section" data-case-facts="true">
      <div className="case-section-head">
        <h2>{t("case.factsTitle")}</h2>
        <span className="case-data-type">
          {mode === "fixture"
            ? t("case.dataSynthetic")
            : caseFile.synthetic
              ? t("case.dataSyntheticLive")
              : t("case.dataLive")}
        </span>
      </div>
      <dl className="case-facts-grid">
        <div>
          <dt>{t("case.factOrder")}</dt>
          <dd className="mono">{caseFile.order.ref}</dd>
        </div>
        <div>
          <dt>{t("case.factProduct")}</dt>
          <dd>{caseFile.order.product}</dd>
        </div>
        <div>
          <dt>{t("case.factUnits")}</dt>
          <dd>
            {formatQuantity(caseFile.order.units)} {t("cases.units")}
            {orders ? ` · ${t("cases.ordersCount", { count: orders })}` : ""}
          </dd>
        </div>
        <div>
          <dt>{t("case.factDue")}</dt>
          <dd>{dueWindow(caseFile, t)}</dd>
        </div>
        <div>
          <dt>{t(orders && caseFile.order.customer === `${orders} confirmed sales orders` ? "v10.orderScope" : "case.factCustomer")}</dt>
          <dd>{orders && caseFile.order.customer === `${orders} confirmed sales orders` ? t("v10.confirmedOrders", { count: orders }) : caseFile.order.customer}</dd>
        </div>
        <div>
          <dt>{t(caseFile.disruption.kind === "workcenter_outage" ? "case.factWorkcenter" : "case.factVendor")}</dt>
          <dd>{caseFile.disruption.workcenter || caseFile.disruption.vendor || t("v9.unknown")}</dd>
        </div>
        <div>
          <dt>{t("case.factDisruption")}</dt>
          <dd>{disruptionLabel(caseFile.disruption.kind, t)}</dd>
        </div>
        <div>
          <dt>{t("case.factCreated")}</dt>
          <dd>{formatDateTime(caseFile.created_at, lang)}</dd>
        </div>
        <div>
          <dt>{t("case.factUpdated")}</dt>
          <dd>{formatDateTime(caseFile.updated_at, lang)}</dd>
        </div>
      </dl>
    </section>
  );
}

export function CaseHeader({ caseFile, mode, lastReadAt }: {
  caseFile: CaseFile;
  mode: CaseMode;
  lastReadAt: string | null;
}) {
  const { t, lang } = useI18n();
  const headingRef = useRef<HTMLHeadingElement>(null);
  // Case identity changes are navigation; background reads are not.
  useEffect(() => { focusPageEntry(headingRef.current); }, [caseFile.case_id]);
  const severity = severityOf(caseFile);
  const isSupplier = caseFile.disruption.kind.includes("supplier");
  const heading = t(
    isSupplier ? "case.headingSupplierCancellation" : caseFile.disruption.kind === "workcenter_outage" ? "case.headingWorkcenter" : "case.headingGeneric",
    { product: caseFile.order.product },
  );
  const orders = orderCount(caseFile.order);
  return (
    <header className="case-detail-head">
      <div className="case-title-row">
        <div className="case-title-copy">
          <h1 ref={headingRef} tabIndex={-1} data-case-heading="true">{heading}</h1>
          <p className="case-detail-sub">
            {t("cases.productLine", {
              product: caseFile.order.product,
              units: formatQuantity(caseFile.order.units),
            })}
            {orders ? ` · ${t("cases.ordersCount", { count: orders })}` : ""}
            {caseFile.order.customer !== `${orders} confirmed sales orders` && <> · {caseFile.order.customer}</>}
          </p>
        </div>
        <span
          className={`case-state-pill is-${isCaseVerified(caseFile) ? "green" : caseFile.execution ? "neutral" : stateTone(caseFile.state)}`}
          data-case-state={caseFile.state}
          role="status"
        >
          <span className="case-state-dot" aria-hidden="true" />
          {caseOutcomeLabel(caseFile, t)}
        </span>
      </div>

      <details className="case-meta-details" data-case-meta-details="true">
        <summary>{t("case.metaSummary")}</summary>
        {lastReadAt ? (
          <p className="case-meta-read" data-case-last-confirmed="true">{t("v9.lastCaseRead", { time: formatDateTime(lastReadAt, lang) })}</p>
        ) : null}
        <dl className="case-meta">
        <div>
          <dt>{t("case.severityLabel")}</dt>
          <dd>
            <span className={`case-severity is-${severity}`} data-severity={severity}>
              <span className="case-severity-dot" aria-hidden="true" />
              {severityLabel(severity, t)}
            </span>
          </dd>
        </div>
        <div>
          <dt>{t("case.dueLabel")}</dt>
          <dd>{dueWindow(caseFile, t)}</dd>
        </div>
        <div>
          <dt>{t("case.ownerLabel")}</dt>
          <dd>{mode === "fixture" ? t("cases.ownerDemo") : t("cases.ownerYou")}</dd>
        </div>
        <div>
          <dt>{t("case.ageLabel")}</dt>
          <dd>{formatAge(caseFile.created_at, t)}</dd>
        </div>
        <div>
          <dt>{t("case.step.detected")}</dt>
          <dd>{formatDateTime(caseFile.created_at, lang)}</dd>
        </div>
      </dl>
      </details>

      <StatusStepper caseFile={caseFile} />
    </header>
  );
}
