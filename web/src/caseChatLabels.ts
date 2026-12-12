import type { Lang } from "./i18n";

export const referenceLine = /(?:^|\n)(?:Reference|Case)\s*[:].*(?:\n|$)/gi;

export function caseLabel(_lang: Lang) {
  return "this case";
}
