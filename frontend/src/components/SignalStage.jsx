import { useEffect, useRef, useState } from "react";
import { gsap } from "gsap";
import {
  ChartBar,
  ChatCircleDots,
  CheckCircle,
  ClockCounterClockwise,
  Diamond,
  FileText,
  MagnifyingGlass,
  NewspaperClipping,
  Question,
  Tag,
  Warning,
} from "@phosphor-icons/react";
import evidencePrism from "../assets/evidence-prism.png";
import { ResilientImage } from "./ResilientImage.jsx";
import { SignalCanvas } from "./SignalCanvas.jsx";

const outcomeIcons = {
  facts: CheckCircle,
  analysis: ChartBar,
  unknown: Question,
  conflict: Warning,
};

const sourceIcons = {
  docs: FileText,
  official: FileText,
  pricing: Tag,
  community: ChatCircleDots,
  updates: ClockCounterClockwise,
  reviews: NewspaperClipping,
};

export function SignalStage({ paused, question, sources = [], outcomes = [], onSourceSelect }) {
  const prismRef = useRef(null);
  const [activeSource, setActiveSource] = useState(null);

  useEffect(() => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || paused) {
      gsap.killTweensOf(prismRef.current);
      return undefined;
    }

    const tween = gsap.to(prismRef.current, {
      y: -6,
      scale: 1.018,
      duration: 3.2,
      repeat: -1,
      yoyo: true,
      ease: "sine.inOut",
    });
    return () => tween.kill();
  }, [paused]);

  const selectSource = (index, source) => {
    const next = activeSource === index ? null : index;
    setActiveSource(next);
    onSourceSelect(next === null ? null : source);
  };

  const handlePointerMove = (event) => {
    if (paused || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const x = (event.clientX - rect.left) / rect.width - 0.5;
    const y = (event.clientY - rect.top) / rect.height - 0.5;
    gsap.to(prismRef.current, {
      rotateY: x * 8,
      rotateX: -y * 6,
      duration: 0.7,
      ease: "power2.out",
    });
  };

  const resetPointer = () => {
    gsap.to(prismRef.current, {
      rotateY: 0,
      rotateX: 0,
      duration: 0.8,
      ease: "power2.out",
    });
  };

  return (
    <section
      className={`signal-stage ${paused ? "is-paused" : ""}`}
      aria-label="证据信号流"
      onPointerMove={handlePointerMove}
      onPointerLeave={resetPointer}
    >
      <SignalCanvas paused={paused} activeStream={activeSource} />
      <div className="stage-caption stage-caption-left">来源流入</div>
      <div className="stage-caption stage-caption-right">证据折射</div>

      <div className="source-lanes" aria-label="研究来源">
        {sources.map(({ id, label, count, icon }, index) => {
          const Icon = sourceIcons[icon] || sourceIcons[id] || FileText;
          return (
          <button
            className={`source-lane ${activeSource === index ? "is-active" : ""}`}
            key={id}
            type="button"
            onClick={() => selectSource(index, { label, count })}
            aria-pressed={activeSource === index}
          >
            <span className="source-icon"><Icon size={24} weight="light" /></span>
            <span>
              <strong>{label}</strong>
              <small>{count} 来源</small>
            </span>
          </button>
          );
        })}
      </div>

      <div className="prism-core" ref={prismRef}>
        <span className="prism-aura" aria-hidden="true" />
        <ResilientImage
          src={evidencePrism}
          alt=""
          className="prism-image"
          fallback={(
            <span className="prism-image-fallback">
              <Diamond size={136} weight="thin" />
              <small className="fallback-retrying">棱镜视觉正在恢复</small>
              <small className="fallback-unavailable">棱镜视觉暂不可用</small>
            </span>
          )}
        />
        <div className="prism-copy">
          <span>研究问题</span>
          <strong>{question}</strong>
          <small><MagnifyingGlass size={16} /> 多维度拆解中</small>
        </div>
      </div>

      <div className="outcome-lanes" aria-label="证据输出">
        {outcomes.map((outcome) => {
          const Icon = outcomeIcons[outcome.id] || Question;
          return (
            <article className={`outcome outcome-${outcome.tone}`} key={outcome.id}>
              <span className="outcome-icon"><Icon size={23} weight="regular" /></span>
              <div>
                <h3>{outcome.label}</h3>
                <strong>{outcome.value}</strong>
                <p>{outcome.description}</p>
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}
