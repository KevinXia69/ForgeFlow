import { caseLabel, referenceLine } from "@workbench/caseChatLabels";
import { useEffect, useMemo, useRef } from "react";
import { caseRoute, focusPageEntry, useWorkspace } from "@workbench/workspace";
import { ApiError, askProductCase, streamProductCase, cancelCaseTurn } from "./api";
import {
  ChatSurface,
  type ChatAnswerMeta,
  type ChatReply,
  type ChatResponder,
} from "./Assistant";
import { useI18n } from "@workbench/i18n";
import { localCaseAnswer, caseOutcomeLabel, phaseLabel, formatDateTime } from "./caseUi";
import { answerContextKind, caseAnswerContext, readAnswerContext, type AnswerContextNotice } from "./caseAnswerContext";
import type { CaseFile } from "@workbench/types";
import { isModelConfigComplete, loadModelConfig, supportsModelImages } from "./modelConfig";

type Props = {
  caseFile: CaseFile;
  mode: "live" | "fixture";
  onBack: () => void;
};

/**
 * Case-scoped chat as the main content surface. The first thing a reviewer
 * clicks should fill the screen, not open a narrow right rail.
 */
export function CaseChatView({ caseFile, mode, onBack }: Props) {
  const { t, lang } = useI18n();
  const { scope_id, deployment } = useWorkspace();
  const headingRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => { focusPageEntry(headingRef.current); }, [caseFile.case_id, lang]);
  // Only shorten this known case's prose references. Stored replies, Markdown
  // links, literal URLs, and structured evidence targets retain their full IDs.
  const displayAnswerText = useMemo(() => {
    const fullId = caseFile.case_id;
    const protectedOrId = new RegExp(String.raw`\[[^\]]*\]\([^)]*\)|<[^>]*>|(?:https?:\/\/|\/|#)[^\s<>]*|${fullId}`, "g");
    const label = caseLabel(lang);
    return (text: string) => text.replace(referenceLine, "").replace(protectedOrId, match => match === fullId ? label : match);
  }, [caseFile.case_id, lang]);

  const answerContextNotice = useMemo(() => (meta: ChatAnswerMeta | undefined): AnswerContextNotice => {
    const current = caseAnswerContext(caseFile);
    const kind = answerContextKind(meta?.caseContext, current);
    const recorded = readAnswerContext(meta?.caseContext);
    if (kind === "unknown" || !recorded) return { kind: "unknown", text: t("caseChat.answerUnknown") };
    const outcomes: Record<string, Parameters<typeof t>[0]> = {
      verified: "v9.verified", simulation_passed: "v9.simulatedPassed",
      execution_unknown: "v9.executionUnknown", verification_unknown: "v9.verificationUnknown",
      verification_failed: "v9.verificationFailed",
    };
    const state = recorded.selection_pending ? t("candidate.pendingTitle")
      : recorded.outcome && outcomes[recorded.outcome] ? t(outcomes[recorded.outcome]) : phaseLabel(recorded.state, t);
    return { kind, text: t(kind === "earlier" ? "caseChat.answerEarlier" : "caseChat.answerRecorded", {
      version: recorded.version ?? "—", state, at: formatDateTime(recorded.updated_at, lang),
      currentVersion: current.version ?? "—", currentState: caseOutcomeLabel(caseFile, t),
    }) };
  }, [caseFile, lang, t]);

  const responder = useMemo<ChatResponder>(
    () => async (question, history, trace, signal, conversation, turn, image) => {
      const local = localCaseAnswer(caseFile, question, t, mode === "fixture");
      if (mode !== "fixture") {
        const stored = loadModelConfig(scope_id, deployment);
        const model = isModelConfigComplete(stored) ? stored : undefined;
        if (image && model && !supportsModelImages(model)) throw new Error(t("settings.imageUnavailable"));
        if (turn?.resume && model) throw new ApiError("turn_unavailable", 410);
        try {
          let response;
          try {
            response = turn && trace ? await streamProductCase(caseFile.case_id, question, conversation ?? "default", trace, signal, turn, image, model, history) : await askProductCase(caseFile.case_id, question, conversation, signal, image, model, history);
          } catch (failure) {
            if (turn?.resume || signal?.aborted || !(failure instanceof ApiError && ([404, 405, 501].includes(failure.status) || failure.status === 503 && failure.message === "stream_unavailable"))) throw failure;
            response = await askProductCase(caseFile.case_id, question, conversation, signal, image, model, history);
          }
          const text =
            typeof response.answer === "string" ? response.answer.trim() : "";
          if (response.found !== false && text) {
            const citations = Array.isArray(response.citations)
              ? response.citations
                  .map((citation) => {
                    if (typeof citation === "string") return citation;
                    if (citation && typeof citation === "object") {
                      const label = citation.label ?? citation.field ?? t("caseChat.context");
                      const value =
                        citation.value === null || citation.value === undefined
                          ? ""
                          : String(citation.value);
                      return value ? `${label}: ${value}` : label;
                    }
                    return "";
                  })
                  .filter((citation) => citation.length > 0)
              : [];
            const reply: ChatReply = {
              text,
              meta: {
                mode: "case",
                caseContext: readAnswerContext(response.case_context) ?? undefined,
                citations: citations.length > 0 ? citations : local.citations,
                passages: [],
                evidenceRefs: response.evidence_refs,
              },
            };
            return reply;
          }
        } catch (failure) {
          if (model || signal?.aborted || turn?.resume) throw failure;
          // The deterministic case-field answer remains the safe fallback.
        }
      }
      return {
        text: local.text,
        meta: {
          mode: "case",
          caseContext: caseAnswerContext(caseFile),
          note: mode === "fixture" ? t("caseChat.demoBadge") : t("caseChat.localNote"),
          citations: local.citations,
          passages: [],
          evidenceRefs: [{ kind: "impact", id: caseFile.case_id, href: caseRoute(caseFile.case_id, "impact"),
            label: t(mode === "fixture" ? "scope.historicalEvidence" : "scope.relationshipEvidence") }],
        },
      };
    },
    [caseFile, mode, t, scope_id, deployment],
  );

  return (
    <div className="view case-chat-page"
      data-case-chat="true" data-case-chat-view="true">
      <header className="case-chat-page-head">
        <button className="case-chat-back" type="button" onClick={onBack}>
          ← {t("caseChat.back")}
        </button>
        <div className="case-chat-page-title">
          <h1 ref={headingRef} tabIndex={-1} data-case-chat-heading="true">{t("caseChat.title")}</h1>
          <div className="case-chat-page-context">
            <span>{caseFile.order.product}</span>
            <span>{t("scope.planningUnits", { units: caseFile.order.units })}</span>
            <span>{caseOutcomeLabel(caseFile, t)}</span>
            {mode === "fixture" ? <span className="case-chat-demo">{t("caseChat.demoBadge")}</span> : null}
          </div>
        </div>
      </header>

      <div className="case-chat-page-canvas">
        <ChatSurface
          responder={responder}
          displayAnswerText={displayAnswerText}
          answerContextNotice={answerContextNotice}
          historyContextWarning={t("caseChat.historyContextWarning")}
          cancelTurn={(conversation, turnId) => mode === "fixture" ? Promise.resolve() : cancelCaseTurn(caseFile.case_id, conversation, turnId)}
          storageScope={`${scope_id}:case:${caseFile.case_id}`}
          presets={[
            ...(mode === "fixture" ? [t("home.reviewerImpact")] : []),
            t("caseChat.presetImpact"),
            t("caseChat.presetPlan"),
            t("caseChat.presetExecution"),
          ]}
          emptyText={t("caseChat.empty")}
          composerPlaceholder={t("caseChat.placeholder")}
          composerAria={t("caseChat.title")}
          className="case-chat-surface case-chat-page-surface"
        />
      </div>
    </div>
  );
}
