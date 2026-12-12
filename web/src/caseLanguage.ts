import type { MessageKey } from "./i18n";

export const approvalCopy: Partial<Record<"missingChecks" | "missingBinding", MessageKey>> = {};

export function classifyCaseQuestion(question: string) {
  const q = question.toLowerCase();
  const executionIntent = /execut|odoo|verif|score|write|readback|receipt|approv/.test(q);
  const planIntent = /plan|proposal|changes|cancel|create|new|buy|margin|budget|policy|spend|purchase|cost/.test(q);
  const riskIntent = /risk|impact|due|late|order|unit|why|delivery/.test(q);
  const readinessIntent = /order readiness|ready date|date buffer|per-order/.test(q);
  const comparisonIntent = /compar|candidate|alternative|option|selection|cheaper/.test(q);
  const headroomIntent = /headroom|slack|risk/.test(q);
  const choiceIntent = /selection reason|approval comment/.test(q)
    || (/why|reason/.test(q) && /choose|chosen|selected|candidate|selection/.test(q));
  const budgetIntent = /budget/.test(q);
  const actionIntent = /changes|changed|cancel|create/.test(q);
  const budgetOnly = budgetIntent && !comparisonIntent && !choiceIntent && !actionIntent && !executionIntent
    && !/plan|proposal|policy|spend|cost|margin|price|purchase|date|ready|delivery|capacity|risk/.test(q);
  return { executionIntent, planIntent, riskIntent, readinessIntent, comparisonIntent,
           headroomIntent, choiceIntent, budgetIntent, actionIntent, budgetOnly };
}
