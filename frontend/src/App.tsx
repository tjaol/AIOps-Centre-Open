import { lazy, Suspense, useEffect, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App as AntApp, Badge, Spin, Button, ConfigProvider, Drawer, FloatButton, Layout, Menu, Segmented, Select, Space, Tag, Tooltip, theme } from "antd";
import { AppstoreOutlined, AuditOutlined, CheckSquareOutlined, DashboardOutlined, FolderOutlined, LeftOutlined, MenuOutlined, MessageOutlined,
  BulbOutlined, ChromeOutlined, CodeOutlined, ExperimentOutlined, MobileOutlined, PlayCircleOutlined, RiseOutlined, RobotOutlined, SearchOutlined, SettingOutlined, TeamOutlined } from "@ant-design/icons";
import enUS from "antd/locale/en_US";
import zhCN from "antd/locale/zh_CN";
import { api, clearToken, getToken } from "./api/client";
import { useAsleep, usePresence, useQuietPolling } from "./features/idle";
import { useLiveEvents } from "./features/useLiveEvents";
import { useKeyboardFit, usePhone } from "./features/phone";
import { PullRefresh } from "./components/PullRefresh";
import { useNotifier } from "./features/notifier";
import type { Level } from "./features/popup";
import { NotifyBanner } from "./components/NotifyBanner";
import { NotifyGuide } from "./components/NotifyGuide";
import type { Task } from "./api/types";
import { useI18n, type Lang } from "./locales/i18n";
import { AgentModeBanner } from "./components/AgentModeBanner";
import { useWaiting } from "./features/useWaiting";
import { useLooked } from "./features/missed";
import { useWaitingNotice } from "./features/useWaitingNotice";
import { QuickFind, useFindKey, type Place } from "./components/QuickFind";
import { CrashGuard } from "./components/CrashGuard";
import { DrainBanner } from "./components/SafeRebuild";
import { useMe } from "./features/useRole";
import { ChangePassword } from "./components/ChangePassword";
import DashboardPage from "./pages/Dashboard";
import Login from "./pages/Login";
import MachineSchedule, { SharedSchedulePage } from "./pages/Schedule";
import Phone from "./pages/Phone";

// The overview and login load with the app; every other page is fetched the first time it is opened,
// so the first screen downloads less (ADR-055).
const Agents = lazy(() => import("./pages/Agents"));
const Answers = lazy(() => import("./pages/Answers"));
const Brainstorm = lazy(() => import("./pages/Brainstorm"));
const Videos = lazy(() => import("./pages/Videos"));
const Approvals = lazy(() => import("./pages/Approvals"));
const Board = lazy(() => import("./pages/Board"));
const Projects = lazy(() => import("./pages/Projects"));
const Reviews = lazy(() => import("./pages/Reviews"));
const Insights = lazy(() => import("./pages/Insights"));
const Settings = lazy(() => import("./pages/Settings"));
const RunDetail = lazy(() => import("./pages/RunDetail"));
const TaskDetail = lazy(() => import("./pages/TaskDetail"));
const Users = lazy(() => import("./pages/Users"));
const Incubator = lazy(() => import("./pages/Incubator"));
const Machines = lazy(() => import("./pages/Machines"));
const BrowserExtension = lazy(() => import("./pages/BrowserExtension"));
const Terminal = lazy(() => import("./pages/Terminal"));

/** The phone's tab bar; every other page is behind 更多. */
const TABS = ["/", "/answers", "/board", "/approvals"];

function Shell({ onLogout }: { onLogout: () => void }) {
  const { t, lang, setLang } = useI18n();
  const loc = useLocation();
  const nav = useNavigate();
  const qc = useQueryClient();
  const titleOf = (id: number) => {
    for (const [, tasks] of qc.getQueriesData<Task[]>({ queryKey: ["tasks"] })) {
      const hit = Array.isArray(tasks) ? tasks.find((x) => x.id === id) : undefined;
      if (hit) return hit.title;
    }
    return undefined;
  };
  const notifier = useNotifier(t, titleOf, nav);
  const online = useLiveEvents(undefined, notifier.handle);
  usePresence();   // ADR-254
  useQuietPolling();
  const asleep = useAsleep();
  const live = !online ? t("ws.offline") : asleep ? t("ws.asleep") : t("ws.live");
  const me = useMe();
  const role = me?.role ?? "admin";
  const key = "/" + (loc.pathname.split("/")[1] || "");
  // Phones (below 768 px) get a bottom tab bar for the pages used on the go and a drawer for the rest.
  const mobile = usePhone();
  useKeyboardFit(mobile);
  const [more, setMore] = useState(false);
  useEffect(() => setMore(false), [loc.pathname]);
  // ADR-213: a new page opens at its top (the settings and insights pages are several screens long; the router
  // kept the old scroll position, so the next page opened in its middle).
  useEffect(() => { try { window.scrollTo(0, 0); } catch { /* jsdom */ } }, [loc.pathname]);
  const { items: waiting, count: pending } = useWaiting();   // ADR-225: approvals, chat steps, terminal commands
  useWaitingNotice(waiting, loc.pathname, nav, t);
  useLooked(loc.pathname, loc.search);   // ADR-259: what is opened no longer counts as missed
  const active = key === "/tasks" || key === "/runs" ? "/board" : key === "/terminals" ? "/machines" : key;
  // One set of line icons for every page (the owner, 6 Dec): they take the text colour, so they follow the selected tab.
  // ADR-213: fourteen tabs in one row read as a wall; a thin gap and line (className "g") starts each group:
  // talk to the agents | projects and their tasks | results | resources | the platform itself.
  const items = [
    { key: "/", icon: <DashboardOutlined />, label: <Link to="/">{t("nav.dashboard")}</Link> },
    { key: "/answers", icon: <MessageOutlined />, label: <Link to="/answers" data-testid="nav-answers">{t("nav.answers")}</Link> },
    { key: "/brainstorm", icon: <BulbOutlined />, label: <Link to="/brainstorm" data-testid="nav-brainstorm">{t("nav.brainstorm")}</Link> },
    // ADR-209: paste a video link, the agents understand it
    { key: "/videos", icon: <PlayCircleOutlined />, label: <Link to="/videos" data-testid="nav-videos">{t("nav.videos")}</Link> },
    { key: "/projects", className: "g", icon: <FolderOutlined />, label: <Link to="/projects">{t("nav.projects")}</Link> },
    { key: "/board", icon: <AppstoreOutlined />, label: <Link to="/board">{t("nav.board")}</Link> },
    { key: "/reviews", icon: <AuditOutlined />, label: <Link to="/reviews">{t("nav.reviews")}</Link> },
    // ADR-213: the number waiting for a decision is on the tab itself (it was only on the phone's tab bar)
    { key: "/approvals", icon: <CheckSquareOutlined />, label: <Link to="/approvals" title={pending ? t("ux.pendingN").replace("{n}", String(pending)) : undefined}>{t("nav.approvals")}{pending > 0 && <span aria-hidden="true" className="aiops-nav-badge" data-testid="nav-pending"><Badge count={pending} size="small" /></span>}</Link> },
    { key: "/insights", className: "g", icon: <RiseOutlined />, label: <Link to="/insights">{t("nav.insights")}</Link> },
    { key: "/incubator", icon: <ExperimentOutlined />, label: <Link to="/incubator" data-testid="nav-incubator">{t("nav.incubator")}</Link> },
    { key: "/agents", className: "g", icon: <RobotOutlined />, label: <Link to="/agents">{t("nav.agents")}</Link> },
    // ADR-201: the owner's own machines and shared terminals (admin only, like the API)
    ...(role === "admin" ? [{ key: "/machines", icon: <CodeOutlined />, label: <Link to="/machines" data-testid="nav-machines">{t("nav.machines")}</Link> }] : []),
    { key: "/settings", className: "g", icon: <SettingOutlined />, label: <Link to="/settings">{t("nav.settings")}</Link> },
    { key: "/phone", icon: <MobileOutlined />, label: <Link to="/phone" data-testid="nav-phone">{t("nav.phone")}</Link> },
    ...(role === "admin" && me?.multi_user ? [{ key: "/users", icon: <TeamOutlined />, label: <Link to="/users">{t("nav.users")}</Link> }] : []),
  ];
  // ADR-226: Ctrl+K, or the button in the header, finds a task, a conversation, a project or a page.
  const [finding, setFinding] = useState(false);
  useFindKey(() => setFinding(true));
  const title: Record<string, string> = { "/": t("nav.dashboard"), "/answers": t("nav.answers"), "/brainstorm": t("nav.brainstorm"), "/videos": t("nav.videos"),
    "/projects": t("nav.projects"), "/board": t("nav.board"), "/reviews": t("nav.reviews"), "/approvals": t("nav.approvals"), "/insights": t("nav.insights"),
    "/incubator": t("nav.incubator"), "/agents": t("nav.agents"), "/machines": t("nav.machines"), "/settings": t("nav.settings"), "/phone": t("nav.phone"), "/users": t("nav.users"), "/browser-extension": t("ext.title") };
  const places: Place[] = [{ url: "/answers/new", label: t("chat.new"), icon: <MessageOutlined />, words: "new chat" },
    ...items.map((x) => ({ url: x.key, label: title[x.key], icon: x.icon, words: x.key === "/machines" ? "3090 mac gpu terminal 终端" : undefined })),
    ...(role === "admin" ? [{ url: "/browser-extension", label: t("ext.title"), icon: <ChromeOutlined />, words: "chrome edge extension 扩展" }] : [])];
  // ADR-230: a phone's header names the page it shows, and a page inside another one has a way back.
  const sub = loc.pathname.match(/^\/(tasks|runs|terminals)\/(\d+)/) ?? loc.pathname.match(/^\/(machines)\/(\d+)\/schedule/);
  const parent = !sub ? null : sub[1] === "tasks" || sub[1] === "runs" ? "/board" : "/machines";
  const openTask = sub?.[1] === "tasks" ? Number(sub[2]) : 0;
  const { data: openedTask } = useQuery<Task>({ queryKey: ["task", openTask], queryFn: () => api<Task>(`/tasks/${openTask}`), enabled: mobile && openTask > 0 });
  const phoneTitle = !sub ? (key === "/" ? t("appName") : title[key] ?? t("appName"))
    : sub[1] === "tasks" ? `#${sub[2]} ${openedTask?.title ?? ""}`
    : sub[1] === "runs" ? `${t("ph.run")} #${sub[2]}` : sub[1] === "terminals" ? `${t("ph.terminal")} #${sub[2]}` : t("ph.schedule");
  // Opened from a push or a link there is nothing to go back to: then the list it belongs to.
  const goBack = () => { if (((window.history.state as { idx?: number } | null)?.idx ?? 0) > 0) nav(-1); else nav(parent ?? "/", { replace: true }); };
  const findKey = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘K" : "Ctrl+K";
  return (
    <Layout className={`aiops-shell${mobile ? ` aiops-phone at-${key.slice(1) || "home"}` : ""}`} style={{ minHeight: "100vh" }}>
      {mobile ? (
        <Layout.Header className="aiops-mhead">
          {parent && <button type="button" className="aiops-mback" onClick={goBack} aria-label={t("ph.back")} data-testid="mobile-back"><LeftOutlined /></button>}
          <div className="aiops-brand" data-testid="mobile-title">{phoneTitle}</div>
          <Space size={8}>
            {role === "observer" && !me?.user && <Tag color="gold">{t("role.observer")}</Tag>}
            <Badge status={!online ? "warning" : asleep ? "default" : "success"} title={live} />
            <button type="button" className="aiops-find-btn" onClick={() => setFinding(true)} aria-label={t("find.title")} data-testid="find-open"><SearchOutlined /></button>
          </Space>
        </Layout.Header>
      ) : (
      // Desktop header (the owner, 7 Dec: tabs too close together): tabs are spaced pills; below 1600 px the tabs get
      // a full-width row of their own under the brand and tools instead of being squeezed (navbar.css).
      <Layout.Header className="aiops-head" data-testid="desktop-header">
          <div className="aiops-brand">{t("appName")}</div>
          <Menu theme="dark" mode="horizontal" className="aiops-nav" selectedKeys={[key === "/tasks" ? "/board" : key === "/terminals" ? "/machines" : key]} items={items} />
          <Space size={8} className="aiops-tools">
            <button type="button" className="aiops-find-btn" onClick={() => setFinding(true)} data-testid="find-open"><SearchOutlined /> {t("find.title")} <kbd>{findKey}</kbd></button>
            {role === "observer" && !me?.user && <Tag color="gold">{t("role.observer")}</Tag>}
            {me?.user && <Tag data-testid="signed-in-as">{me.user.display_name || me.user.username} · {t(`users.role.${me.user.role}`)}</Tag>}
            {me?.user && <ChangePassword />}
            <Tooltip title={notifier.permission === "denied" ? t("notify.denied")
              : notifier.permission === "unsupported" ? t("notify.unsupported") : t("notify.hint")}>
              <Select size="small" value={notifier.level} data-testid="notify-level" className="aiops-notify" popupMatchSelectWidth={false}
                      onChange={(v: Level) => void notifier.setLevel(v)}
                      options={[{ label: <>🔕<span className="nl"> {t("notify.off")}</span></>, value: "off" },
                                { label: <>🔔<span className="nl"> {t("notify.attention")}</span></>, value: "attention" },
                                { label: <>🔔<span className="nl"> {t("notify.all")}</span></>, value: "all" }]} />
            </Tooltip>
            <Badge className="aiops-live" status={!online ? "warning" : asleep ? "default" : "success"} text={<span style={{ color: "#aaa" }}>{live}</span>} />
            <Segmented size="small" value={lang} onChange={(v) => setLang(v as Lang)}
                       options={[{ label: "中", value: "zh" }, { label: "EN", value: "en" }]} />
            <Button size="small" onClick={onLogout}>{t("logout")}</Button>
          </Space>
        </Layout.Header>
      )}
      <Layout.Content className={mobile ? "aiops-mcontent" : undefined} style={{ padding: mobile ? 10 : 16, maxWidth: key === "/" || key === "/answers" || key === "/brainstorm" || key === "/terminals" ? 1680 : 1400, width: "100%", margin: "0 auto" }}>
        {role === "observer" && <Alert type="warning" showIcon message={t("role.observerBanner")} style={{ marginBottom: 12 }} />}
        {mobile && <PullRefresh />}
        <AgentModeBanner />
        <DrainBanner admin={role === "admin"} />
        {!mobile && <NotifyBanner level={notifier.level} permission={notifier.permission} enable={() => void notifier.setLevel(notifier.level)} guide={() => notifier.setGuide(true)} />}
        <NotifyGuide open={notifier.guide} onClose={() => notifier.setGuide(false)} permission={notifier.permission}
                     ask={() => void notifier.setLevel(notifier.level)} test={() => void notifier.test()} />
        <CrashGuard at={loc.pathname}>
        <Suspense fallback={<Spin style={{ display: "block", margin: "64px auto" }} />}>
        <Routes>
          <Route path="/" element={<DashboardPage online={online} />} />
          <Route path="/answers/:id?" element={<Answers />} />
          <Route path="/brainstorm" element={<Brainstorm />} />
          <Route path="/videos" element={<Videos />} />
          <Route path="/projects" element={<Projects />} />
          <Route path="/board" element={<Board />} />
          <Route path="/tasks/:id" element={<TaskDetail />} />
          <Route path="/runs/:id" element={<RunDetail />} />
          <Route path="/reviews" element={<Reviews />} />
          <Route path="/approvals" element={<Approvals />} />
          <Route path="/insights" element={<Insights />} />
          <Route path="/agents" element={<Agents />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="/phone" element={<Phone />} />
          <Route path="/browser-extension" element={<BrowserExtension />} />
          <Route path="/users" element={<Users />} />
          <Route path="/incubator" element={<Incubator />} />
          <Route path="/machines" element={<Machines />} />
          <Route path="/machines/:id/schedule" element={<MachineSchedule />} />
          <Route path="/terminals/:id" element={<Terminal />} />
          <Route path="*" element={<Navigate to="/" />} />
        </Routes>
        </Suspense>
        </CrashGuard>
      </Layout.Content>
      <QuickFind open={finding} onClose={() => setFinding(false)} places={places} icon={<SearchOutlined />} />
      <FloatButton.BackTop visibilityHeight={900} style={mobile ? { bottom: 76, insetInlineEnd: 14 } : undefined} />
      {mobile && (
        <>
          <nav className="aiops-tabbar" data-testid="mobile-tabbar">
            {([["/", <DashboardOutlined key="i" />, t("nav.dashboard")], ["/answers", <MessageOutlined key="i" />, t("nav.answersShort")],
               ["/board", <AppstoreOutlined key="i" />, t("nav.board")],
               ["/approvals", <Badge key="i" count={pending} size="small" offset={[6, 0]}><CheckSquareOutlined /></Badge>, t("nav.approvals")]] as const).map(([to, icon, label]) => (
              <Link key={to} to={to} className={active === to ? "on" : ""} data-testid={`tab-${to.slice(1) || "home"}`}
                    onClick={() => { if (loc.pathname === to) window.scrollTo({ top: 0, behavior: "smooth" }); }}>{icon}<span>{label}</span></Link>
            ))}
            <button type="button" className={more || !TABS.includes(active) ? "on" : ""} onClick={() => setMore(true)} data-testid="tab-more">
              <MenuOutlined /><span>{t("nav.more")}</span>
            </button>
          </nav>
          <Drawer open={more} onClose={() => setMore(false)} placement="bottom" height="auto" title={t("nav.more")} className="aiops-more">
            {/* ADR-230: big icons like a phone's home screen instead of a tall list */}
            <div className="aiops-apps">
              {items.filter((x) => !TABS.includes(x.key)).map((x) => (
                <Link key={x.key} to={x.key} className={active === x.key ? "on" : ""} data-testid={`more-${x.key.slice(1)}`} onClick={() => setMore(false)}>
                  {x.icon}<span>{title[x.key]}</span></Link>))}
            </div>
            <div className="aiops-more-notify"><span>{t("ph.notify")}</span>
              <Segmented value={notifier.level} onChange={(v) => void notifier.setLevel(v as Level)} data-testid="notify-level"
                         options={[{ label: t("notify.off"), value: "off" }, { label: t("notify.attention"), value: "attention" }, { label: t("notify.all"), value: "all" }]} /></div>
            <Link to="/phone" className="aiops-more-hint" onClick={() => setMore(false)}>{notifier.permission === "denied" ? t("notify.denied") : t("ph.notifyHint")} ›</Link>
            <Space wrap style={{ marginTop: 12 }}>
              {me?.user && <Tag data-testid="signed-in-as">{me.user.display_name || me.user.username} · {t(`users.role.${me.user.role}`)}</Tag>}
              {me?.user && <ChangePassword />}
              <Segmented size="small" value={lang} onChange={(v) => setLang(v as Lang)}
                     options={[{ label: "中", value: "zh" }, { label: "EN", value: "en" }]} />
              <Button onClick={onLogout}>{t("logout")}</Button>
            </Space>
          </Drawer>
        </>
      )}
    </Layout>
  );
}

// ADR-202: a machine's timetable shared by link opens without logging in, and shows nothing else
const sharedToken = (): string | null => {
  const m = /^\/share\/m\/([A-Za-z0-9_-]{20,64})\/?$/.exec(window.location.pathname);
  return m ? m[1] : null;
};

// The overview's big screen shows only its own element: whatever opens on top of the page (notes, dialogs, menus)
// has to open inside it, or nobody sees it (ADR-232).
const onTop = () => (document.fullscreenElement as HTMLElement | null) ?? document.body;

export default function App() {
  const { lang } = useI18n();
  const shared = sharedToken();
  const phone = usePhone();
  const [authed, setAuthed] = useState(Boolean(getToken()));
  useEffect(() => {
    const h = () => { clearToken(); setAuthed(false); };
    window.addEventListener("aiops:unauthorized", h);
    return () => window.removeEventListener("aiops:unauthorized", h);
  }, []);
  return (
    <ConfigProvider theme={{ algorithm: theme.darkAlgorithm, token: { colorPrimary: "#1fb6d9", colorBgBase: "#070b14", colorBgContainer: "#0d1626", colorBorderSecondary: "rgba(86,196,255,0.14)", borderRadius: 8,
      ...(phone ? { controlHeight: 40, controlHeightSM: 34 } : {}) } }} locale={lang === "zh" ? zhCN : enUS} getPopupContainer={onTop}>
      <AntApp message={{ getContainer: onTop }}>
        {shared ? <SharedSchedulePage token={shared} /> : authed ? <Shell onLogout={() => {
          // End the login session on the server too (multi-user mode); the admin token has none.
          fetch("/api/v1/auth/logout", { method: "POST", headers: { Authorization: `Bearer ${getToken()}` } }).catch(() => undefined);
          clearToken(); setAuthed(false);
        }} /> : <Login onLogin={() => setAuthed(true)} />}
      </AntApp>
    </ConfigProvider>
  );
}
