import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { App, Button, Checkbox, Input, Modal, Space } from "antd";
import { useNavigate } from "react-router-dom";
import { post } from "../api/client";
import type { Task } from "../api/types";
import { useI18n } from "../locales/i18n";

/** Body of a follow-up task: the new instruction plus a pointer back to the original. */
export function followUpBody(task: Task, instruction: string, challenge: boolean) {
  const text = instruction.trim();
  return {
    project_id: task.project_id,
    title: `${text.split("\n")[0].slice(0, 80)} (#${task.id})`,
    description: `${text}\n\n— follow-up of #${task.id} “${task.title}”\n${task.description}`.trim(),
    acceptance_criteria: task.acceptance_criteria,
    priority: task.priority,
    // Only wait on the original when it actually finished; a failed/cancelled original would block forever.
    depends_on: task.state === "completed" ? [task.id] : [],
    developer_agent_id: task.developer_agent_id,
    reviewer_agent_id: task.reviewer_agent_id,
    submit: true,
    metadata_json: { source: "follow_up", follow_up_of: task.id, ...(challenge ? { challenge: true } : {}) },
  };
}

export function FollowUpButton({ task }: { task: Task }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const nav = useNavigate();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [challenge, setChallenge] = useState(true);
  const send = useMutation({
    mutationFn: async () => {
      const created = await post<Task>("/tasks", followUpBody(task, text, challenge));
      await post(`/tasks/${created.id}/start`);
      return created;
    },
    onSuccess: (created) => {
      setOpen(false); setText("");
      message.success(t("followUp.sent").replace("{id}", String(created.id)));
      qc.invalidateQueries();
      nav(`/tasks/${created.id}`);
    },
    onError: (e: Error) => { message.error(e.message); qc.invalidateQueries(); },
  });
  return (
    <>
      <Button size="small" type="primary" ghost data-testid="follow-up" onClick={() => setOpen(true)}>{t("followUp.button")}</Button>
      <Modal open={open} title={t("followUp.title").replace("{id}", String(task.id))} onCancel={() => setOpen(false)}
             okText={t("followUp.send")} okButtonProps={{ disabled: !text.trim(), loading: send.isPending, "data-testid": "follow-up-send" } as never}
             onOk={() => send.mutate()} destroyOnClose>
        <Space direction="vertical" style={{ width: "100%" }}>
          <Input.TextArea data-testid="follow-up-input" autoSize={{ minRows: 3, maxRows: 10 }} value={text}
                          placeholder={t("followUp.placeholder")} onChange={(e) => setText(e.target.value)} />
          <Checkbox checked={challenge} onChange={(e) => setChallenge(e.target.checked)}>{t("cmd.challenge")}</Checkbox>
        </Space>
      </Modal>
    </>
  );
}
