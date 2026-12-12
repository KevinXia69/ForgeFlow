import {
  checkCounts,
  checkDisplayName,
  missingRequiredChecks,
  budgetAggregateNote,
  policyCheckValue,
  effectiveChecks,
} from "./caseUi";
import { useI18n } from "@workbench/i18n";

export function PolicyChecks({
  checks,
  derived,
  unknownChecks = [],
}: {
  checks: ReturnType<typeof effectiveChecks>["checks"];
  derived: boolean;
  unknownChecks?: string[];
}) {
  const { t } = useI18n();
  const missing = missingRequiredChecks(unknownChecks, checks);
  if (checks.length === 0 && missing.length === 0) return null;
  const counts = checkCounts(checks);
  const budgetNote = budgetAggregateNote(checks, t);
  return (
    <section className="decision-block" data-policy-checks="true">
      <div className="decision-block-head">
        <h3>{t("decision.checksTitle")}</h3>
        {derived ? (
          <span className="decision-badge is-planned">
            {t("decision.checkStatusPlanned")}
          </span>
        ) : (
          <span className="decision-counts" data-check-counts={missing.length ? "with-missing" : "plain"}>
            {missing.length
              ? t("v13.checkCountsWithMissing", {
                pass: counts.pass,
                warn: counts.warn,
                block: counts.block,
                notRecorded: missing.length,
              })
              : t("decision.checkCounts", {
                pass: counts.pass,
                warn: counts.warn,
                block: counts.block,
              })}
          </span>
        )}
      </div>
      {missing.length > 0 ? (
        <>
          <p className="decision-note is-attention" data-check-missing-note="true">
            {t(missing.length === 1 ? "v13.checkMissingNoteOne" : "v13.checkMissingNote", {
              count: missing.length,
              names: missing.map((code) => checkDisplayName(code, t)).join(t("v13.checkNameSeparator")),
            })}
          </p>
          <p className="decision-note" data-legacy-plan="true">{t("v13.legacyPlanNotice")}</p>
        </>
      ) : null}
      {budgetNote && <p className="decision-note" data-budget-check-note="true">{budgetNote}</p>}
      <ul className="policy-check-list">
        {checks.map((check) => {
          const rawStatus = check.status;
          const status =
            rawStatus === "pass" ||
            rawStatus === "warn" ||
            rawStatus === "block" ||
            rawStatus === "planned"
              ? rawStatus
              : "unknown";
          const statusLabel = derived
            ? t("decision.checkStatusPlanned")
            : status === "planned"
              ? t("decision.checkStatusPlanned")
              : status === "unknown"
                ? t("decision.checkStatusUnknown")
                : status === "pass"
                  ? t("decision.checkStatusPass")
                  : status === "warn"
                    ? t("decision.checkStatusWarn")
                    : t("decision.checkStatusBlock");
          return (
            <li
              key={check.code}
              className={`policy-check is-${status}`}
              data-check-code={check.code}
              data-check-status={status}
              data-budget-basis={check.budgetBasis}
            >
              <span className="policy-check-status">{statusLabel}</span>
              <span className="policy-check-label">
                {check.label}
                {check.unknownCode ? (
                  <span className="policy-check-code" data-check-untranslated={check.unknownCode} title={t("v13.unknownCheckTitle")}>
                    ({check.unknownCode})
                  </span>
                ) : null}
              </span>
              <span
                className="policy-check-value"
                title={check.technical ? t("v13.policyHashTitle", { hash: check.technical }) : undefined}
                data-check-technical={check.technical}
              >
                {policyCheckValue(check, t)}
              </span>
              <span className="policy-check-source">
                {check.source || t("case.checkSourcePlan")}
              </span>
            </li>
          );
        })}
        {missing.map((code) => (
          <li
            key={`missing-${code}`}
            className="policy-check is-not-recorded"
            data-check-code={code}
            data-check-status="not_recorded"
            data-check-missing="true"
          >
            <span className="policy-check-status">{t("v13.checkStatusNotRecorded")}</span>
            <span className="policy-check-label">{checkDisplayName(code, t)}</span>
            <span className="policy-check-value">{t("v13.checkMissingValue")}</span>
            <span className="policy-check-source">{t("v13.checkMissingSource")}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
