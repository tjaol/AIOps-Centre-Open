import { useMutation, useQueryClient } from "@tanstack/react-query";
import { App } from "antd";
import { post } from "../api/client";
import type { Task } from "../api/types";
import type { Action } from "./taskActions";

export function useTaskAction() {
  const qc = useQueryClient();
  const { message } = App.useApp();
  return useMutation({
    mutationFn: ({ id, action }: { id: number; action: Action }) => post<Task>(`/tasks/${id}/${action}`),
    onSuccess: () => qc.invalidateQueries(),
    onError: (e: Error) => message.error(e.message),
  });
}
