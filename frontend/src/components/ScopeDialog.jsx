import { useEffect, useState } from "react";
import { Check, X } from "@phosphor-icons/react";

export function ScopeDialog({ open, items = [], busy = false, onClose, onConfirm }) {
  const [selected, setSelected] = useState(() => new Set());

  useEffect(() => {
    if (open) {
      setSelected(new Set(items.filter((item) => item.selected !== false).map((item) => item.id)));
    }
  }, [items, open]);

  if (!open) return null;

  const toggle = (itemId) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(itemId)) next.delete(itemId);
      else next.add(itemId);
      return next;
    });
  };

  return (
    <div className="dialog-backdrop" role="presentation" onMouseDown={onClose}>
      <section
        className="scope-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="scope-title"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header>
          <div>
            <span>ResearchSpec</span>
            <h2 id="scope-title">审阅研究范围</h2>
          </div>
          <button type="button" onClick={onClose} aria-label="关闭"><X size={20} /></button>
        </header>
        <p>确认本次比较需要覆盖的维度。低风险默认值不会阻塞研究继续运行。</p>
        <div className="scope-list">
          {items.map((item) => {
            const checked = selected.has(item.id);
            return (
              <button
                type="button"
                className={checked ? "is-selected" : ""}
                onClick={() => toggle(item.id)}
                key={item.id}
                aria-pressed={checked}
              >
                <span>{checked && <Check size={15} weight="bold" />}</span>
                {item.label}
              </button>
            );
          })}
        </div>
        <footer>
          <span>已选择 {selected.size} / {items.length} 个维度</span>
          <button
            type="button"
            className="button-primary"
            disabled={busy}
            onClick={() => onConfirm([...selected])}
          >
            {busy ? "正在保存" : "确认并继续"}
          </button>
        </footer>
      </section>
    </div>
  );
}
