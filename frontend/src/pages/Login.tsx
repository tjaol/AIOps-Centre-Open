import { useEffect, useState } from "react";
import { Alert, Button, Card, Input, Space, Typography, theme } from "antd";
import { setToken } from "../api/client";
import { useI18n } from "../locales/i18n";

/** Where the admin token is, for Windows (Notepad / Git Bash) and Mac (ADR-128). */
function TokenHelp() {
  const { t } = useI18n();
  const { token } = theme.useToken();
  const cmd = "./scripts/show-token.sh";
  return (
    <div data-testid="login-token-help" style={{ fontSize: 12, color: token.colorTextSecondary, lineHeight: 1.7 }}>
      <div>{t("login.tokenWhere")}</div>
      <div>{t("login.tokenWin")}</div>
      <div style={{ margin: "2px 0 4px" }}><Typography.Text code copyable={{ text: cmd }}>{cmd}</Typography.Text></div>
      <div>{t("login.tokenMac")}</div>
    </div>
  );
}

// Multi-user mode (ADR-039) adds a username / password form; the admin token always works too.
export default function Login({ onLogin }: { onLogin: () => void }) {
  const { t } = useI18n();
  const [value, setValue] = useState("");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [multiUser, setMultiUser] = useState(false);
  const [useToken, setUseToken] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    fetch("/api/v1/auth/config").then((r) => (r.ok ? r.json() : { multi_user: false }))
      .then((c) => setMultiUser(Boolean(c.multi_user))).catch(() => setMultiUser(false));
  }, []);
  const submitToken = async (tok = value) => {
    const res = await fetch("/api/v1/projects", { headers: { Authorization: `Bearer ${tok}` } });
    if (res.ok) { setToken(tok); onLogin(); } else setError(t("login.badToken").replace("{status}", String(res.status)));
  };
  // ADR-145: on a phone the token is long; the phone-access page copies it, this pastes and signs in.
  const canPaste = typeof navigator.clipboard?.readText === "function";
  const paste = () => navigator.clipboard.readText().then((x) => { const v = x.trim(); setValue(v); if (v) void submitToken(v); },
                                                          () => undefined);
  const submitPassword = async () => {
    const res = await fetch("/api/v1/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password }),
    });
    if (res.ok) { setToken((await res.json()).token); onLogin(); }
    else setError(res.status === 401 ? t("login.wrong") : `${res.status} ${res.statusText}`);
  };
  const passwordForm = multiUser && !useToken;
  return (
    <div className="aiops-login" style={{ minHeight: "100vh", display: "grid", placeItems: "center", padding: 16 }}>
      <Card title={t("appName")} style={{ width: "100%", maxWidth: 420 }}>
        {passwordForm ? (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Typography.Text>{t("login.userTitle")}</Typography.Text>
            <Input placeholder={t("login.username")} value={username} onChange={(e) => setUsername(e.target.value)} autoFocus data-testid="login-username" />
            <Input.Password placeholder={t("login.password")} value={password} onChange={(e) => setPassword(e.target.value)} onPressEnter={submitPassword} data-testid="login-password" />
            {error && <Alert type="error" message={error} />}
            <Button type="primary" block onClick={submitPassword} disabled={!username || !password}>{t("login.submit")}</Button>
            <Button type="link" onClick={() => { setUseToken(true); setError(""); }}>{t("login.useToken")}</Button>
          </Space>
        ) : (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Typography.Text>{t("login.title")}</Typography.Text>
            <Space.Compact style={{ width: "100%" }}>
              <Input.Password value={value} onChange={(e) => setValue(e.target.value.trim())} data-testid="login-token" onPressEnter={() => void submitToken()} autoFocus />
              {canPaste && <Button onClick={paste} data-testid="login-paste">{t("login.paste")}</Button>}
            </Space.Compact>
            <TokenHelp />
            {error && <Alert type="error" message={error} />}
            <Button type="primary" block onClick={() => void submitToken()} disabled={!value}>{t("login.submit")}</Button>
            {multiUser && <Button type="link" onClick={() => { setUseToken(false); setError(""); }}>{t("login.usePassword")}</Button>}
          </Space>
        )}
      </Card>
    </div>
  );
}
