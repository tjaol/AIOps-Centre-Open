const TOKEN_KEY = "aiops.token";

export function getToken(): string {
  try { return localStorage.getItem(TOKEN_KEY) ?? ""; } catch { return ""; }
}
export function setToken(token: string): void {
  try { localStorage.setItem(TOKEN_KEY, token); } catch { /* private mode */ }
}
export function clearToken(): void {
  try { localStorage.removeItem(TOKEN_KEY); } catch { /* ignore */ }
}

export class ApiError extends Error {
  constructor(public status: number, message: string, public code?: string) { super(message); }
}

function newKey(): string {
  try { return crypto.randomUUID(); } catch { return `${Date.now()}-${Math.random().toString(36).slice(2)}`; }
}

export async function api<T>(path: string, init: RequestInit & { json?: unknown } = {}): Promise<T> {
  const headers: Record<string, string> = { Authorization: `Bearer ${getToken()}` };
  let body = init.body;
  if (init.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(init.json);
  }
  const method = (init.method ?? "GET").toUpperCase();
  // Every change carries an Idempotency-Key (ADR-029), so the one automatic retry after a dropped
  // connection can never run the same action twice.
  if (method !== "GET") headers["Idempotency-Key"] = newKey();
  const send = () => fetch(`/api/v1${path}`, { ...init, body, headers: { ...headers, ...(init.headers as object) } });
  let res: Response;
  try {
    res = await send();
  } catch (e) {
    if (method === "GET" || !headers["Idempotency-Key"]) throw e;
    await new Promise((r) => setTimeout(r, 1000));
    res = await send();
  }
  if (!res.ok) {
    let detail = res.statusText;
    let code: string | undefined;
    try {
      const data = await res.json();
      detail = typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
      code = data.code;
    } catch { /* not json */ }
    if (res.status === 401) window.dispatchEvent(new Event("aiops:unauthorized"));
    throw new ApiError(res.status, detail, code);
  }
  // 204 and other empty bodies (logout, change password) are a success with nothing to parse.
  if (res.status === 204 || res.headers.get("content-length") === "0") return undefined as T;
  return (await res.json()) as T;
}

export const post = <T>(path: string, json: unknown = {}) => api<T>(path, { method: "POST", json });
export const patch = <T>(path: string, json: unknown) => api<T>(path, { method: "PATCH", json });
export const del = <T = void>(path: string) => api<T>(path, { method: "DELETE" });

export function wsUrl(path: string): string {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${window.location.host}/api/v1${path}`;
}

/** Save a server file (sent with the token) or in-page text as a download in the browser. */
export async function download(name: string, source: { path: string } | { text: string; type?: string }): Promise<void> {
  let blob: Blob;
  if ("path" in source) {
    const res = await fetch(`/api/v1${source.path}`, { headers: { Authorization: `Bearer ${getToken()}` } });
    if (!res.ok) {
      if (res.status === 401) window.dispatchEvent(new Event("aiops:unauthorized"));
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch { /* not json */ }
      throw new ApiError(res.status, String(detail));
    }
    blob = await res.blob();
  } else {
    blob = new Blob([source.text], { type: source.type ?? "text/plain;charset=utf-8" });
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
