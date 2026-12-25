import { readFileSync } from "node:fs";
import { resolve } from "node:path";

/** ADR-240: every word the extension shows has its English, so a new Chinese one cannot be forgotten. */

const read = (name: string) => readFileSync(resolve("../browser-extension", name), "utf8");
const SCRIPTS = ["panel.js", "films.js", "api.js", "voice.js", "mic.js"];
const han = /[\u4e00-\u9fff]/;
// eslint-disable-next-line no-new-func
const EN = new Function(read("en.js").replace("export const EN =", "return"))() as Record<string, string>;
const code = (name: string) => read(name).split("\n").filter((l) => !/^\s*(\/\/|\*|\/\*)/.test(l)).join("\n").replace(/ \/\/ .*$/gm, "");

describe("the extension in English", () => {
  it("translates every t(…) and every word of the pages", () => {
    const used = SCRIPTS.flatMap((f) => [...code(f).matchAll(/\bt\("((?:[^"\\]|\\.)*)"/g)].map((m) => m[1]));
    const html = (read("panel.html") + read("mic.html")).replace(/<option value="zh">中文<\/option>/g, "");
    const page = [...html.matchAll(/>([^<>]+)</g), ...html.matchAll(/(?:aria-label|title)="([^"]*)"/g)].map((m) => m[1].trim()).filter((w) => han.test(w));
    expect(used.length).toBeGreaterThan(50);
    expect([...used, ...page].filter((w) => !EN[w])).toEqual([]);
  });

  it("shows no Chinese outside t(…), except what is written for the agents", () => {
    const left = SCRIPTS.flatMap((f) => code(f).replace(/\bt\("(?:[^"\\]|\\.)*"/g, "").split("\n").filter((l) => han.test(l)));
    expect(left.filter((l) => !l.includes("主人"))).toEqual([]);
  });

  it("keeps the {names} that are filled in, and is English", () => {
    for (const [zh, en] of Object.entries(EN)) {
      expect((en.match(/\{\w+\}/g) ?? []).sort()).toEqual((zh.match(/\{\w+\}/g) ?? []).sort());
      // the platform's own button and script keep their names
      expect(han.test(en.replace("(允许)", "").replace("安全重建.cmd", "")), en).toBe(false);
    }
  });
});
