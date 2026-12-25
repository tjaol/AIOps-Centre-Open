import { useState, type ReactNode } from "react";

const KEY = "aiops.fold.";
const read = (id: string) => { try { return localStorage.getItem(KEY + id); } catch { return null; } };

/** ADR-230: on a phone the content sits behind one full-width row and opens with a tap (remembered per `id`).
 * On wider screens the row does not exist and the content is laid out as if this were not here (mobile.css),
 * so the desktop pages stay as they are. */
export function PhoneFold({ id, label, note, open: start = false, children, testId }: {
  id: string; label: ReactNode; note?: ReactNode; open?: boolean; children: ReactNode; testId?: string;
}) {
  const [open, setOpen] = useState(() => { const v = read(id); return v === null ? start : v === "1"; });
  const toggle = () => { setOpen(!open); try { localStorage.setItem(KEY + id, open ? "0" : "1"); } catch { /* private mode */ } };
  return (
    <div className={`pf ${open ? "open" : ""}`} data-testid={testId ?? `fold-${id}`}>
      <button type="button" className="pf-row" aria-expanded={open} onClick={toggle}>
        <span className="pf-label">{label}</span>{note != null && <span className="pf-note">{note}</span>}<i aria-hidden="true">›</i>
      </button>
      <div className="pf-body">{children}</div>
    </div>
  );
}
