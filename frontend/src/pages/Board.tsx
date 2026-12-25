import { dayTime } from "../features/time";
import { useRef, useState } from "react";
import { swipeOf, usePhone } from "../features/phone";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Button, Card, Col, Dropdown, Empty, Input, Popconfirm, Row, Select, Space, Tag, Typography } from "antd";
import { Link, useSearchParams } from "react-router-dom";
import { api, del, post } from "../api/client";
import type { Project, Task } from "../api/types";
import { AgentTag, StateTag, WaitingTag } from "../components/common";
import { CreateTaskModal } from "../components/CreateTaskModal";
import { availableActions, bulkCleanup, bulkTargets, columnOf, COLUMNS, dropAction, type Action, type CleanupAction } from "../features/taskActions";
import { useTaskAction } from "../features/useTaskAction";
import { useI18n } from "../locales/i18n";
import { reasonText } from "../features/labels";

/** Every word must appear in the task's title, "#id", agents or reason (case-insensitive). */
export function matchesQuery(task: Pick<Task, "id" | "title" | "developer_agent_id" | "reviewer_agent_id" | "state_reason" | "state"> & Partial<Pick<Task, "priority" | "metadata_json">>, query: string): boolean {
  const meta = task.metadata_json ?? {};
  // ADR-121: words for what the cards show as tags, so "定时" / "加急" / "自动" find those tasks.
  const tags = [typeof meta.start_at === "string" ? "定时 scheduled" : "", task.priority === 1 ? "加急 urgent" : task.priority === 2 ? "优先 high" : "",
                meta.auto_start ? "自动 auto" : ""];
  const hay = [`#${task.id}`, task.title, task.developer_agent_id, task.reviewer_agent_id, task.state_reason, task.state, ...tags]
    .filter(Boolean).join(" ").toLowerCase();
  return query.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w));
}

/** ADR-227: 已完成 only grows; the newest few are what one looks for, the rest is a click (or a search) away. */
export const DONE_SHOWN = 8;
const newestFirst = (a: Task, b: Task) => b.updated_at.localeCompare(a.updated_at) || b.id - a.id;

/** ADR-230: a phone shows one column at a time; it opens on the first of these that has something. */
const PHONE_ORDER = ["col.approval", "col.active", "col.problem", "col.review", "col.draft", "col.done"];

export default function Board() {
  const { t, lang } = useI18n();
  const [params, setParams] = useSearchParams();
  const { data: projects = [] } = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects") });
  // ADR-193: the board opens on 全部项目, the same scope as the overview's numbers, so a count seen there can be
  // found here. A chosen project stays in the URL (?project=<id>).
  const picked = Number(params.get("project"));
  const projectId = projects.some((p) => p.id === picked) ? picked : undefined;
  const names = new Map(projects.map((p) => [p.id, p.name]));
  const { data: tasks = [] } = useQuery({
    queryKey: ["tasks", projectId ?? "all"], enabled: projects.length > 0,
    queryFn: () => api<Task[]>(projectId ? `/tasks?project_id=${projectId}` : "/tasks"),
  });
  // ADR-213: under 全部项目 the "new task" button asks which project (it used to be greyed out); 0 = closed.
  const [newIn, setNewIn] = useState(0);
  // ADR-098: narrow the board by title, #id, agent or reason; kept in the URL so a filtered view can be shared.
  const query = params.get("q") ?? "";
  const shown = tasks.filter((x) => matchesQuery(x, query));
  const [allDone, setAllDone] = useState(false);
  const phone = usePhone();
  const act = useTaskAction();
  const { message, modal } = App.useApp();
  const [dragOver, setDragOver] = useState<string | null>(null);
  const qc = useQueryClient();
  const [bulkBusy, setBulkBusy] = useState(false);
  // One request per task, in order; a task that refuses is named and the rest go on (ADR-092).
  const runBulk = (action: Action | CleanupAction, ids: number[]) => modal.confirm({
    title: t("board.bulkConfirm").replace("{action}", t(`task.${action}` as never)).replace("{n}", String(ids.length)),
    content: action === "delete" ? t("board.bulkDeleteHint") : action === "cancel" ? t("task.cancelHint") : undefined,
    okButtonProps: action === "delete" || action === "cancel" ? { danger: true } : undefined,
    onOk: async () => {
      setBulkBusy(true);
      const failed: string[] = [];
      for (const id of ids) {
        try { await (action === "delete" ? del(`/tasks/${id}`) : post(`/tasks/${id}/${action}`)); } catch (e) { failed.push(`#${id} ${(e as Error).message}`); }
      }
      setBulkBusy(false);
      qc.invalidateQueries();
      if (failed.length) message.warning(failed.join("；"), 8);
      else message.success(t("board.bulkDone").replace("{n}", String(ids.length)));
    },
  });
  const onDrop = (column: string, taskId: number) => {
    setDragOver(null);
    const task = tasks.find((x) => x.id === taskId);
    if (!task) return;
    const action = dropAction(task.state, column, task.waiting_on);
    if (!action) {
      if (columnOf(task) !== column) message.warning(t("board.illegalMove"));
      return;
    }
    const run = (a: Action) => act.mutate({ id: task.id, action: a });
    if (action === "cancel") {
      modal.confirm({ title: t("board.confirmCancel"), content: `#${task.id} ${task.title}`, okButtonProps: { danger: true }, onOk: () => run(action) });
    } else run(action);
  };

  const counts = new Map(COLUMNS.map((c) => [c.key, shown.filter((x) => columnOf(x) === c.key && x.state !== "cancelled").length]));
  const holds = (k: string | null) => shown.some((x) => columnOf(x) === k);
  const asked = params.get("col");
  const col1 = COLUMNS.some((c) => c.key === asked) && (!query || holds(asked)) ? asked! : PHONE_ORDER.find(holds) ?? "col.draft";
  const showColumn = (k: string) => { const next = new URLSearchParams(params); next.set("col", k); setParams(next, { replace: true }); };
  const touch = useRef<{ x: number; y: number } | null>(null);
  const swipe = (x: number, y: number) => {   // left / right: the next / previous column, like swiping between tabs
    const d = touch.current ? swipeOf(x - touch.current.x, y - touch.current.y) : 0;
    touch.current = null;
    const to = COLUMNS[COLUMNS.findIndex((c) => c.key === col1) - d];
    if (d && to) showColumn(to.key);
  };

  if (projects.length === 0) return <Card><Empty description={<Link to="/projects">{t("project.new")}</Link>} /></Card>;
  return (
    <>
      <Space style={{ marginBottom: 16 }} wrap className="aiops-board-bar">
        <Select style={{ minWidth: 240 }} value={projectId ?? 0} data-testid="board-project"
                onChange={(v) => { const next = new URLSearchParams(params); if (v) next.set("project", String(v)); else next.delete("project"); setParams(next); }}
                options={[{ label: t("board.allProjects"), value: 0 }, ...projects.map((p) => ({ label: p.name, value: p.id }))]} />
        <Input.Search allowClear style={{ width: 240 }} placeholder={t("board.search")} defaultValue={query} data-testid="board-search"
                      onChange={(e) => { const next = new URLSearchParams(params); if (e.target.value) next.set("q", e.target.value); else next.delete("q"); setParams(next, { replace: true }); }} />
        {query && <Typography.Text type="secondary" data-testid="board-search-count">{t("board.searchCount").replace("{n}", String(shown.length)).replace("{total}", String(tasks.length))}</Typography.Text>}
        {projectId || projects.length === 1
          ? <Button type="primary" data-testid="board-new-task" aria-label={t("task.new")} onClick={() => setNewIn(projectId ?? projects[0].id)}>{phone ? "＋" : t("task.new")}</Button>
          : <Dropdown trigger={["click"]} menu={{ onClick: ({ key }) => setNewIn(Number(key)),
              items: [{ key: "h", type: "group", label: t("ux.pickProject"),
                        children: projects.map((p) => ({ key: String(p.id), label: <span data-testid={`new-task-in-${p.id}`}>{p.name}</span> })) }] }}>
              <Button type="primary" data-testid="board-new-task" aria-label={t("task.new")}>{phone ? "＋" : `${t("task.new")} ▾`}</Button>
            </Dropdown>}
        <Typography.Text type="secondary" className="aiops-drag-hint" style={{ fontSize: 12 }}>{t("board.dragHint")}</Typography.Text>
      </Space>
      {phone && <div className="aiops-cols" role="tablist" data-testid="board-tabs">
        {COLUMNS.map((c) => <button type="button" role="tab" key={c.key} aria-selected={c.key === col1} className={counts.get(c.key) ? "" : "none"}
          onClick={() => showColumn(c.key)} data-testid={`tab-${c.key}`}>{t(c.key as never)} <b>{counts.get(c.key)}</b></button>)}
      </div>}
      <Row gutter={[12, 12]} wrap className="aiops-board" onTouchStart={(e) => { touch.current = e.touches.length === 1 ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null; }}
           onTouchEnd={(e) => { if (phone) swipe(e.changedTouches[0].clientX, e.changedTouches[0].clientY); }}>
        {COLUMNS.map((col) => {
          const all = shown.filter((x) => columnOf(x) === col.key);
          const isDone = col.key === "col.done";
          const items = isDone ? [...all].sort(newestFirst) : all;
          const cards = isDone && !allDone && !query ? items.slice(0, DONE_SHOWN) : items;
          // ADR-193: "需处理" counts failed + blocked, the same as the overview's 失败 / 阻塞; cancelled tasks are listed
          // here too but counted on their own, so the two numbers agree.
          const cancelled = col.key === "col.problem" ? items.filter((x) => x.state === "cancelled").length : 0;
          return (
            <Col key={col.key} xs={24} sm={phone ? 24 : 12} lg={8} xl={4} className={phone && col.key !== col1 ? "aiops-col-off" : undefined}
                 data-testid={`column-${col.key}`}
                 onDragOver={(e) => { e.preventDefault(); setDragOver(col.key); }}
                 onDragLeave={() => setDragOver((k) => (k === col.key ? null : k))}
                 onDrop={(e) => { e.preventDefault(); onDrop(col.key, Number(e.dataTransfer.getData("text/task-id"))); }}>
              <Card size="small" style={dragOver === col.key ? { outline: "2px dashed #3987e5" } : undefined} title={<>{t(col.key as never)} <Tag data-testid={`count-${col.key}`}>{items.length - cancelled}</Tag>
                      {cancelled > 0 && <Tag color="default" data-testid="count-cancelled">{t("board.cancelledN").replace("{n}", String(cancelled))}</Tag>}</>}
                    extra={[...bulkTargets(items), ...bulkCleanup(col.key, items)].map((b) => (
                      <Button key={b.action} size="small" type="link" disabled={bulkBusy} data-testid={`bulk-${b.action}-${col.key}`}
                              danger={b.action === "cancel" || b.action === "delete"}
                              onClick={() => runBulk(b.action, b.ids)}>{t("board.bulk").replace("{action}", t(`task.${b.action}` as never)).replace("{n}", String(b.ids.length))}</Button>))}
                    styles={{ body: { padding: 8 } }}>
                <Space direction="vertical" style={{ width: "100%" }}>
                  {items.length === 0 && <div className="aiops-empty-col">{t("ux.emptyColumn")}</div>}
                  {cards.map((task) => (
                    <Card key={task.id} size="small" className="aiops-task" data-testid={`task-${task.id}`} draggable={!phone}
                          onDragStart={(e) => e.dataTransfer.setData("text/task-id", String(task.id))} style={{ cursor: "grab" }}>
                      <Link to={`/tasks/${task.id}`}><Typography.Text strong>#{task.id} {task.title}</Typography.Text></Link>
                      {!projectId && <div><Tag color="blue" data-testid={`project-of-${task.id}`}>{names.get(task.project_id) ?? `#${task.project_id}`}</Tag></div>}
                      <div style={{ margin: "6px 0" }}>
                        <StateTag state={task.state} />
                        <WaitingTag task={task} />
                        {task.priority <= 2 && <Tag color={task.priority === 1 ? "red" : "orange"} data-testid={`prio-${task.id}`}>{t(task.priority === 1 ? "cmd.urgent" : "cmd.high")}</Tag>}
                        {typeof task.metadata_json.start_at === "string" && task.state === "ready" && <Tag color="cyan">⏰ {dayTime(task.metadata_json.start_at)}</Tag>}
                        {Boolean(task.metadata_json.auto_start) && task.state === "ready" && task.depends_on.length > 0 && <Tag color="gold">⚙ {task.depends_on.map((d) => `#${d}`).join(" ")}</Tag>}
                        {task.review_cycle > 0 && <Tag>{t("task.cycle")} {task.review_cycle}/{task.max_review_cycles}</Tag>}
                      </div>
                      <div className="aiops-who" style={{ fontSize: 12 }}>
                        {t("task.developer")}: <AgentTag id={task.developer_agent_id} /><br />
                        {t("task.reviewer")}: <AgentTag id={task.reviewer_agent_id} />
                      </div>
                      {task.state_reason && <Typography.Paragraph type="secondary" ellipsis={{ rows: 2, tooltip: task.state_reason }} style={{ fontSize: 12, margin: "4px 0" }}>{reasonText(task.state_reason, lang)}</Typography.Paragraph>}
                      <Space size={4} wrap>
                        {/* on a phone the card is one big link: cancelling is on the task page, not under a scrolling thumb */}
                        {availableActions(task.state).filter((a) => !phone || a !== "cancel").map((a) => a === "cancel"
                          // ADR-129: cancelling stops the agent, so it is confirmed like a drop on "problem".
                          ? <Popconfirm key={a} title={t("task.cancelConfirm").replace("{id}", String(task.id))} description={t("task.cancelHint")}
                                        okButtonProps={{ danger: true }} onConfirm={() => act.mutate({ id: task.id, action: a })}>
                              <Button size="small" danger loading={act.isPending} data-testid={`cancel-${task.id}`}>{t("task.cancel")}</Button>
                            </Popconfirm>
                          : <Button key={a} size="small" loading={act.isPending}
                                    onClick={() => act.mutate({ id: task.id, action: a })}>{t(`task.${a}` as never)}</Button>
                        )}
                      </Space>
                    </Card>
                  ))}
                  {isDone && !query && items.length > DONE_SHOWN && (
                    <Button block size="small" type="text" data-testid="board-more-done" onClick={() => setAllDone(!allDone)}>
                      {allDone ? t("board.lessDone") : t("board.moreDone").replace("{n}", String(items.length - DONE_SHOWN))}</Button>)}
                </Space>
              </Card>
            </Col>
          );
        })}
      </Row>
      {newIn > 0 && <CreateTaskModal projectId={newIn} open onClose={() => setNewIn(0)} />}
    </>
  );
}
