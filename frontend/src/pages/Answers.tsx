import { ChatWindow } from "../components/Chat";
import "../command.css";
import "../chat.css";

/** "指令与回答" (ADR-143): the conversations with the agents on a page of their own, as tall as the window.
 * ADR-222: a chat window like Claude Code. The overview keeps the order box at the top; what it sends opens here. */
export default function AnswersPage() {
  return <div className="cc cc-answers-page" data-testid="answers-page"><ChatWindow /></div>;
}
