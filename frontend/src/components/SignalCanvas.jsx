import { useEffect, useRef } from "react";

const incoming = [0.14, 0.31, 0.5, 0.69, 0.86];
const outgoing = [
  { y: 0.21, color: "#1687ff" },
  { y: 0.42, color: "#8b63ff" },
  { y: 0.63, color: "#74829c" },
  { y: 0.82, color: "#ffab3d" },
];

function pointOnCurve(start, control1, control2, end, t) {
  const mt = 1 - t;
  return {
    x:
      mt ** 3 * start.x +
      3 * mt ** 2 * t * control1.x +
      3 * mt * t ** 2 * control2.x +
      t ** 3 * end.x,
    y:
      mt ** 3 * start.y +
      3 * mt ** 2 * t * control1.y +
      3 * mt * t ** 2 * control2.y +
      t ** 3 * end.y,
  };
}

function drawCurve(ctx, curve, color, alpha, width = 1) {
  ctx.beginPath();
  ctx.moveTo(curve.start.x, curve.start.y);
  ctx.bezierCurveTo(
    curve.c1.x,
    curve.c1.y,
    curve.c2.x,
    curve.c2.y,
    curve.end.x,
    curve.end.y,
  );
  ctx.strokeStyle = color;
  ctx.globalAlpha = alpha;
  ctx.lineWidth = width;
  ctx.stroke();
}

export function SignalCanvas({ paused, activeStream }) {
  const canvasRef = useRef(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    const container = canvas.parentElement;
    const context = canvas.getContext("2d");
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let width = 0;
    let height = 0;
    let frame = 0;
    let animationFrame = 0;
    let sourceAnchors = [];
    let outcomeAnchors = [];
    let prismAnchor = null;

    const resize = () => {
      const rect = container.getBoundingClientRect();
      const ratio = Math.min(window.devicePixelRatio || 1, 2);
      width = rect.width;
      height = rect.height;
      canvas.width = Math.max(1, Math.round(width * ratio));
      canvas.height = Math.max(1, Math.round(height * ratio));
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      sourceAnchors = [...container.querySelectorAll(".source-lane")].map((lane) => {
        const laneRect = lane.getBoundingClientRect();
        return laneRect.top - rect.top + laneRect.height / 2;
      });
      outcomeAnchors = [...container.querySelectorAll(".outcome-icon")].map((icon) => {
        const iconRect = icon.getBoundingClientRect();
        return iconRect.top - rect.top + iconRect.height / 2;
      });
      const prism = container.querySelector(".prism-core");
      if (prism) {
        const prismRect = prism.getBoundingClientRect();
        prismAnchor = {
          x: prismRect.left - rect.left + prismRect.width / 2,
          y: prismRect.top - rect.top + prismRect.height / 2,
          halfWidth: prismRect.width * 0.3,
        };
      }
    };

    const draw = () => {
      context.clearRect(0, 0, width, height);
      const compact = width <= 560;
      const centerX = compact ? width * 0.5 : prismAnchor?.x ?? width * 0.49;
      const centerY = compact
        ? Math.min(height * 0.29, 156)
        : prismAnchor?.y ?? height * 0.52;
      const prismHalfWidth = compact
        ? Math.min(86, width * 0.22)
        : Math.min(148, prismAnchor?.halfWidth ?? width * 0.12);
      const leftEndX = centerX - prismHalfWidth;
      const rightStartX = centerX + prismHalfWidth;
      context.globalCompositeOperation = "lighter";

      for (let dust = 0; dust < 42; dust += 1) {
        const x = ((dust * 83.37 + frame * 0.035) % Math.max(width, 1));
        const y = (dust * 47.19) % Math.max(height, 1);
        const twinkle = 0.12 + ((Math.sin(frame * 0.012 + dust) + 1) * 0.08);
        context.beginPath();
        context.arc(x, y, dust % 5 === 0 ? 1.1 : 0.6, 0, Math.PI * 2);
        context.fillStyle = dust % 7 === 0 ? "#8f6dff" : "#4aaeff";
        context.globalAlpha = twinkle;
        context.fill();
      }

      incoming.forEach((ratio, streamIndex) => {
        const isActive = activeStream == null || activeStream === streamIndex;
        const startY = compact
          ? centerY + (streamIndex - 2) * 34
          : sourceAnchors[streamIndex] ?? height * ratio;
        const curve = {
          start: { x: 8, y: startY },
          c1: { x: width * 0.19, y: startY },
          c2: {
            x: width * 0.35,
            y: compact ? centerY + (streamIndex - 2) * 9 : centerY + (ratio - 0.5) * 38,
          },
          end: { x: leftEndX, y: centerY },
        };
        drawCurve(context, curve, "#1687ff", isActive ? 0.17 : 0.035, isActive ? 1.2 : 0.7);

        for (let strand = 0; strand < 10; strand += 1) {
          const strandCurve = {
            ...curve,
            start: { ...curve.start, y: curve.start.y + (strand - 4.5) * 7 },
            c1: { ...curve.c1, y: curve.c1.y + (strand - 4.5) * 9 },
          };
          drawCurve(context, strandCurve, "#48b9ff", isActive ? 0.1 : 0.018, 0.68);
        }

        const speed = 0.0017 + streamIndex * 0.00013;
        const particleCount = reducedMotion ? 5 : 30;
        for (let particle = 0; particle < particleCount; particle += 1) {
          const base = particle / particleCount;
          const t = reducedMotion ? base : (base + frame * speed + streamIndex * 0.13) % 1;
          const point = pointOnCurve(curve.start, curve.c1, curve.c2, curve.end, t);
          const trail = pointOnCurve(
            curve.start,
            curve.c1,
            curve.c2,
            curve.end,
            Math.max(0, t - 0.035),
          );
          context.beginPath();
          context.moveTo(trail.x, trail.y);
          context.lineTo(point.x, point.y);
          context.strokeStyle = "#64ccff";
          context.globalAlpha = isActive ? 0.34 + t * 0.5 : 0.06;
          context.lineWidth = 0.8 + t * 1.5;
          context.stroke();
          context.beginPath();
          context.arc(point.x, point.y, 0.8 + t * 1.5, 0, Math.PI * 2);
          context.fillStyle = "#b8e8ff";
          context.fill();
        }
      });

      outgoing.forEach((stream, streamIndex) => {
        const compactEndRatios = [0.5, 0.59, 0.69, 0.79];
        const endY = compact
          ? height * compactEndRatios[streamIndex]
          : outcomeAnchors[streamIndex] ?? height * stream.y;
        const curve = {
          start: { x: rightStartX, y: centerY },
          c1: { x: width * 0.65, y: centerY + (stream.y - 0.5) * 45 },
          c2: { x: width * 0.77, y: endY },
          end: { x: width * 0.9, y: endY },
        };
        drawCurve(context, curve, stream.color, 0.2, streamIndex === 3 ? 1 : 1.15);
        for (let strand = 0; strand < 7; strand += 1) {
          const offset = (strand - 3) * 7;
          const strandCurve = {
            ...curve,
            c2: { ...curve.c2, y: curve.c2.y + offset },
            end: { ...curve.end, y: curve.end.y + offset },
          };
          drawCurve(context, strandCurve, stream.color, 0.055, 0.72);
        }
        const particleCount = reducedMotion ? 5 : 24;
        for (let particle = 0; particle < particleCount; particle += 1) {
          const base = particle / particleCount;
          const t = reducedMotion
            ? base
            : (base + frame * (0.00145 + streamIndex * 0.00014) + streamIndex * 0.17) % 1;
          const point = pointOnCurve(curve.start, curve.c1, curve.c2, curve.end, t);
          context.beginPath();
          context.arc(point.x, point.y, 0.9 + t * 1.3, 0, Math.PI * 2);
          context.fillStyle = stream.color;
          context.globalAlpha = 0.32 + t * 0.55;
          context.fill();
        }
      });

      context.globalCompositeOperation = "source-over";
      context.globalAlpha = 1;
      if (!paused && !reducedMotion) {
        frame += 1;
        animationFrame = requestAnimationFrame(draw);
      }
    };

    const observer = new ResizeObserver(() => {
      resize();
      draw();
    });
    observer.observe(container);
    resize();
    draw();

    return () => {
      observer.disconnect();
      cancelAnimationFrame(animationFrame);
    };
  }, [paused, activeStream]);

  return <canvas className="signal-canvas" ref={canvasRef} aria-hidden="true" />;
}
