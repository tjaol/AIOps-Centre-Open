/** ADR-227: every time on the panel in one form, 24-hour, whatever the browser's locale ("12/21/2026, 8:44:52 PM"
 * stood next to "20:44"). The year only when it is not this year. */
type When = string | number | Date | null | undefined;
const two = (n: number) => String(n).padStart(2, "0");
const read = (v: When): Date | null => {
  if (v === null || v === undefined || v === "") return null;
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? null : d;
};

/** "20:44" */
export function hhmm(v: When): string {
  const d = read(v);
  return d ? `${two(d.getHours())}:${two(d.getMinutes())}` : "";
}
/** "20:44:52" */
export function hhmmss(v: When): string {
  const d = read(v);
  return d ? `${hhmm(d)}:${two(d.getSeconds())}` : "";
}
/** "12-21", or "2025-12-21" in another year */
export function day(v: When, now = new Date()): string {
  const d = read(v);
  if (!d) return "";
  const md = `${two(d.getMonth() + 1)}-${two(d.getDate())}`;
  return d.getFullYear() === now.getFullYear() ? md : `${d.getFullYear()}-${md}`;
}
/** "12-21 20:44" */
export function dayTime(v: When, now = new Date()): string {
  return read(v) ? `${day(v, now)} ${hhmm(v)}` : "";
}
