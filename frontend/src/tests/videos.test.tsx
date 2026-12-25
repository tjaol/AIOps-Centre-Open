import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import Videos from "../pages/Videos";
import BrainstormPage from "../pages/Brainstorm";
import type { Video } from "../components/VideoLinks";

/** ADR-209: video links the agents understand. */
const now = "2026-12-14T10:00:00Z";
const URL_YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ";
const video = (over: Partial<Video> = {}): Video => ({
  id: 1, url: URL_YT, site: "youtube", site_name: "YouTube", title: "一句话周报", uploader: "频道", duration_seconds: 185,
  status: "ready", stage: "", source: "subtitles", source_name: "字幕", language: "zh", gist: "讲每天只写一句话的周报",
  summary: "## 一句话\n讲每天只写一句话的周报\n\n## 要点\n- [00:21] 每天只写一句", error: "", note: "", thumbnail: "",
  transcript_chars: 40, created_at: now, updated_at: now, finished_at: now, ...over,
});

function mount(ui: JSX.Element, responses: (method: string, url: string, body: unknown) => unknown, calls: string[], path = "/") {
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    const body = init.body ? JSON.parse(String(init.body)) : undefined;
    calls.push(`${method} ${url} ${init.body ?? ""}`);
    return new Response(JSON.stringify(responses(method, String(url), body)), { status: method === "POST" ? 201 : 200 });
  }) as typeof fetch;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AntApp><MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter></AntApp>
    </QueryClientProvider>,
  );
}

const settings = { settings: { video_enabled: true, video_transcribe: true, video_whisper_model: "small", video_max_minutes: 90, video_proxy: "",
  video_frames: 32, video_vision_machine: 0, video_vision_model: "Qwen/Qwen3-VL-8B-Instruct" },
  cookies_set: false, cookie_domains: [], whisper_models: ["tiny", "small"], vision_machines: [{ id: 7, name: "3090", gpu: "RTX 3090" }],
  vision_auto: "3090" };

describe("videos page", () => {
  beforeEach(() => localStorage.clear());

  it("offers to explain a video whose subtitles the extension brought (ADR-244)", async () => {
    const calls: string[] = [];
    mount(<Videos />, (_method, url) => (url.endsWith("/videos/settings") ? settings : [video({ status: "saved", summary: "", gist: "", source: "", source_name: "" })]), calls);
    expect((await screen.findByTestId("vp-state")).textContent).toContain("还没解析");
    expect(screen.queryByTestId("vp-toggle")).toBeNull();
    expect(screen.getByTestId("vp-retry").textContent).toContain("看懂这个视频");
    fireEvent.click(screen.getByTestId("vp-retry"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/videos/1/retry"))).toBe(true));
  });

  it("reads a pasted link and shows what the video says, or why it could not", async () => {
    const calls: string[] = [];
    let added = false;
    mount(<Videos />, (method, url) => {
      if (method === "POST" && url.endsWith("/videos")) { added = true; return video({ id: 2, status: "running", stage: "语音转写中 01:00 / 03:05", title: "" }); }
      if (url.endsWith("/videos/settings")) return settings;
      if (url.endsWith("/videos")) return added
        ? [video({ id: 2, status: "running", stage: "语音转写中 01:00 / 03:05", title: "" }), video(),
           video({ id: 3, status: "failed", error: "连不上视频网站（网络或代理问题）。", title: "" })]
        : [video()];
      return {};
    }, calls);
    expect((await screen.findByTestId("vp-gist")).textContent).toContain("每天只写一句话");
    expect(screen.getByTestId("vp-state").textContent).toContain("已看懂 · 字幕");
    fireEvent.change(screen.getByTestId("vp-url"), { target: { value: URL_YT } });
    fireEvent.click(screen.getByTestId("vp-add"));
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/videos ") && c.includes(URL_YT))).toBe(true));
    await waitFor(() => expect(screen.getAllByTestId("vp-card")).toHaveLength(3));
    const states = screen.getAllByTestId("vp-state").map((x) => x.textContent);
    expect(states[0]).toContain("语音转写中");
    expect(screen.getByTestId("vp-error").textContent).toContain("代理");
    // a video that was understood can go to a discussion
    expect(screen.getAllByTestId("vp-discuss")).toHaveLength(1);
    fireEvent.click(screen.getByText("设置：看画面、代理、Cookie、语音转写"));
    const box = await screen.findByTestId("vp-settings");
    expect(box.textContent).toContain("host.docker.internal");
    expect(box.textContent).toContain("自动（3090）");
    expect(box.textContent).toContain("现在排第一的是 3090");
  });

  it("shows the keyframes and what the vision model on the GPU machine saw", async () => {
    const calls: string[] = [];
    const frames = [{ file: "01_0000.jpg", t: 0 }, { file: "02_0021.jpg", t: 21 }];
    const seen = video({ frames, vision: { machine: "3090", model: "Qwen/Qwen3-VL-8B-Instruct", overview: "讲解加软件演示。", seconds: 42,
      items: [{ t: 0, text: "一个人在讲话" }, { t: 21, text: "屏幕上演示周报表格" }] } });
    mount(<Videos />, (_m, url) => {
      if (url.endsWith("/videos/settings")) return settings;
      if (url.endsWith("/videos")) return [seen, video({ id: 4, status: "vision", stage: "3090：第一次安装视觉模型（vLLM，约 10–20 分钟）", title: "B" })];
      if (url.endsWith("/videos/1")) return { ...seen, transcript: "[00:01] 大家好", description: "", chapters: [] };
      return {};
    }, calls, "/?id=1");
    const pic = await screen.findByTestId("vp-picture");
    expect(pic.textContent).toContain("3090 上的 Qwen3-VL-8B-Instruct 逐张描述过（42 秒）");
    expect(pic.textContent).toContain("讲解加软件演示。");
    const shown = screen.getAllByTestId("vp-frame");
    expect(shown).toHaveLength(2);
    expect(shown[1].textContent).toContain("0:21 屏幕上演示周报表格");
    await waitFor(() => expect(calls.some((c) => c.startsWith("GET /api/v1/videos/1/frames/02_0021.jpg"))).toBe(true));
    const states = screen.getAllByTestId("vp-state").map((x) => x.textContent);
    expect(states[0]).toContain("已看懂 · 字幕 + 画面");
    expect(states[1]).toContain("第一次安装视觉模型");
  });

  it("shows the structured generation prompt apart from the summary and copies it (ADR-219)", async () => {
    const calls: string[] = [];
    const gen = "### 整体设定\n- 主题与目的：一句话周报\n### 分镜\n#### 镜头 1 ［00:00–00:21］\n- 主体：讲解的人\n"
      + "### 一段式提示词\n一个人在红色背景前讲解。\nEN: A person explains.\n### 负面提示词\n画面闪烁";
    const copied: string[] = [];
    Object.defineProperty(window, "isSecureContext", { value: true, configurable: true });
    Object.defineProperty(navigator, "clipboard", { value: { writeText: (x: string) => { copied.push(x); return Promise.resolve(); } }, configurable: true });
    mount(<Videos />, (method, url) => {
      if (url.endsWith("/videos/settings")) return settings;
      if (url.endsWith("/videos")) return [video({ gen_prompt: gen }), video({ id: 2, title: "旧视频" })];
      if (url.endsWith("/videos/1")) return { ...video({ gen_prompt: gen }), transcript: "", description: "", chapters: [] };
      if (method === "POST" && url.endsWith("/videos/2/rewrite")) return video({ id: 2, status: "summarize", stage: "排队写总结" });
      if (url.endsWith("/videos/2")) return { ...video({ id: 2 }), transcript: "", description: "", chapters: [] };
      return {};
    }, calls, "/?id=1");
    const box = await screen.findByTestId("vp-gen");
    expect(box.textContent).toContain("生成提示词");
    expect(box.textContent).toContain("镜头 1");
    fireEvent.click(screen.getByTestId("vp-gen-copy-one"));
    await waitFor(() => expect(copied).toEqual(["一个人在红色背景前讲解。\nEN: A person explains."]));
    fireEvent.click(screen.getByTestId("vp-gen-copy"));
    await waitFor(() => expect(copied[1]).toBe(gen));
    fireEvent.click(screen.getByTestId("vp-gen-copy-en"));
    await waitFor(() => expect(copied[2]).toBe("A person explains."));
    expect(screen.getByTestId("vp-gen-download")).toBeTruthy();
    // an older video without a prompt says how to add one, and the button rewrites it without reading again
    fireEvent.click(screen.getAllByTestId("vp-toggle")[1]);
    expect((await screen.findByTestId("vp-gen-missing")).textContent).toContain("重写总结和提示词");
    fireEvent.click(screen.getAllByTestId("vp-rewrite")[1]);
    await waitFor(() => expect(calls.some((c) => c.startsWith("POST /api/v1/videos/2/rewrite"))).toBe(true));
  });
});

describe("video chips in a discussion", () => {
  beforeEach(() => localStorage.clear());

  it("shows the video under the owner's words and that the agent is reading it first", async () => {
    const calls: string[] = [];
    localStorage.setItem("aiops.bs.active", "5");
    const conv = {
      id: 5, project_id: null, title: "这个视频怎么样", kind: "brainstorm", developer_agent_id: "claude-01", reviewer_agent_id: null,
      developer_name: "Claude", reviewer_name: "", created_at: now, updated_at: now, tasks: [], thinking: true, last: "",
      options: { participants: ["claude-01"], mode: "free", rounds: 1, sides: {}, summarizer: "claude-01", names: { "claude-01": "Claude" } },
      turns_done: 0, turns_total: 2, tokens: 0, summary: "",
      messages: [
        { id: 1, author: "owner", agent_id: null, agent_name: "", role: "", kind: "ask", text: `这个视频怎么样 ${URL_YT}`, data: {},
          task_id: null, status: "done", created_at: now, updated_at: now },
        { id: 2, author: "agent", agent_id: "claude-01", agent_name: "Claude", role: "participant", kind: "opinion", text: "",
          data: { round: 1, video_waiting: true, video_stage: "先看视频「一句话周报」：找字幕" }, task_id: null, status: "pending",
          created_at: now, updated_at: now },
      ],
    };
    mount(<BrainstormPage />, (_m, url) => {
      if (url.endsWith("/brainstorms/setup")) return { agents: [], default_agent_ids: [], max_participants: 4, max_rounds: 3, default_rounds: 2 };
      if (url.includes("/brainstorms?")) return [conv];
      if (url.endsWith("/brainstorms/5")) return conv;
      if (url.endsWith("/videos/lookup")) return [{ url: URL_YT, site: "youtube", site_name: "YouTube", video: video({ status: "running", stage: "找字幕" }) }];
      return {};
    }, calls);
    expect((await screen.findByTestId("bs-thinking")).textContent).toContain("先看视频「一句话周报」");
    const chip = await screen.findByTestId("vid-chip");
    expect(chip.textContent).toContain("一句话周报");
    expect(chip.textContent).toContain("找字幕");
    fireEvent.click(chip);
    expect(screen.getByTestId("vid-pop").textContent).toContain("讲每天只写一句话的周报");
  });

  it("opens a new discussion about a video from the videos page", async () => {
    const calls: string[] = [];
    localStorage.setItem("aiops.bs.active", "5");
    mount(<BrainstormPage />, (_m, url) => {
      if (url.endsWith("/brainstorms/setup")) return { agents: [], default_agent_ids: [], max_participants: 4, max_rounds: 3, default_rounds: 2 };
      if (url.includes("/brainstorms?")) return [];
      if (url.endsWith("/videos/lookup")) return [{ url: URL_YT, site: "youtube", site_name: "YouTube", video: video() }];
      return {};
    }, calls, `/brainstorm?topic=${encodeURIComponent(`聊聊这个视频\n${URL_YT}`)}`);
    expect(((await screen.findByTestId("bs-topic")) as HTMLTextAreaElement).value).toContain(URL_YT);
    expect((await screen.findByTestId("vid-chip")).textContent).toContain("已看懂");
  });

  it("shows the first version while the picture is looked at, and how long each step took (ADR-236)", async () => {
    const calls: string[] = [];
    const quick = video({ status: "vision", stage: "排队看画面", summary_level: "quick", times: { words: 8, quick: 41 } });
    mount(<Videos />, (_method, url) => {
      if (url.endsWith("/videos/settings")) return settings;
      if (url.endsWith("/videos")) return [quick];
      if (url.endsWith("/videos/1")) return { ...quick, transcript: "", description: "", chapters: [] };
      return {};
    }, calls, "/?id=1");
    expect((await screen.findByTestId("vp-quick")).textContent).toContain("初版");
    expect(screen.getByTestId("vp-times").textContent).toBe("用时（从开始算）：字幕 8 秒 · 初版 41 秒");
  });
});
