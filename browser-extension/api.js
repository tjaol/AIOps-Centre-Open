// The platform's API, as the extension may use it (/api/v1/ext, backend/app/api/extension.py).

import { t } from "./i18n.js";

export class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

export const store = {
  get: async (key) => (await chrome.storage.local.get(key))[key],
  set: (values) => chrome.storage.local.set(values),
};

/** "127.0.0.1:8080/answers" -> "http://127.0.0.1:8080"; null when it is no address. */
export function origin(text) {
  const address = String(text || "").trim();
  if (!address) return null;
  const local = /^(localhost|127\.|\[?::1)/.test(address);
  try {
    const u = new URL(/^https?:\/\//i.test(address) ? address : `${local ? "http" : "https"}://${address}`);
    return u.hostname ? u.origin : null;
  } catch { return null; }
}

const seconds = (s) => (AbortSignal.timeout ? AbortSignal.timeout(s * 1000) : undefined);

export async function call(base, path, { method = "GET", body, token, key, wait = 30, blob = false } = {}) {
  let res;
  try {
    res = await fetch(`${base}/api/v1${path}`, {
      method, signal: seconds(wait), credentials: "omit", cache: "no-store",
      headers: {
        ...(body !== undefined && !(body instanceof FormData) ? { "Content-Type": "application/json" } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        // pressed twice, or sent again after a lost answer: the platform does it once
        ...(key ? { "Idempotency-Key": key } : {}),
      },
      body: body === undefined || body instanceof FormData ? body : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(t("连不上平台。电脑上的 AI Ops Centre 开着吗？"), 0);
  }
  if (res.status === 204) return null;
  if (blob && res.ok) return res.blob();
  const type = res.headers.get("content-type") || "";
  const data = type.includes("json") ? await res.json().catch(() => null) : null;
  if (res.ok && data !== null) return data;
  if (res.ok || (res.status === 404 && data?.detail === "Not Found") || res.status === 405) {
    throw new ApiError(t("平台还是旧版本，没有插件接口：先在电脑上更新并双击「安全重建.cmd」。"), 426);
  }
  if (res.status === 502 || res.status === 503) throw new ApiError(t("平台正在启动，稍等一会儿再试。"), 0);
  const detail = typeof data?.detail === "string" ? data.detail : t("平台回了错误 {status}", { status: res.status });
  throw new ApiError(detail, res.status);
}
