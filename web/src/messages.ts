import { english } from "../../web/src/shared/english.ts";

export type MessageKey = keyof typeof english;
export const MESSAGES = { en: english };
