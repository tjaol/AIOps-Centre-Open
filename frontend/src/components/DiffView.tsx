export interface DiffLine { kind: "add" | "del" | "hunk" | "file" | "ctx"; text: string }

export function parseDiff(diff: string): DiffLine[] {
  return diff.split("\n").map((text) => {
    if (text.startsWith("+++") || text.startsWith("---") || text.startsWith("diff --git")) return { kind: "file", text };
    if (text.startsWith("@@")) return { kind: "hunk", text };
    if (text.startsWith("+")) return { kind: "add", text };
    if (text.startsWith("-")) return { kind: "del", text };
    return { kind: "ctx", text };
  });
}

const STYLE: Record<DiffLine["kind"], React.CSSProperties> = {
  add: { background: "rgba(46,160,67,0.18)", color: "#7ee787" },
  del: { background: "rgba(248,81,73,0.18)", color: "#ffa198" },
  hunk: { color: "#79c0ff" },
  file: { color: "#d2a8ff", fontWeight: 600 },
  ctx: { color: "#c9d1d9" },
};

export function DiffView({ diff }: { diff: string }) {
  if (!diff.trim()) return <div style={{ opacity: 0.6 }}>—</div>;
  return (
    <pre data-testid="diff" style={{ background: "#0d1117", padding: 12, borderRadius: 6, whiteSpace: "pre-wrap", overflowWrap: "anywhere", fontSize: 12, margin: 0 }}>
      {parseDiff(diff).map((l, i) => (
        <div key={i} className={`diff-${l.kind}`} style={STYLE[l.kind]}>{l.text || " "}</div>
      ))}
    </pre>
  );
}
