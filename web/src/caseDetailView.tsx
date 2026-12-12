import type { Translate } from "./i18n";
import type { CaseFile } from "./types";

export { stateLabel as executionStatusLabel } from "@forgeflow/workbench-ui/caseUi";

export function ReadbackState({ state }: { state?: string | null; t: Translate }) {
  return <span className="case-readback-state">{state ?? "—"}</span>;
}

export function CaseReview(_props: { caseFile: CaseFile; disabled: boolean; onUpdated: (next: CaseFile) => void }) {
  return null;
}
