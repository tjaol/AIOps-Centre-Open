import { DownloadOutlined } from "@ant-design/icons";
import { App, Button, Card, Segmented, Space, Typography } from "antd";
import { memo, useMemo, useState } from "react";
import Markdown from "react-markdown";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkCjkStrikethrough from "remark-cjk-friendly-gfm-strikethrough";
import remarkGfm from "remark-gfm";
import { download } from "../api/client";
import type { Deliverables } from "../api/types";
import { rehypeCode, rehypeRich, remarkCjkLinks } from "../features/richText";
import { useI18n } from "../locales/i18n";
import "../markdown.css";

export const isMarkdown = (path: string) => /\.(md|markdown)$/i.test(path);
export const baseName = (path: string) => path.split("/").pop() ?? path;

/** Only http(s) and mailto links survive; anything else (javascript:, data:, file:) is dropped. */
export function safeUrl(url: string): string {
  return /^(https?:|mailto:|#)/i.test(url.trim()) ? url : "";
}

// ADR-247: without the CJK plugins "**结论。**然后" shows its asterisks: CommonMark does not end bold there.
const REMARK = [remarkGfm, remarkCjkFriendly, remarkCjkStrikethrough, remarkCjkLinks];

/** Agent-written Markdown, in colour (ADR-247). Raw HTML is not rendered (react-markdown escapes it); links open in a
 * new tab. Memoized: typing in the box under a long discussion must not draw every answer again. */
export const MarkdownView = memo(function MarkdownView({ text }: { text: string }) {
  const { t } = useI18n();
  const rehype = useMemo((): React.ComponentProps<typeof Markdown>["rehypePlugins"] => [rehypeCode, [rehypeRich, { alerts: {
    note: t("md.note"), tip: t("md.tip"), important: t("md.important"), warning: t("md.warning"), caution: t("md.caution") } }]], [t]);
  return (
    <div className="markdown-body" data-testid="markdown">
      <Markdown remarkPlugins={REMARK} rehypePlugins={rehype} urlTransform={safeUrl}
                components={{ a: ({ node: _node, href, children, ...props }) => href
                                ? <a {...props} href={href} target="_blank" rel="noopener noreferrer nofollow">{children}</a>
                                : <span>{children}</span>,
                              img: ({ alt }) => <span>[{alt || "image"}]</span> }}>
        {text}
      </Markdown>
    </div>
  );
});

function FileCard({ file }: { file: Deliverables["files"][number] }) {
  const { t } = useI18n();
  const md = isMarkdown(file.path) && !file.binary;
  const [mode, setMode] = useState<"rendered" | "source">(md ? "rendered" : "source");
  return (
    <Card size="small" title={<code>{file.path}</code>} extra={
      <Space>
        {md && <Segmented size="small" value={mode} onChange={(v) => setMode(v as "rendered" | "source")}
                          options={[{ label: t("deliverable.rendered"), value: "rendered" }, { label: t("deliverable.source"), value: "source" }]} />}
        {!file.truncated && !file.binary && <Button size="small" icon={<DownloadOutlined />}
                                    onClick={() => download(baseName(file.path), { text: file.content, type: md ? "text/markdown;charset=utf-8" : undefined })}>
          {t("deliverable.download")}</Button>}
      </Space>}>
      {file.truncated && <Typography.Paragraph type="warning">{t("deliverable.truncated")}</Typography.Paragraph>}
      {file.binary ? <Typography.Text type="secondary">{t("deliverable.binary")}</Typography.Text> : mode === "rendered"
        ? <MarkdownView text={file.content} />
        : <pre style={{ whiteSpace: "pre-wrap", fontSize: 13, margin: 0 }}>{file.content}</pre>}
    </Card>
  );
}

export function DeliverablesView({ taskId, data }: { taskId: number; data: Deliverables | undefined }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const files = data?.files ?? [];
  return (
    <Space direction="vertical" style={{ width: "100%" }} data-testid="deliverables">
      {files.length === 0 && <Typography.Text type="secondary">{t("empty")}</Typography.Text>}
      {files.length > 0 && (
        <Button icon={<DownloadOutlined />} data-testid="deliverables-zip"
                onClick={() => download(`task-${taskId}-deliverables.zip`, { path: `/tasks/${taskId}/deliverables.zip` })
                  .catch((e: Error) => message.error(e.message))}>
          {t("deliverable.downloadAll")}</Button>)}
      {files.map((f) => <FileCard key={f.path} file={f} />)}
    </Space>
  );
}
