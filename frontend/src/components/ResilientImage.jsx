import {
  cloneElement,
  isValidElement,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

const RETRY_DELAY_MS = 700;

function retrySource(source, attempt) {
  if (!attempt) return source;
  const separator = source.includes("?") ? "&" : "?";
  return `${source}${separator}image-retry=${attempt}`;
}

export function ResilientImage({
  src,
  alt = "",
  className,
  fallback = null,
  retryDelay = RETRY_DELAY_MS,
  onError,
  onLoad,
  ...imageProps
}) {
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState("loading");
  const retryTimer = useRef(null);
  const reportedUnavailable = useRef(false);
  const resolvedSource = useMemo(() => retrySource(src, attempt), [attempt, src]);

  useEffect(() => {
    setAttempt(0);
    setStatus("loading");
    reportedUnavailable.current = false;
    return () => {
      if (retryTimer.current !== null) window.clearTimeout(retryTimer.current);
    };
  }, [src]);

  const handleError = (event) => {
    onError?.(event);
    if (attempt === 0) {
      if (retryTimer.current !== null) return;
      setStatus("retrying");
      retryTimer.current = window.setTimeout(() => {
        retryTimer.current = null;
        setAttempt(1);
        setStatus("loading");
      }, retryDelay);
      return;
    }

    setStatus("unavailable");
    if (!reportedUnavailable.current) {
      reportedUnavailable.current = true;
      console.warn(`[ui.asset] Image unavailable after retry: ${src}`);
    }
  };

  const fallbackElement = isValidElement(fallback)
    ? cloneElement(fallback, {
        "data-image-fallback": status,
        "aria-hidden": "true",
      })
    : fallback
      ? <span data-image-fallback={status} aria-hidden="true">{fallback}</span>
      : null;

  return (
    <>
      {status === "retrying" || status === "unavailable" ? fallbackElement : null}
      <img
        {...imageProps}
        className={className}
        src={resolvedSource}
        alt={alt}
        data-image-state={status}
        onLoad={(event) => {
          setStatus("loaded");
          onLoad?.(event);
        }}
        onError={handleError}
      />
    </>
  );
}
