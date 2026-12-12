import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  type ReactNode,
} from "react";
import { MESSAGES, type MessageKey } from "./messages";

export type { MessageKey } from "./messages";
export type Lang = "en";

export type Translate = (
  key: MessageKey,
  vars?: Record<string, string | number>,
) => string;

type I18nValue = {
  lang: Lang;
  t: Translate;
};

const I18nContext = createContext<I18nValue | null>(null);

export function LanguageProvider({ children }: { children: ReactNode }) {
  const t = useCallback<Translate>((key, vars) => {
    const template = MESSAGES.en[key] ?? key;
    if (!vars) return template;
    return template.replace(/\{(\w+)\}/g, (match, name: string) => {
      const value = vars[name];
      return value === undefined ? match : String(value);
    });
  }, []);

  useEffect(() => {
    document.documentElement.lang = "en-US";
  }, [t]);

  const value = useMemo<I18nValue>(() => ({ lang: "en", t }), [t]);

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nValue {
  const value = useContext(I18nContext);
  if (!value) {
    throw new Error("useI18n must be used inside LanguageProvider");
  }
  return value;
}
