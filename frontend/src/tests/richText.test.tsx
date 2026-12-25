import { readFileSync } from "node:fs";
import { render } from "@testing-library/react";
import { MarkdownView } from "../components/Deliverables";

/** ADR-247: the agents' Markdown in colour, and bold next to Chinese punctuation. */
const draw = (text: string) => render(<MarkdownView text={text} />).container.querySelector(".markdown-body") as HTMLElement;
const all = (box: HTMLElement, css: string) => [...box.querySelectorAll(css)].map((n) => n.textContent);

describe("agents' Markdown", () => {
  it("ends bold, italic and strikethrough at Chinese punctuation (the owner's screenshot)", () => {
    const box = draw("**结论:#46 的失败是额度问题,不是方案本身有问题。**我没有重新检查机器。\n\n前面**“引号”**后面，*（斜体）*后面，~~删掉。~~后面");
    expect(all(box, "strong")).toEqual(["结论:#46 的失败是额度问题,不是方案本身有问题。", "“引号”"]);
    expect(all(box, "em")).toEqual(["（斜体）"]);
    expect(all(box, "del")).toEqual(["删掉。"]);
    expect(box.textContent).not.toMatch(/[*~]/);
  });

  it("tells a lead-in label from stressed words", () => {
    const box = draw("**结论** 先不换\n\n- **失败原因:** 额度\n- **共识**：都同意\n- 这里 **很重要** 的\n- **没有证据表明模型已下载或已跑通。** 改动里只有脚本");
    expect(all(box, "strong.md-label")).toEqual(["结论", "失败原因:", "共识"]);
    expect(all(box, "strong:not(.md-label)")).toEqual(["很重要", "没有证据表明模型已下载或已跑通。"]);
    expect(box.querySelector("strong .md-bad")).toBeNull();
  });

  it("colours status words, task numbers and quantities, not their opposites", () => {
    const box = draw("任务 #46 失败，测试全部通过，有风险。用了 5 小时、38 GB。\n\n评审不通过；tests passed");
    expect(all(box, ".md-ref")).toEqual(["#46"]);
    expect(all(box, ".md-bad")).toEqual(["失败", "不通过"]);
    expect(all(box, ".md-good")).toEqual(["测试全部通过", "passed"]);
    expect(all(box, ".md-warn")).toEqual(["风险"]);
    expect(all(box, ".md-num")).toEqual(["5 小时", "38 GB"]);
    const plain = draw("代码没有报错。是否成功还不知道。通过 SSH 连接。如果失败就重试。没有风险。It did not pass, no errors. 没有证据显示新增测试全部通过");
    expect(plain.querySelector(".md-bad, .md-good")).toBeNull();
    expect(all(plain, ".md-warn")).toEqual(["没有证据"]);
    expect(all(draw("**评审为什么不通过:** 仍然 changes_requested"), ".md-warn")).toEqual(["changes_requested"]);
    // the clause goes on across bold and code
    expect(draw("没有 **任何** `x` 报错").querySelector(".md-bad")).toBeNull();
  });

  it("highlights ==words== but leaves comparisons alone", () => {
    const box = draw("先做 ==备份==，再 ==重建 **两次**==。如果 a == b 或 a==b、c==d");
    expect(all(box, "mark")).toEqual(["备份", "重建 两次"]);
    expect(box.querySelector("mark strong")).toHaveTextContent("两次");
    expect(box.textContent).toContain("a == b 或 a==b、c==d");
  });

  it("draws GitHub's note boxes", () => {
    const box = draw("> [!WARNING]\n> 先备份\n\n> 普通引用");
    expect(box.querySelector(".md-alert-warning")?.textContent?.replace(/\s/g, "")).toBe("注意先备份");
    expect(box.querySelectorAll("blockquote")).toHaveLength(2);
    expect(box.querySelectorAll(".md-alert")).toHaveLength(1);
  });

  it("colours code by its language and leaves its text as it was", () => {
    const code = "def f():\n    return 'failed'  # 失败";
    const box = draw(`\`\`\`python\n${code}\n\`\`\`\n\n\`\`\`\nplain 失败\n\`\`\`\n\n\`失败 #1\``);
    expect(all(box, ".hljs-keyword")).toEqual(["def", "return"]);
    expect(box.querySelector("pre")?.textContent).toBe(`${code}\n`);
    expect(box.querySelector(".md-bad, .md-ref")).toBeNull();
  });

  it("ends a bare link at Chinese punctuation, and stays safe", () => {
    const box = draw("见 https://example.com/a。然后看\n\n[x](javascript:alert(1)) <img src=x onerror=alert(1)>");
    expect([...box.querySelectorAll("a")].map((a) => [a.getAttribute("href"), a.textContent])).toEqual([["https://example.com/a", "https://example.com/a"]]);
    expect(box.textContent).toContain("https://example.com/a。然后看");
    expect(box.querySelector("img, script")).toBeNull();
  });

  it("every text colour reads well on the dark panels (7:1)", () => {
    const css = readFileSync("src/markdown.css", "utf8");
    const lum = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
      .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)).reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
    const colours = [...css.matchAll(/--md-[\w]+: (#[0-9a-f]{6})/g)].map((m) => m[1]);
    expect(colours.length).toBeGreaterThan(9);
    for (const c of colours) expect((lum(c) + 0.05) / (lum("#121a28") + 0.05), c).toBeGreaterThanOrEqual(7);
  });
});
