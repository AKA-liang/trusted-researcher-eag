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

export function useResearchTask() {
  const isLive = researchApiConfig.enabled;
  const taskId = researchApiConfig.taskId;
  const [snapshot, setSnapshot] = useState(() =>
    isLive ? createEmptyResearchSnapshot(taskId) : demoResearchSnapshot,
  );
  const [connectionState, setConnectionState] = useState(isLive ? "connecting" : "demo");
  const [error, setError] = useState(null);
  const [commandPending, setCommandPending] = useState(false);

  useEffect(() => {
    if (!isLive) return undefined;

    const controller = new AbortController();
    let disposed = false;
    let receivedLiveProjection = false;
    setConnectionState("connecting");
    setError(null);

    const closeStream = subscribeResearchEvents(taskId, {
      onOpen: () => {
        if (!disposed) setConnectionState("live");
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
  }, [isLive, taskId]);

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
