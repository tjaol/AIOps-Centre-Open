import { createContext, useContext, useState, type ReactNode } from "react";
import { en } from "./en";
import { zh, type Dict } from "./zh";

export type Lang = "zh" | "en";
const dicts: Record<Lang, Dict> = { zh, en };

interface Ctx { lang: Lang; setLang: (l: Lang) => void; t: (key: keyof Dict) => string }
const I18nContext = createContext<Ctx>({ lang: "zh", setLang: () => {}, t: (k) => zh[k] });

function initialLang(): Lang {
  try {
    const saved = localStorage.getItem("aiops.lang");
    if (saved === "zh" || saved === "en") return saved;
  } catch { /* ignore */ }
  return "zh";
}

export function I18nProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<Lang>(initialLang);
  const setLang = (l: Lang) => {
    setLangState(l);
    try { localStorage.setItem("aiops.lang", l); } catch { /* ignore */ }
  };
  const t = (key: keyof Dict) => dicts[lang][key] ?? key;
  return <I18nContext.Provider value={{ lang, setLang, t }}>{children}</I18nContext.Provider>;
}

export const useI18n = () => useContext(I18nContext);
