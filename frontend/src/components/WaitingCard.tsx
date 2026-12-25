import { useMutation, useQueryClient } from "@tanstack/react-query";
import { App } from "antd";
import { Link } from "react-router-dom";
import { post } from "../api/client";
import type { ConversationMessage } from "../api/types";
import { hhmm } from "../features/time";
import { waitTitle, type WaitingItem } from "../features/useWaiting";
import { useI18n } from "../locales/i18n";
import { PermissionCard } from "./ChatWork";
import "../command.css";
import "../chat.css";
import "../chatCards.css";

/** ADR-225: one agent stopped until the owner says yes or no, decided right here. A chat step shows the same
 * card as in its conversation; a terminal command shows the command and why it is asked about. */
export function WaitingCard({ item }: { item: WaitingItem }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const decide = useMutation({
    mutationFn: (allow: boolean) => post(`/terminals/${item.terminal_id}/steps/${item.message_id}/${allow ? "allow" : "deny"}`),
    onSettled: () => { void qc.invalidateQueries({ queryKey: ["waiting"] }); void qc.invalidateQueries({ queryKey: [`terminal-${item.terminal_id}`] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const chat = item.kind === "chat";
  const card = item.kind === "align" || item.kind === "relay";   // ADR-265, ADR-267: a picture to look at, in the chat
  return (
    <article className="cc-wait" data-testid={`waiting-${item.key}`} data-kind={item.kind}>
      <div className="cc-wait-h">
        <span className="cc-chip">{t(waitTitle(item.kind))}</span>
        <Link to={item.url} title={t(chat || card ? "wait.openChat" : "wait.openTerm")}>{item.title} ›</Link>
        {item.until && <small>{t(card ? "wait.untilAuto" : "wait.until").replace("{time}", hhmm(item.until))}</small>}
      </div>
      {card ? <div className="chat-perm-acts"><Link className="chat-send" to={item.url} data-testid="waiting-look">{t(item.kind === "align" ? "wait.look" : "wait.decide")}</Link>
          {item.reason && item.kind === "relay" ? <span className="cc-s">{item.reason}</span> : null}</div>
        : chat ? <PermissionCard conv={{ id: item.conversation_id! }}
                m={{ id: item.message_id, status: "running", data: { live: { ask: item.ask } } } as unknown as ConversationMessage} />
        : <div className="chat-perm" role="alertdialog" aria-label={t("wait.terminal")}>
            <pre className="chat-perm-what">$ {item.command}</pre>
            {item.reason && <div className="chat-perm-warn">{item.reason}</div>}
            <div className="chat-perm-acts">
              <button type="button" className="chat-send" disabled={decide.isPending} onClick={() => decide.mutate(true)} data-testid="waiting-allow">{t("chat.perm.allow")}</button>
              <button type="button" className="chat-btn chat-perm-no" disabled={decide.isPending} onClick={() => decide.mutate(false)} data-testid="waiting-deny">{t("chat.perm.deny")}</button>
            </div>
          </div>}
    </article>
  );
}
