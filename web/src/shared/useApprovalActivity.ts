import { useEffect, useMemo, useRef, useState } from "react";
import { buildCaseActivity } from "./caseUi";
import { type Translate } from "@workbench/i18n";
import type { ActivityState, CaseFile } from "@workbench/types";

type ProgressEvent = {
  phase?: string;
  status?: string;
  detail?: string;
};

function applyProgressEvent(
  previous: ActivityState,
  event: ProgressEvent,
): ActivityState {
  const phase = event.phase;
  const status = event.status;
  if (!phase || !status) return previous;
  const stepId =
    phase === "approval"
      ? "freeze"
      : phase === "apply"
        ? "apply"
        : phase === "readback"
          ? "readback"
          : phase === "verify"
            ? "verify"
            : null;
  if (!stepId) return previous;
  const normalized =
    status === "done" || status === "failed" || status === "active"
      ? status
      : "active";
  return {
    ...previous,
    steps: previous.steps.map((step) =>
      step.id === stepId
        ? {
            ...step,
            status: normalized,
            detail:
              event.detail && normalized === "failed"
                ? event.detail
                : step.detail,
          }
        : step,
    ),
  };
}

export function useApprovalActivity(caseFile: CaseFile, approving: boolean, scopeId: string, t: Translate) {
  const [activity, setActivity] = useState<ActivityState | null>(null);
  const [streamProgressSeen, setStreamProgressSeen] = useState(false);
  const approvalStream = useRef<EventSource | null>(null);
  useEffect(() => () => { approvalStream.current?.close(); }, []);

  const derivedActivity = useMemo(
    () => buildCaseActivity(caseFile, t),
    [caseFile, t],
  );
  const approvalInFlight = !caseFile.execution && ["awaiting_approval", "executing"].includes(caseFile.state);
  const shownActivity = approving && approvalInFlight &&
    (caseFile.state === "awaiting_approval" || streamProgressSeen) ? activity ?? derivedActivity : derivedActivity;

  function start() {
    setStreamProgressSeen(false);
    const startedAt = Date.now();
    setActivity({
      active: true,
      startedAt,
      hideDuration: true,
      title: t("case.activityTitle"),
      tone: "verify",
      steps: [
        { id: "freeze", kind: "approval", label: t("case.activityApproval"), status: "active" },
        { id: "apply", kind: "executor", label: t("case.activityApply"), status: "pending" },
        { id: "readback", kind: "readback", label: t("case.activityReadback"), status: "pending" },
        { id: "verify", kind: "verify", label: t("case.activityVerify"), status: "pending" },
      ],
    });
    let progressSource: EventSource | null = null;
    if (typeof EventSource !== "undefined") {
      progressSource = new EventSource(
        `/api/product/cases/${encodeURIComponent(caseFile.case_id)}/events?workspace_scope=${encodeURIComponent(scopeId)}`,
      );
      approvalStream.current = progressSource;
      progressSource.onmessage = (event) => {
        try {
          const parsed = JSON.parse(event.data) as ProgressEvent;
          if (parsed.phase && ["approval", "apply", "readback", "verify"].includes(parsed.phase) && parsed.status) setStreamProgressSeen(true);
          setActivity((previous) =>
            previous ? applyProgressEvent(previous, parsed) : previous,
          );
        } catch {
          // Progress is an enhancement; a malformed frame must not break approval.
        }
      };
      progressSource.onerror = () => {
        setStreamProgressSeen(false);
        progressSource?.close();
        approvalStream.current = null;
        progressSource = null;
      };
    }
    return () => {
      progressSource?.close();
      approvalStream.current = null;
    };
  }

  function markFailed() {
    setActivity((previous) =>
      previous
        ? {
            ...previous,
            active: false,
            finishedAt: Date.now(),
            steps: previous.steps.map((step) =>
              step.status === "active"
                ? { ...step, status: "failed" as const, detail: t("case.activityFailed") }
                : step,
            ),
          }
        : previous,
    );
  }

  return {
    shownActivity,
    start,
    markFailed,
    complete(updated: CaseFile) { setActivity(buildCaseActivity(updated, t)); },
    discard() { setActivity(null); },
  };
}
