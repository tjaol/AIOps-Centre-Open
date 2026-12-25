import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { getToken, wsUrl } from "../api/client";
import type { TaskEvent } from "../api/types";
import { setAsleep, setRest } from "./idle";
import { liveRefresher, scopesOf } from "./liveKeys";

/** Subscribes to the event WebSocket. An event makes the queries it touches stale (liveKeys.ts, ADR-229), so
 * pages re-read the database. On disconnect it reconnects from the last seen event id
 * (the server backfills from Postgres), so nothing is lost.
 *
 * ADR-193: the server also sends {"event_type": "data.changed"} when something changed without a task event
 * (a task deleted, a project or setting edited, an agent's health, a chat message), with the parts that did. While the socket is
 * down, pages are re-read every 15 seconds so the numbers never sit still. */
export function useLiveEvents(projectId?: number, onEvent?: (ev: TaskEvent) => void): boolean {
  const qc = useQueryClient();
  const [online, setOnline] = useState(false);
  const cursor = useRef(0);
  // Latest callback, read at message time, so the socket is not reopened when it changes.
  const handler = useRef(onEvent);
  handler.current = onEvent;

  useEffect(() => {
    let ws: WebSocket | null = null;
    let closed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresher = liveRefresher(qc);
    let opened = 0;

    const connect = async () => {
      if (cursor.current === 0) {
        // Start from "now": pages load history themselves; the socket only signals changes.
        try {
          const res = await fetch("/api/v1/events/cursor", { headers: { Authorization: `Bearer ${getToken()}` } });
          if (res.ok) cursor.current = (await res.json()).latest_id ?? 0;
        } catch { /* offline: start from 0 */ }
      }
      if (closed) return;
      const path = projectId ? `/ws/projects/${projectId}` : "/ws/all";
      // The token goes in the first message, never in the URL (URLs are written to access logs, ADR-058).
      const sock = new WebSocket(wsUrl(`${path}?after_id=${cursor.current}`));
      ws = sock;
      sock.onopen = () => { sock.send(JSON.stringify({ token: getToken() })); setOnline(true);
        // Back after a gap: changes without a task event were not announced. The first time only what waits for a
        // person is read again: a question asked between the page's own read and this moment would show late.
        refresher.push([opened++ ? "all" : "talk"]);
      };
      ws.onmessage = (msg) => {
        const ev = JSON.parse(msg.data) as TaskEvent;
        // ADR-254: the platform rests or is in use again; nothing on the page changed (an older server says no `quiet`)
        if (ev.event_type === "idle") {
          const rest = ev as unknown as { asleep?: boolean; quiet?: boolean };
          setRest(Boolean(rest.asleep), Boolean(rest.quiet));
          return;
        }
        if (ev.event_id > cursor.current) handler.current?.(ev);
        cursor.current = Math.max(cursor.current, ev.event_id);
        refresher.push(scopesOf(ev));
      };
      ws.onclose = () => {
        setOnline(false);
        setAsleep(false);
        if (!closed) timer = setTimeout(connect, 2000);
      };
    };
    void connect();
    return () => {
      closed = true;
      clearTimeout(timer);
      refresher.stop();
      ws?.close();
    };
  }, [projectId, qc]);

  useEffect(() => {
    if (online) return;
    const poll = setInterval(() => void qc.invalidateQueries(), OFFLINE_POLL_MS);
    return () => clearInterval(poll);
  }, [online, qc]);

  return online;
}

export const OFFLINE_POLL_MS = 15_000;
