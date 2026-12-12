import { useEffect, useState } from "react";
import { api, ApiError } from "@forgeflow/workbench-ui/api";
import { SelectMenu } from "@forgeflow/workbench-ui/SelectMenu";
import { useI18n } from "./i18n";
import { useWorkspace } from "./workspace";
import { OdooTaskList, useOdooTasks, type PlanTask } from "@forgeflow/workbench-ui/OdooTaskList";

type Prepared = {
  plan_id: number;
  order: { name: string; state: string; amount_total?: number; date_planned?: string };
  task?: { attention: string; need: string };
  facts?: { replacement_goal?: string };
  action_count?: number;
  actions?: Array<{ type?: string; quantity?: number; unit?: string; currency?: string;
                    params?: Record<string, unknown> }>;
  lines?: Array<{ product_id?: [number, string]; product_qty?: number;
                  price_unit?: number; date_planned?: string }>;
};

export function Odoo20PlanPanel({ initialPlanId = null }: { initialPlanId?: number | null }) {
  const { t } = useI18n();
  const { deployment } = useWorkspace();
  const [orderId, setOrderId] = useState("");
  const [reason, setReason] = useState("");
  const [replacementGoal, setReplacementGoal] = useState("commitment");
  const [plan, setPlan] = useState<Prepared | null>(null);
  const [approved, setApproved] = useState(false);
  const [busy, setBusy] = useState("");
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const taskData = useOdooTasks();
  const { refreshTasks, tasksUnavailable } = taskData;
  const scanSources = async () => {
    setBusy("prepare");
    setError("");
    try {
      await api("/api/sources/subscriptions", {
        method: "POST",
        body: JSON.stringify({ source_type: "odoo20.purchase_order", interval_seconds: 60 }),
      });
      const result = await api<{ scanned: { events: number; tickets: number }[] }>("/api/sources/scan", { method: "POST" });
      const events = result.scanned.reduce((total, row) => total + row.events, 0);
      setStatus(t("odoo20.scanned", { count: events }));
      refreshTasks();
    } catch {
      setError(t("odoo20.failed"));
    } finally {
      setBusy("");
    }
  };
  useEffect(() => { if (deployment !== "review") refreshTasks(); }, [deployment]);
  useEffect(() => {
    if (deployment === "review" || !initialPlanId) return;
    void api<Prepared>(`/api/odoo20/plans/${initialPlanId}`)
      .then((value) => { setPlan(value); setOrderId(String(value.order?.name ?? "")); })
      .catch(() => setError(t("odoo20.failed")));
  }, [deployment, initialPlanId, t]);
  // Approval queues a durable execution effect; the supervisor advances it.  The
  // page polls the same matter instead of asking the person to press "apply".
  useEffect(() => {
    if (deployment === "review" || !approved || !plan) return;
    const timer = setInterval(() => {
      void api<PlanTask[]>("/api/odoo20/tasks").then((rows) => {
        const row = rows.find((item) => item.plan_id === plan.plan_id);
        if (!row) return;
        if (row.state === "completed") {
          setStatus(t("odoo20.verified"));
          setPlan(null);
          setApproved(false);
        } else if (row.state === "verifying" && plan.facts?.replacement_goal) {
          setStatus(t(plan.facts.replacement_goal === "receipt"
            ? "odoo20.verifyingReceipt" : "odoo20.verifyingCommitment"));
        } else if (row.state === "blocked" || row.state === "failed") {
          setStatus(t("odoo20.executionNeedsAction"));
        }
      }).catch(() => undefined);
    }, 2500);
    return () => clearInterval(timer);
  }, [approved, plan, t, deployment]);
  // The public review surface remains read-only even when an API exposes plans.
  if (deployment === "review") return null;
  const prepare = async () => {
    let id = Number(orderId);
    if (!Number.isInteger(id) || id <= 0) {
      try {
        const needle = orderId.trim();
        const data = await api<{ records: Array<{ id: number; name: string }> }>(
          `/api/odoo20/business-data?kind=purchase_order&limit=50&q=${encodeURIComponent(needle)}`);
        const matches = data.records;
        if (matches.length !== 1) {
          setError(t(matches.length > 1 ? "odoo20.orderAmbiguous" : "odoo20.orderMissing"));
          return;
        }
        id = Number(matches[0].id);
      } catch { setError(t("odoo20.failed")); return; }
    }
    if (!Number.isInteger(id) || id <= 0 || reason.trim().length < 2) return;
    setBusy("prepare"); setError(""); setPlan(null); setApproved(false); setStatus("");
    try {
      setPlan(await api<Prepared>("/api/odoo20/plans", {
        method: "POST",
        body: JSON.stringify({ purchase_order_id: id, reason: reason.trim(), replacement_goal: replacementGoal }),
      }));
      refreshTasks();
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : t("odoo20.failed"));
    } finally { setBusy(""); }
  };
  const approve = async () => {
    if (!plan) return;
    setBusy("approve"); setError("");
    try {
      await api(`/api/odoo20/plans/${plan.plan_id}/approve`, {
        method: "POST", body: JSON.stringify({ comment: reason.trim() }),
      });
      setApproved(true);
      setStatus(t("odoo20.approved"));
      refreshTasks();
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : t("odoo20.failed"));
    } finally { setBusy(""); }
  };
  const revoke = async () => {
    if (!plan) return;
    setBusy("revoke"); setError("");
    try {
      await api(`/api/odoo20/plans/${plan.plan_id}/revoke`, {
        method: "POST", body: JSON.stringify({ reason: reason.trim() }),
      });
      setApproved(false);
      setStatus(t("odoo20.revoked"));
      refreshTasks();
    } catch (failure) {
      setError(failure instanceof ApiError ? failure.message : t("odoo20.failed"));
    } finally { setBusy(""); }
  };
  const plannedLines = (plan?.actions ?? []).flatMap((action) => {
    const lines = (action.params as { lines?: Array<{ product_qty?: number; price_unit?: number }> } | undefined)?.lines;
    return Array.isArray(lines) ? lines : [];
  });
  const plannedTotal = plannedLines.reduce((total, line) =>
    total + Number(line.product_qty ?? 0) * Number(line.price_unit ?? 0), 0);
  const plannedCurrency = plan?.actions?.find((action) => action.currency)?.currency ?? "";
  return <section className="odoo20-panel" data-odoo20-plan>
    <div className="odoo20-fields">
      <input aria-label={t("odoo20.purchaseOrder")} placeholder={t("odoo20.purchaseOrder")} value={orderId} onChange={event => setOrderId(event.currentTarget.value)} />
      <input aria-label={t("odoo20.reason")} placeholder={t("odoo20.reason")} value={reason} maxLength={1000} onChange={event => setReason(event.currentTarget.value)} />
      <SelectMenu ariaLabel={t("odoo20.replacementGoal")} value={replacementGoal}
        options={[{ value: "commitment", label: t("odoo20.commitmentGoal") },
          { value: "receipt", label: t("odoo20.receiptGoal") }]}
        onChange={setReplacementGoal} disabled={!!busy} />
      <button type="button" className="secondary" disabled={busy !== "" || !orderId || reason.trim().length < 2} onClick={() => void prepare()}>{t("odoo20.prepare")}</button>
      <button type="button" className="secondary" disabled={busy !== ""} onClick={() => void scanSources()}>{t("odoo20.scanSources")}</button>
    </div>
    {plan && <div className="odoo20-summary" data-odoo20-summary>
      <strong>{plan.order.name} · {plan.order.state}</strong>
      {(plan.facts?.replacement_goal === "commitment" || plan.facts?.replacement_goal === "receipt") &&
        <span>{t("odoo20.replacementGoal")} · {t(plan.facts.replacement_goal === "receipt"
          ? "odoo20.receiptGoal" : "odoo20.commitmentGoal")}</span>}
      <span>{t("odoo20.changeSummary", { count: String(plan.action_count ?? 0) })}</span>
      {plan.actions?.length ? <ul>{plan.actions.slice(0, 6).map((action, index) =>
        <li key={`action-${index}`}>{String(action.type ?? "")} {action.quantity !== undefined ? `· ${action.quantity} ${action.unit ?? ""}` : ""}</li>)}</ul> : null}
      {plan.lines?.length ? <ul>{plan.lines.slice(0, 4).map((line, index) =>
        <li key={`line-${line.product_id?.[0] ?? index}`}>{Array.isArray(line.product_id) ? line.product_id[1] : t("odoo20.item")} · {line.product_qty ?? 0}{line.price_unit !== undefined ? ` · ${line.price_unit}` : ""}{line.date_planned ? ` · ${line.date_planned}` : ""}</li>)}</ul> : null}
      {plannedLines.length ? <span>{t("odoo20.plannedAmount", { currency: plannedCurrency, amount: plannedTotal.toFixed(2) })}</span> : null}
      {plan.order.amount_total !== undefined ? <span>{t("odoo20.originalAmount", { amount: String(plan.order.amount_total) })}</span> : null}
      {plan.order.date_planned ? <span>{t("odoo20.orderDate", { date: plan.order.date_planned })}</span> : null}
    </div>}
    {plan && <div className="odoo20-actions">
      {!approved && <span>{t("odoo20.awaitingApproval")}</span>}
      {!approved && <button type="button" className="primary" disabled={busy !== ""} onClick={() => void approve()}>{t("odoo20.approveAndExecute")}</button>}
      {approved && <span data-execution-pending="true">{t("odoo20.executing")}</span>}
      {approved && <button type="button" className="secondary" disabled={busy !== ""} onClick={() => void revoke()}>{t("odoo20.revokeApproval")}</button>}
    </div>}
    {tasksUnavailable && <p role="alert">{t("odoo20.tasksUnavailable")} <button type="button" className="secondary" onClick={refreshTasks}>{t("odoo20.retry")}</button></p>}
    {status && <p role="status">{status}</p>}
    {error && <p role="alert">{error}</p>}
    <OdooTaskList data={taskData} setError={setError} />
  </section>;
}
