import { createElement } from "react";
import type { MessageInstance } from "antd/es/message/interface";

/** ADR-259: every pop-up on the page looks and works the same: a click anywhere on it opens what it is about, and
 * "去看 ›" says so. */
export function noteToast(message: MessageInstance, n: { key: string; type: "warning" | "success" | "info"; text: string; go: string; testId: string; open: () => void }) {
  message.open({
    key: n.key, type: n.type, duration: 10, className: "note-toast", onClick: () => { message.destroy(n.key); n.open(); },
    content: createElement("span", { "data-testid": n.testId }, n.text, createElement("b", { className: "note-go" }, `${n.go} ›`)),
  });
}
