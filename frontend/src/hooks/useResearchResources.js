import { useCallback, useEffect, useRef, useState } from "react";
import {
  fetchEvidenceLibrary,
  fetchResearchReport,
  fetchResearchUpdates,
  fetchTaskWorkspace,
} from "../api/research.js";

const loaders = {
  evidence: fetchEvidenceLibrary,
  updates: fetchResearchUpdates,
  report: fetchResearchReport,
  workspace: fetchTaskWorkspace,
};

const emptyResource = Object.freeze({ status: "idle", data: null, error: null });

export function useResearchResources({ isLive, taskId }) {
  const cacheRef = useRef(new Map());
  const generationRef = useRef(0);
  const [resources, setResources] = useState({});

  useEffect(() => {
    generationRef.current += 1;
    for (const entry of cacheRef.current.values()) entry.controller?.abort();
    cacheRef.current.clear();
    setResources({});
    return () => {
      generationRef.current += 1;
      for (const entry of cacheRef.current.values()) entry.controller?.abort();
    };
  }, [taskId]);

  const loadResource = useCallback(
    async (resourceName) => {
      const loader = loaders[resourceName];
      if (!loader || resourceName === "research") return null;
      if (!isLive) {
        const error = new Error("详情功能需要连接真实研究任务");
        setResources((current) => ({
          ...current,
          [resourceName]: { status: "error", data: null, error },
        }));
        return null;
      }

      const cached = cacheRef.current.get(resourceName);
      if (cached?.data) return cached.data;
      if (cached?.promise) return cached.promise;

      setResources((current) => ({
        ...current,
        [resourceName]: { status: "loading", data: current[resourceName]?.data || null, error: null },
      }));

      const controller = new AbortController();
      const generation = generationRef.current;
      const promise = loader(taskId, { signal: controller.signal })
        .then((data) => {
          if (generation !== generationRef.current) return null;
          cacheRef.current.set(resourceName, { data });
          setResources((current) => ({
            ...current,
            [resourceName]: { status: "ready", data, error: null },
          }));
          return data;
        })
        .catch((error) => {
          if (error.name === "AbortError" || generation !== generationRef.current) return null;
          cacheRef.current.delete(resourceName);
          setResources((current) => ({
            ...current,
            [resourceName]: { status: "error", data: null, error },
          }));
          throw error;
        });

      cacheRef.current.set(resourceName, { promise, controller });
      return promise;
    },
    [isLive, taskId],
  );

  return {
    resources,
    getResource: (name) => resources[name] || emptyResource,
    loadResource,
  };
}
