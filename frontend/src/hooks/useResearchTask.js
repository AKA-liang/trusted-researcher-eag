import { useCallback, useEffect, useState } from "react";
import {
  fetchResearchSnapshot,
  normalizeResearchSnapshot,
  researchApiConfig,
  sendResearchCommand,
  subscribeResearchEvents,
  updateResearchScope,
} from "../api/research.js";
import { createEmptyResearchSnapshot, demoResearchSnapshot } from "../data.js";

function applyEvent(previous, event) {
  if (event?.projection || event?.snapshot) {
    return normalizeResearchSnapshot(event, previous.taskId);
  }

  const activity = event?.activity || event?.payload?.activity;
  const runState = event?.run_state || event?.status || event?.payload?.run_state;
  return {
    ...previous,
    ...(runState ? { runState } : {}),
    activities: activity
      ? [activity, ...previous.activities.filter((item) => item.id !== activity.id)].slice(0, 8)
      : previous.activities,
  };
}

export function useResearchTask(taskIdOverride = researchApiConfig.taskId) {
  const taskId = taskIdOverride || "";
  const hasApi = researchApiConfig.available;
  const isLive = Boolean(hasApi && taskId);
  const [snapshot, setSnapshot] = useState(() =>
    isLive || hasApi ? createEmptyResearchSnapshot(taskId) : demoResearchSnapshot,
  );
  const [connectionState, setConnectionState] = useState(
    isLive ? "connecting" : hasApi ? "idle" : "demo",
  );
  const [error, setError] = useState(null);
  const [commandPending, setCommandPending] = useState(false);

  useEffect(() => {
    if (!isLive) {
      setSnapshot(hasApi ? createEmptyResearchSnapshot(taskId) : demoResearchSnapshot);
      setConnectionState(hasApi ? "idle" : "demo");
      setError(null);
      return undefined;
    }

    const controller = new AbortController();
    let disposed = false;
    let receivedLiveProjection = false;
    setSnapshot(createEmptyResearchSnapshot(taskId));
    setConnectionState("connecting");
    setError(null);

    const closeStream = subscribeResearchEvents(taskId, {
      onOpen: () => {
        if (!disposed) {
          setConnectionState("live");
          setError(null);
        }
      },
      onEvent: (event) => {
        if (!disposed) {
          if (event?.projection || event?.snapshot) receivedLiveProjection = true;
          setSnapshot((current) => applyEvent(current, event));
        }
      },
      onError: (streamError) => {
        if (!disposed) {
          setConnectionState("reconnecting");
          setError(streamError);
        }
      },
    });

    fetchResearchSnapshot(taskId, { signal: controller.signal })
      .then((next) => {
        if (!disposed && !receivedLiveProjection) setSnapshot(next);
      })
      .catch((requestError) => {
        if (!disposed && requestError.name !== "AbortError") {
          setConnectionState("error");
          setError(requestError);
        }
      });

    return () => {
      disposed = true;
      controller.abort();
      closeStream();
    };
  }, [hasApi, isLive, taskId]);

  const togglePaused = useCallback(async () => {
    const nextPaused = snapshot.runState !== "paused";
    if (!isLive) {
      setSnapshot((current) => ({
        ...current,
        runState: nextPaused ? "paused" : "running",
        statusLabel: nextPaused ? "研究已暂停" : "正在交叉验证",
      }));
      return nextPaused;
    }

    setCommandPending(true);
    try {
      const result = await sendResearchCommand(taskId, nextPaused ? "pause" : "resume");
      if (result?.projection || result?.snapshot) {
        setSnapshot(normalizeResearchSnapshot(result, taskId));
      }
      return nextPaused;
    } finally {
      setCommandPending(false);
    }
  }, [isLive, snapshot.runState, taskId]);

  const confirmScope = useCallback(
    async (selectedDimensionIds) => {
      if (!isLive) {
        setSnapshot((current) => ({
          ...current,
          scope: current.scope.map((item) => ({
            ...item,
            selected: selectedDimensionIds.includes(item.id),
          })),
        }));
        return;
      }

      setCommandPending(true);
      try {
        const result = await updateResearchScope(taskId, selectedDimensionIds);
        if (result?.projection || result?.snapshot) {
          setSnapshot(normalizeResearchSnapshot(result, taskId));
        }
      } finally {
        setCommandPending(false);
      }
    },
    [isLive, taskId],
  );

  return {
    snapshot,
    isLive,
    connectionState,
    error,
    commandPending,
    togglePaused,
    confirmScope,
  };
}
