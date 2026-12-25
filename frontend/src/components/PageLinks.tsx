import type { ConversationMessage } from "../api/types";
import { useI18n } from "../locales/i18n";
import { FileChip, type Upload } from "./ChatParts";
import "../chat.css";
import "./pageLinks.css";

/** ADR-231: the web pages the owner sent along from the browser extension, under their words. */
export function PageLinks({ m }: { m: Pick<ConversationMessage, "data"> }) {
  const { t } = useI18n();
  const pages = (Array.isArray(m.data?.pages) ? m.data.pages : []) as { url: string; title: string; selection?: string; caption_chars?: number; images?: (Upload & { alt?: string })[] }[];
  if (pages.length === 0) return null;
  return (
    <div className="pg-links" data-testid="page-links">
      {pages.map((p, i) => (
        <div key={i} className="pg-link">
          {p.url ? <a href={p.url} target="_blank" rel="noreferrer">🔗 {p.title}</a> : <span>{p.title}</span>}
          {p.caption_chars ? <span className="pg-said">{t("page.captions").replace("{n}", p.caption_chars.toLocaleString())}</span> : null}
          {p.images?.length ? <div className="pg-images">{p.images.map((u) => <FileChip key={u.token} u={{ ...u, name: u.alt || u.name }} />)}</div> : null}
          {p.selection ? <div className="pg-sel" title={p.selection}>{t("page.selected").replace("{s}", () => p.selection!)}</div> : null}
        </div>
      ))}
    </div>
  );
}
