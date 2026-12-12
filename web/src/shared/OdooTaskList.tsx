import { useState } from "react";
import { api } from "./api";
import { useI18n } from "@workbench/i18n";
import { attentionNeedKey, taskStateKey, taskStateTone } from "@workbench/taskState";

export type PlanTask = {
  plan_id: number; ticket_id?: string; goal: string; attention: string;
  attention_id?: string; need: string; blocking?: boolean; state: string;
  user_state?: string;
};
type FailureTask = { ticket_id: string; goal: string; question: string; attention_id?: string; need?: string };
type Rule = { name: string; version: number; source_ref: string | null };
type TaskInfo = { task_id: string; goal: string; state: string; user_state?: string; spent_tokens?: number; spent_effects?: number };
type AttentionInfo = { attention_id: string; ticket_id: string; need: string; question: string;
  goal: string; blocking?: boolean; plan_id?: number | null };

export function useOdooTasks() {
  const [tasks, setTasks] = useState<PlanTask[]>([]);
  const [tasksLoaded, setTasksLoaded] = useState(false);
  const [failures, setFailures] = useState<FailureTask[]>([]);
  const [rules, setRules] = useState<Rule[]>([]);
  const [openTasks, setOpenTasks] = useState<TaskInfo[]>([]);
  const [attentions, setAttentions] = useState<AttentionInfo[]>([]);
  const [tasksUnavailable, setTasksUnavailable] = useState(false);
  const [attentionDrafts, setAttentionDrafts] = useState<Record<string, string>>({});
  // One row per matter: a plan task and the same task in the queue are the same
  // thing, and showing both made the layout repeat itself.
  const matters = (() => {
    const seen = new Set<string>();
    const rows: { key: string; goal: string; state: string; user_state?: string;
                  need: string; attentionOpen: boolean }[] = [];
    for (const task of tasks) {
      const key = task.ticket_id ?? `plan:${task.plan_id}`;
      if (seen.has(key)) continue;
      seen.add(key);
      rows.push({ key, goal: task.goal, state: task.state, user_state: task.user_state,
                  need: task.need, attentionOpen: task.attention === "open" });
    }
    for (const task of openTasks) {
      if (seen.has(task.task_id)) continue;
      seen.add(task.task_id);
      rows.push({ key: task.task_id, goal: task.goal, state: task.state,
                  user_state: task.user_state, need: "fact", attentionOpen: false });
    }
    return rows.slice(0, 10);
  })();
  const refreshTasks = () => {
    setTasksUnavailable(false);
    void api<PlanTask[]>("/api/odoo20/tasks").then((rows) => {
      setTasks(rows); setTasksLoaded(true);
    }).catch(() => {
      setTasks([]); setTasksLoaded(false); setTasksUnavailable(true);
    });
    void api<FailureTask[]>("/api/tasks/failures").then(setFailures).catch(() => {
      setFailures([]); setTasksUnavailable(true);
    });
    void api<Rule[]>("/api/rules").then(setRules).catch(() => {
      setRules([]); setTasksUnavailable(true);
    });
    void api<TaskInfo[]>("/api/tasks").then(setOpenTasks).catch(() => {
      setOpenTasks([]); setTasksUnavailable(true);
    });
    void api<AttentionInfo[]>("/api/tasks/attentions").then(setAttentions).catch(() => {
      setAttentions([]); setTasksUnavailable(true);
    });
  };
  return { tasks, setTasks, tasksLoaded, setTasksLoaded, tasksUnavailable, refreshTasks,
    failures, attentions, rules, matters, attentionDrafts, setAttentionDrafts };
}

type Props = {
  data: ReturnType<typeof useOdooTasks>;
  setError: (message: string) => void;
  hideClosedCancel?: boolean;
};

export function OdooTaskList({ data, setError, hideClosedCancel = false }: Props) {
  const { t } = useI18n();
  const { failures, attentions, rules, matters, attentionDrafts, setAttentionDrafts, refreshTasks } = data;
  return <>
    {(failures.length > 0 || attentions.length > 0) && <div className="odoo20-tasks" data-needs-person="true">
      <ul>
        {failures.map(task => <li key={`f:${task.ticket_id}`}>
          <span>{task.goal}<small>{t(attentionNeedKey(task.need))}</small></span>
          <button type="button" className="secondary" onClick={() => void api(`/api/tasks/${task.ticket_id}/retry`, { method: "POST" }).then(refreshTasks).catch(() => setError(t("odoo20.failed")))}>{t("odoo20.retry")}</button>
        </li>)}
        {attentions.map(item => <li key={`a:${item.attention_id}`} data-attention-need={item.need}>
          <span>{item.goal}<small>{t(attentionNeedKey(item.need))} · {item.question}</small></span>
          {item.need === "fact" ? <div className="odoo20-fact-answer">
            <input aria-label={t("odoo20.provideInfo")} value={attentionDrafts[item.attention_id] ?? ""}
              onChange={(event) => setAttentionDrafts((values) => ({ ...values, [item.attention_id]: event.currentTarget.value }))} />
            <button type="button" className="secondary" disabled={!attentionDrafts[item.attention_id]?.trim()}
              onClick={() => void api(`/api/tasks/attentions/${item.attention_id}/answer`, { method: "POST", body: JSON.stringify({ text: attentionDrafts[item.attention_id].trim() }) }).then(refreshTasks).catch(() => setError(t("odoo20.failed")))}>{t("odoo20.provideInfo")}</button>
          </div> : item.need === "rule" ? <button type="button" className="secondary"
            onClick={() => void api(`/api/tasks/attentions/${item.attention_id}/answer`, { method: "POST", body: JSON.stringify({ confirmed: true }) }).then(refreshTasks).catch(() => setError(t("odoo20.failed")))}>{t("odoo20.confirmRule")}</button>
            : item.need === "result_unknown" && item.plan_id ? <button type="button" className="secondary"
              onClick={() => void api(`/api/odoo20/plans/${item.plan_id}/reconcile`, { method: "POST", body: JSON.stringify({ attention_id: item.attention_id }) }).then(refreshTasks).catch(() => setError(t("odoo20.failed")))}>{t("odoo20.reconcileAgain")}</button>
            : <span className="task-need">{t(item.need === "approval" ? "odoo20.viewApproval" : "odoo20.reconcileResult")}</span>}
        </li>)}
      </ul>
    </div>}
    {matters.length > 0 && <div className="odoo20-tasks" data-matters="true">
      <ul>{matters.map(item => <li key={item.key}>
        <span>{item.goal}</span>
        <span data-user-state={item.user_state ?? item.state} className={`task-state task-state-${taskStateTone(item.user_state ?? item.state)}`}>{t(taskStateKey(item.user_state ?? item.state))}</span>
        {item.attentionOpen && <span className="task-need">{t(attentionNeedKey(item.need))}</span>}
        {item.user_state !== "completed" && (!hideClosedCancel || !["completed", "cancelled", "closed"].includes(item.state)) && <button type="button" className="secondary"
          title={t("odoo20.cancelInvestigationHint")}
          aria-label={t("odoo20.cancelInvestigation")}
          onClick={() => void api(`/api/tasks/${item.key}/cancel`, { method: "POST" }).then(refreshTasks).catch(() => setError(t("odoo20.failed")))}>{t("odoo20.cancelInvestigation")}</button>}
      </li>)}</ul>
    </div>}
    {rules.length > 0 && <div className="odoo20-tasks">
      <h3>{t("odoo20.rules")}</h3>
      <ul>{rules.slice(0, 6).map(rule => <li key={`${rule.name}:${rule.version}`}>
        <span>{rule.name}</span><span>v{rule.version}</span>
      </li>)}</ul>
    </div>}
  </>;
}
