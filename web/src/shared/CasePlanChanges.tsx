import { recordedApproval } from "./decisionSummary";
import { useState } from "react";
import { CostBreakdown } from "./CostBreakdown";
import { DecisionFacts, ChoiceReason } from "./DecisionFacts";
import { OrderReadiness } from "./OrderReadiness";
import { ImpactChain } from "./ImpactChain";
import { preparationMessage } from "@workbench/casePreparation";
import {
  actionKindClass,
  actionKindLabel,
  actionSummary,
  formatCheckValue,
  formatQuantity,
  friendlyDocument,
  type CaseMode,
} from "./caseUi";
import { useI18n, type MessageKey } from "@workbench/i18n";
import type { CaseFile, ProductAction, ProductPlan } from "@workbench/types";
import { VerificationSection } from "./CaseExecutionEvidence";

function missingPlanFacts(plan: ProductPlan, caseFile: CaseFile): string[] {
  const missing: string[] = [];
  if (!plan.costs) missing.push("costs");
  if (!plan.order_readiness) missing.push("readiness");
  if (!plan.impact_chain) missing.push("impact");
  if (!plan.decision_metrics) missing.push("constraints");
  if (!caseFile.approval?.comment?.trim()) missing.push("reason");
  return missing;
}

function ActionTable({
  plan,
  caseFile,
}: {
  plan: ProductPlan;
  caseFile: CaseFile;
}) {
  const { t } = useI18n();
  return (
    <div className="change-table-wrap">
      <table className="change-table" data-change-table="true">
        <thead>
          <tr>
            <th>{t("case.colDocument")}</th>
            <th>{t("case.colAction")}</th>
            <th>{t("case.colQty")}</th>
            <th>{t("case.colWhy")}</th>
          </tr>
        </thead>
        <tbody>
          {plan.actions.map((action: ProductAction, index: number) => (
            <tr key={`${action.kind}-${action.document}-${index}`}>
              <td className="mono" data-action-document={action.document}>
                {friendlyDocument(action.document, t, plan.actions)}
              </td>
              <td>
                <span className={`case-action-kind ${actionKindClass(action.kind)}`}>
                  {actionKindLabel(action.kind, t)}
                </span>
              </td>
              <td>{formatQuantity(action.quantity)}</td>
              <td className="change-summary">
                {actionSummary(action, caseFile, t)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const DIFF_FIELDS: Record<string, MessageKey> = {
  quantity: "case.colQty", unit_price: "case.diffUnitPrice", arrival_day: "case.diffArrivalDay", date_planned: "case.diffPlannedDate",
  start_day: "case.diffStartDay", due_day: "case.diffDueDay", date_start: "case.diffStartDate", date_deadline: "case.diffDeadline",
  product_code: "case.diffProduct", vendor_ref: "case.factVendor", workcenter_code: "case.factWorkcenter", supply_role: "case.diffSupplyRole", state: "cases.colState",
  duration_expected_minutes: "case.diffDuration", date_finished: "case.diffFinishDate", time_per_unit_minutes: "case.diffUnitTime", unit_cost: "case.diffUnitCost", lead_days: "case.diffLeadDays",
};
function SnapshotFields({ value, actions }: { value: ProductAction["before"]; actions: ProductAction[] }) {
  const { t } = useI18n();
  if (!value || !Object.keys(value).length) return <p>{t("runs.notRecorded")}</p>;
  const scalar = Object.entries(value).filter(([key, item]) => key in DIFF_FIELDS && (item === null || typeof item !== "object"));
  const fields = (entries: [string, unknown][]) => <dl className="change-diff-fields">{entries.map(([key, item]) => <div key={key}><dt>{t(DIFF_FIELDS[key])}</dt><dd>{formatCheckValue(item as string | number | boolean | null, t)}</dd></div>)}</dl>;
  return <>
    {fields(scalar)}
    {Array.isArray(value.origin_refs) && <details className="change-diff-nested"><summary>{t("case.diffOrigins", { count: value.origin_refs.length })}</summary><ul>{value.origin_refs.map((item, index) => {
      const ref = item && typeof item === "object" ? item as Record<string, unknown> : {};
      const name = typeof ref.name === "string" && ref.name ? friendlyDocument(ref.name, t, actions) : null;
      const token = typeof ref.token === "string" ? ref.token : "";
      return <li key={index}>{name ?? (token.startsWith("new:") ? t("case.diffUnassigned", { document: friendlyDocument(token, t, actions) }) : t("case.diffNameMissing"))}</li>;
    })}</ul></details>}
    {(["workorder_plan", "public_standard"] as const).map(key => {
      const nested = value[key];
      return nested && typeof nested === "object" && !Array.isArray(nested) ? <details className="change-diff-nested" key={key}><summary>{t(key === "workorder_plan" ? "case.diffWorkorder" : "case.diffStandard")}</summary>{fields(Object.entries(nested).filter(([field]) => field in DIFF_FIELDS))}</details> : null;
    })}
  </>;
}

export function ActionDiff({ plan }: { plan: ProductPlan }) {
  const { t } = useI18n();
  return (
    <div className="change-diff" data-change-diff="true">
      {plan.actions.map((action: ProductAction, index: number) => {
        return (
          <div
            className="change-diff-row"
            key={`${action.kind}-${action.document}-${index}`}
          >
            <div className="change-diff-head">
              <span className="mono">
                {friendlyDocument(action.document, t, plan.actions)}
              </span>
              <span className={`case-action-kind ${actionKindClass(action.kind)}`}>
                {actionKindLabel(action.kind, t)}
              </span>
              <span className="change-diff-qty">
                {formatQuantity(action.quantity)} {t("cases.units")}
              </span>
            </div>
            <div className="change-diff-cols">
              <div className="change-diff-col is-before">
                <span className="change-diff-label">{t("case.before")}</span>
                <SnapshotFields value={action.before} actions={plan.actions} />
              </div>
              <div className="change-diff-col is-after">
                <span className="change-diff-label">{t("case.after")}</span>
                <SnapshotFields value={action.after} actions={plan.actions} />
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function PlanChanges({ caseFile, mode, preparing, prepareDisabled, onPrepare }: {
  caseFile: CaseFile;
  mode: CaseMode;
  preparing: boolean;
  prepareDisabled: boolean;
  onPrepare: () => void;
}) {
  const { t } = useI18n();
  const plan = caseFile.plan;
  const [planView, setPlanView] = useState<"table" | "diff">("table");
  const planApproved = Boolean(plan && recordedApproval(caseFile)?.plan_id === plan.plan_id);
  const changesTitle = caseFile.decision?.revision_pending
    ? t("v10.oldPlanVersion", { version: caseFile.revision?.version ?? 1 })
    : t(planApproved ? "case.approvedChangesTitle" : "case.proposedTitle");
  return (
    <section className="case-section" data-case-changes="true">
      <div className="case-section-head">
        <div>
          <h2>{changesTitle}</h2>
          {caseFile.revision && <p className="sr-only">{t("v9.planVersion", { version: caseFile.revision.version })}{caseFile.revision.reason ? ` · ${caseFile.revision.reason}` : ""}</p>}
        </div>
        {plan ? (
          <div className="segmented" role="group" aria-label={changesTitle}>
            <button
              type="button"
              className={planView === "table" ? "is-active" : ""}
              aria-pressed={planView === "table"}
              onClick={() => setPlanView("table")}
              data-plan-view="table"
            >
              {t("case.tableView")}
            </button>
            <button
              type="button"
              className={planView === "diff" ? "is-active" : ""}
              aria-pressed={planView === "diff"}
              onClick={() => setPlanView("diff")}
              data-plan-view="diff"
            >
              {t("case.diffView")}
            </button>
          </div>
        ) : null}
      </div>

      {plan ? (
        planView === "table" ? (
          <ActionTable plan={plan} caseFile={caseFile} />
        ) : (
          <ActionDiff plan={plan} />
        )
      ) : (
        <div className="case-no-plan">
          <h3>{t(caseFile.state === "awaiting_selection" ? "candidate.awaiting" : "case.noPlanTitle")}</h3>
          <p className="muted">
            {preparationMessage(caseFile, t)}
          </p>
          {mode === "live" && caseFile.state === "preparing" && !caseFile.decision?.repreparation_pending ? (
            <button
              className="secondary"
              type="button"
              onClick={onPrepare}
              disabled={prepareDisabled || caseFile.decision?.can_resume_preparation === false}
              data-prepare-case="true"
            >
              {preparing ? t("case.preparingPlan") : t(caseFile.decision?.preparation_pending ? "v10.resumePreparation" : "case.prepare")}
            </button>
          ) : null}
        </div>
      )}
    </section>
  );
}

export function PlanOutcomes({ caseFile }: { caseFile: CaseFile }) {
  const { t } = useI18n();
  const plan = caseFile.plan;
  const missing = plan ? missingPlanFacts(plan, caseFile) : [];
  return <>
    {plan?.costs ? <CostBreakdown costs={plan.costs} actions={plan.actions} /> : null}
    {plan?.order_readiness ? <OrderReadiness plan={plan} /> : null}
    {plan?.impact_chain ? <ImpactChain plan={plan} /> : null}
    {plan?.decision_metrics ? <DecisionFacts plan={plan} /> : null}
    {plan && recordedApproval(caseFile)?.comment?.trim() ? (
      caseFile.execution ? (
        <details className="case-section case-technical" data-technical-details="true">
          <summary>{t("decisionFacts.choice")}</summary>
          <ChoiceReason caseFile={caseFile} />
        </details>
      ) : <ChoiceReason caseFile={caseFile} />
    ) : null}
    {caseFile.execution ? <VerificationSection caseFile={caseFile} /> : null}
    {missing.length > 0 ? (
      <section className="case-section case-missing-summary" data-case-missing="true">
        <h2>{t("v11.missingTitle")}</h2>
        <p>{t("v11.missingBody", { items: missing.map(item => t(`v11.missing.${item}` as MessageKey)).join(t("v11.listSeparator")) })}</p>
      </section>
    ) : null}
  </>;
}
