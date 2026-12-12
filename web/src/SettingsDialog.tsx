import type { ReactNode } from "react";
import { SettingsDialogContent, type SettingsDialogProps } from "@forgeflow/workbench-ui/SettingsDialogContent";
import { useI18n } from "./i18n";

export function SettingsDialog(props: SettingsDialogProps) {
  const { t } = useI18n();

  function renderSections(general: ReactNode, model: ReactNode) {
    return (
      <div className="settings-shell settings-shell-single">
        <div className="settings-content">
          <div id="settings-panel-model">
            <section className="settings-section" aria-labelledby="settings-model-heading">
              <h3 id="settings-model-heading">{t("settings.modelSection")}</h3>
              {general}
              {model}
            </section>
          </div>
        </div>
      </div>
    );
  }

  return <SettingsDialogContent {...props} renderSections={renderSections}
    platformTag={t("settings.platformTag")}
    scopeLabels={{ project: "project", engineering: "engineering" }} />;
}
