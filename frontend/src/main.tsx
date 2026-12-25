import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { I18nProvider } from "./locales/i18n";
import App from "./App";
import { setToken } from "./api/client";
import { watchErrors } from "./features/errors";
import { CrashGuard } from "./components/CrashGuard";
import "./responsive.css";
import "./navbar.css";
import "./mobile.css";

watchErrors();   // ADR-253

// ADR-145: the phone-access login QR code opens <address>/phone#login=<token>. The fragment never reaches
// the server or its logs; take the token and remove it from the address bar (and history) at once.
const login = /^#login=([^&]+)$/.exec(window.location.hash);
if (login) {
  try { setToken(decodeURIComponent(login[1])); } catch { /* malformed: ignore */ }
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
}
// Android / Chrome offer "install app" once; keep the offer for the phone-access page's button.
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  (window as Window & { __aiopsInstall?: Event }).__aiopsInstall = e;
  window.dispatchEvent(new Event("aiops:installable"));
});

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: true } } });

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <I18nProvider>
        <BrowserRouter>
          <CrashGuard at="">
            <App />
          </CrashGuard>
        </BrowserRouter>
      </I18nProvider>
    </QueryClientProvider>
  </React.StrictMode>,
);
