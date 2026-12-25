// The agents' Markdown as page elements. Text is only ever set with textContent, links are http(s) only: an answer
// may quote a web page, so nothing in it can become markup or a script here.

const INLINE = /(`[^`\n]+`)|\*\*([^\n]+?)\*\*|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>()"'，。；、（）【】《》「」]+)|(?<![\w=])==(?=[^\s=])([^\n]+?)(?<=[^\s=])==(?![\w=])|(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])/g;

function link(href, label) {
  const a = document.createElement("a");
  a.href = href; a.target = "_blank"; a.rel = "noreferrer"; a.textContent = label;
  return a;
}

// ADR-247: "**结论：** …" at the start of a line is a label and gets its own colour (as in the platform's richText.ts)
function bold(words, before, after) {
  const b = make("strong", words);
  if (!before.trim() && words.length <= (/[:：]\s*$/.test(words) || /^\s*[:：]/.test(after) ? 24 : 12)) b.className = "label";
  return b;
}

function inline(el, text) {
  let at = 0;
  for (const m of text.matchAll(INLINE)) {
    if (m.index > at) el.append(text.slice(at, m.index));
    if (m[1]) { const c = document.createElement("code"); c.textContent = m[1].slice(1, -1); el.append(c); }
    else if (m[2]) el.append(bold(m[2], text.slice(0, m.index), text.slice(m.index + m[0].length)));
    else if (m[3]) el.append(link(m[4], m[3]));
    else if (m[5]) el.append(link(m[5], m[5]));
    else el.append(m[6] ? make("mark", m[6]) : make("em", m[7]));
    at = m.index + m[0].length;
  }
  if (at < text.length) el.append(text.slice(at));
  return el;
}

const make = (tag, text) => inline(document.createElement(tag), text);
const cells = (line) => line.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());

export function markdown(source) {
  const out = document.createDocumentFragment();
  const lines = String(source || "").split("\n");
  let para = [];
  let list = null;
  const flush = () => {
    if (!para.length) return;
    const p = document.createElement("p");
    para.forEach((l, i) => { if (i) p.append(document.createElement("br")); inline(p, l); });
    out.append(p); para = [];
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^\s*```/.test(line)) {
      flush(); list = null;
      const code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      const pre = document.createElement("pre"); pre.textContent = code.join("\n"); out.append(pre);
      continue;
    }
    const item = /^(\s*)([-*•]|\d+[.)、])\s+(.*)$/.exec(line);
    if (item) {
      flush();
      const tag = /\d/.test(item[2]) ? "OL" : "UL";
      if (list?.tagName !== tag && !item[1]) list = null;
      if (!list) { list = document.createElement(tag); if (tag === "OL") list.start = parseInt(item[2], 10); out.append(list); }
      const li = make("li", item[3]);
      if (item[1].length >= 2) li.className = "sub";
      list.append(li);
      continue;
    }
    if (!line.trim()) { flush(); if (!/^\s*([-*•]|\d+[.)、])\s/.test(lines[i + 1] || "")) list = null; continue; }
    list = null;
    const head = /^(#{1,6})\s+(.*)$/.exec(line);
    if (head) { flush(); out.append(make(head[1].length < 3 ? "h3" : "h4", head[2])); continue; }
    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) { flush(); out.append(document.createElement("hr")); continue; }
    if (/^\s*>/.test(line)) { flush(); out.append(make("blockquote", line.replace(/^\s*>\s?/, ""))); continue; }
    if (line.includes("|") && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1] || "")) {
      flush();
      const table = document.createElement("table");
      const row = (l, tag) => { const tr = document.createElement("tr"); cells(l).forEach((c) => tr.append(make(tag, c))); table.append(tr); };
      row(line, "th");
      for (i += 2; i < lines.length && lines[i].includes("|"); i++) row(lines[i], "td");
      i--;
      const wrap = document.createElement("div"); wrap.className = "table"; wrap.append(table); out.append(wrap);
      continue;
    }
    para.push(line);
  }
  flush();
  return out;
}
