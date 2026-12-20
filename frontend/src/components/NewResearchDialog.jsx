import { useEffect, useId, useRef, useState } from "react";
import { ArrowRight, CalendarBlank, ShieldCheck, X } from "@phosphor-icons/react";

const today = () => new Date().toISOString().slice(0, 10);

export function NewResearchDialog({ open, busy = false, onClose, onCreate }) {
  const titleId = useId();
  const questionRef = useRef(null);
  const [question, setQuestion] = useState("");
  const [asOf, setAsOf] = useState(today);
  const [sensitivity, setSensitivity] = useState("public");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return undefined;
    setQuestion("");
    setAsOf(today());
    setSensitivity("public");
    setError("");
    window.setTimeout(() => questionRef.current?.focus(), 0);
    const handleKeyDown = (event) => {
      if (event.key === "Escape" && !busy) onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [busy, onClose, open]);

  if (!open) return null;

  const submit = async (event) => {
    event.preventDefault();
    const normalizedQuestion = question.trim();
    if (normalizedQuestion.length < 10) {
      setError("请再具体一点，研究问题至少需要 10 个字符。");
      return;
    }
    setError("");
    try {
      await onCreate({
        question: normalizedQuestion,
        as_of: asOf,
        sensitivity,
        created_by: "frontend-local",
        task_kind: "research",
      });
    } catch (requestError) {
      setError(requestError.message || "研究任务创建失败，请稍后重试。");
    }
  };

  return (
    <div className="dialog-backdrop" role="presentation" onMouseDown={busy ? undefined : onClose}>
      <section
        className="research-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header>
          <div>
            <span>NEW RESEARCH</span>
            <h2 id={titleId}>开始一个新的研究问题</h2>
          </div>
          <button type="button" onClick={onClose} disabled={busy} aria-label="关闭">
            <X size={20} />
          </button>
        </header>

        <form onSubmit={submit}>
          <label className="question-field">
            <span>你想调查什么？</span>
            <textarea
              ref={questionRef}
              value={question}
              onChange={(event) => {
                setQuestion(event.target.value);
                if (error) setError("");
              }}
              placeholder="例如：核验某家公司最近一次重大公告，并分析它对供应链和竞争格局的影响。"
              rows={5}
              maxLength={4000}
              disabled={busy}
            />
            <small>{question.trim().length} / 4000</small>
          </label>

          <div className="research-form-grid">
            <label>
              <span><CalendarBlank size={16} /> 信息截止日期</span>
              <input
                type="date"
                value={asOf}
                onChange={(event) => setAsOf(event.target.value)}
                disabled={busy}
                required
              />
            </label>
            <label>
              <span><ShieldCheck size={16} /> 资料敏感级别</span>
              <select
                value={sensitivity}
                onChange={(event) => setSensitivity(event.target.value)}
                disabled={busy}
              >
                <option value="public">公开资料</option>
                <option value="internal">内部资料</option>
                <option value="confidential">机密资料</option>
                <option value="restricted">受限资料</option>
              </select>
            </label>
          </div>

          <div className="research-start-note">
            系统只会先解析主体、时间、研究维度、假设和歧义并生成范围卡；你确认范围后，检索、取证、反证与报告流程才会启动。
          </div>

          {error ? <p className="form-error" role="alert">{error}</p> : null}

          <footer>
            <button type="button" className="button-secondary" onClick={onClose} disabled={busy}>
              取消
            </button>
            <button type="submit" className="button-primary" disabled={busy}>
              {busy ? "正在生成范围卡…" : "生成范围卡"}
              {!busy ? <ArrowRight size={17} weight="bold" /> : null}
            </button>
          </footer>
        </form>
      </section>
    </div>
  );
}
