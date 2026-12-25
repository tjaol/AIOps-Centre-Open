import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert, Breadcrumb, Button, List, Modal, Typography } from "antd";
import { api } from "../api/client";
import type { BrowseResult } from "../api/types";
import { useI18n } from "../locales/i18n";

/** "Browse" for a project's own folder (ADR-125): walks the folders the api can see on this computer. */
export function FolderBrowser({ open, start, onPick, onClose }: {
  open: boolean; start?: string; onPick: (path: string, hostPath: string) => void; onClose: () => void;
}) {
  const { t } = useI18n();
  const [path, setPath] = useState(start ?? "");
  const { data, error, isFetching } = useQuery({
    queryKey: ["browse", path], enabled: open,
    queryFn: () => api<BrowseResult>(`/projects/browse?path=${encodeURIComponent(path)}`),
  });
  const parts = path ? path.split("/") : [];
  return (
    <Modal open={open} title={t("project.browseTitle")} onCancel={onClose} width={640}
           okText={t("project.browseChoose")} okButtonProps={{ disabled: !data?.enabled || !path }}
           onOk={() => data && onPick(data.path, data.host_path)}>
      {data && !data.enabled && <Alert type="warning" showIcon message={t("project.browseOff")} />}
      {error && <Alert type="error" showIcon message={(error as Error).message} style={{ marginBottom: 8 }} />}
      {data?.enabled && (
        <>
          <Breadcrumb style={{ marginBottom: 8 }} items={[
            { title: <a onClick={() => setPath("")}>{t("project.browseRoot")}</a> },
            ...parts.map((name, i) => ({ title: <a onClick={() => setPath(parts.slice(0, i + 1).join("/"))}>{name}</a> })),
          ]} />
          <Typography.Paragraph copyable={{ text: data.host_path }} style={{ fontFamily: "monospace", fontSize: 12 }}>
            {data.host_path}
          </Typography.Paragraph>
          <List size="small" bordered loading={isFetching} style={{ maxHeight: 360, overflow: "auto" }}
                locale={{ emptyText: t("project.browseEmpty") }}
                dataSource={data.dirs}
                header={data.parent !== null ? <Button size="small" type="link" onClick={() => setPath(data.parent ?? "")}>⬑ ..</Button> : undefined}
                renderItem={(d) => (
                  <List.Item style={{ cursor: "pointer" }} onClick={() => setPath(d.path)} data-testid={`browse-dir-${d.name}`}>
                    📁 {d.name}
                  </List.Item>)} />
          <Typography.Paragraph type="secondary" style={{ marginTop: 8 }}>{t("project.browseHint")}</Typography.Paragraph>
        </>
      )}
    </Modal>
  );
}
