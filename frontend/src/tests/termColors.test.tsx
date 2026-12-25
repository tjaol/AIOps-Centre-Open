import { colorPlain, TermColorizer } from "../components/termColors";

/** Terminal syntax colour (ADR-208): plain output gets colour in the browser; text and programs' own colours are kept. */
const strip = (s: string) => s.replace(/\x1b\[[0-9;]*m/g, "");

describe("terminal colours", () => {
  it("colours a conda root prompt on Ubuntu and a macOS zsh prompt", () => {
    const ubuntu = colorPlain("(base) root@gpu-server:~# ", true);
    expect(ubuntu).toContain("\x1b[35m(base) ");
    expect(ubuntu).toContain("\x1b[1;31mroot@gpu-server");     // root is red
    expect(ubuntu).toContain("\x1b[1;34m~");
    expect(ubuntu).toContain("\x1b[1;33m#");
    expect(strip(ubuntu)).toBe("(base) root@gpu-server:~# ");
    const mac = colorPlain("alex@Mac-mini ~ % ", true);
    expect(mac).toContain("\x1b[1;32malex@Mac-mini");
    expect(mac).toContain("\x1b[1;33m%");
    expect(colorPlain("not a prompt root@x:~# here", false)).not.toContain("\x1b[1;31mroot");
  });

  it("colours URLs, IPs, paths and error / warning / success words without changing the text", () => {
    const line = " * Docs: https://help.ubuntu.com from 100.101.102.103 see /var/log/apt/history.log: Permission denied, warning, done";
    const out = colorPlain(line, false);
    expect(out).toContain("\x1b[4;36mhttps://help.ubuntu.com\x1b[0m");
    expect(out).toContain("\x1b[35m100.101.102.103\x1b[0m");
    expect(out).toContain("\x1b[34m/var/log/apt/history.log\x1b[0m");
    expect(out).toContain("\x1b[1;31mdenied\x1b[0m");
    expect(out).toContain("\x1b[33mwarning\x1b[0m");
    expect(out).toContain("\x1b[32mdone\x1b[0m");
    expect(strip(out)).toBe(line);
    expect(colorPlain("version 22.04.5 and unknown words", false)).toBe("version 22.04.5 and unknown words");
  });

  it("keeps escape sequences whole across chunks and leaves programs' own colours and full-screen apps alone", () => {
    const c = new TermColorizer();
    const stream = ["Last login: Mon\r\n\x1b[?2004h(base) ro", "ot@gpu-server:~# ", "\x1b]0;tit", "le\x07ls\r\n",
      "\x1b[01;34mdir\x1b[0m  failed\r\n", "error\r\n", "\x1b[?1049h", "error in vim", "\x1b[?1049l", "error\r\n"];
    const out = stream.map((s) => c.push(s)).join("");
    expect(strip(out)).toBe(strip(stream.join("")));
    expect(out).toContain("\x1b]0;title\x07");
    expect(out).toContain("\x1b[01;34mdir\x1b[0m  failed\r\n");       // a line the program coloured is left as is
    expect(out).toContain("\x1b[1;31merror\x1b[0m\r\n");              // the next plain line is coloured
    expect(out).toContain("error in vim");
    expect(out).not.toContain("\x1b[1;31merror\x1b[0m in vim");
    expect(out.endsWith("\x1b[1;31merror\x1b[0m\r\n")).toBe(true);   // back from vim, colour again
    c.reset();
    expect(c.push("root@h:/srv$ ")).toContain("\x1b[1;31mroot@h");
  });
});

describe("logs on the pages", () => {
  it("shows a log's own colours instead of raw escape bytes and colours plain lines", async () => {
    const { render } = await import("@testing-library/react");
    const { LogView } = await import("../components/LogView");
    const { container } = render(<LogView text={"\x1b[31mFAILED\x1b[0m test_x\n\x1b[?25lsee /var/log/ci.log\nok"} testId="log" />);
    const pre = container.querySelector("pre")!;
    expect(pre.textContent).toBe("FAILED test_x\nsee /var/log/ci.log\nok");
    const spans = Array.from(pre.querySelectorAll("span"));
    expect(spans.find((s) => s.textContent === "FAILED")?.getAttribute("style")).toContain("color");
    expect(spans.find((s) => s.textContent === "/var/log/ci.log")).toBeTruthy();
    expect(spans.find((s) => s.textContent === "ok")).toBeTruthy();
  });
});
