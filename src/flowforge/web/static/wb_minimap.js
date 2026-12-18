/**
 * AGY-style Left Context Minimap Rail (D3)
 * Renders compressed context blocks vs uncompressed turn ticks along the left side
 * of the conversation timeline, with hover tooltips and click-to-scroll.
 */
import { esc } from "./api.js?v=77";

function fmtTokens(n) {
  const num = Number(n || 0);
  if (num >= 1000) return `${(num / 1000).toFixed(num >= 10000 ? 0 : 1)}k`;
  return `${num}`;
}

export function renderContextMinimap(railEl, data, { onJumpTurn, onOpenBudgetSettings } = {}) {
  if (!railEl) return;
  if (!data || !Array.isArray(data.segments) || data.segments.length === 0) {
    railEl.innerHTML = "";
    railEl.classList.add("hidden");
    return;
  }

  railEl.classList.remove("hidden");
  const pct = Math.min(999, Math.round(Number(data.ratio || 0) * 100));
  const tone = pct >= 95 ? "is-danger" : (pct >= 75 ? "is-warn" : "is-ok");
  const segsHtml = data.segments
    .map((seg, idx) => {
      const isCompressed = seg.kind === "compressed";
      const statusCls = seg.status === "interrupted"
        ? "is-interrupted"
        : (seg.status === "failed" ? "is-failed" : "");
      const firstIdx = Array.isArray(seg.turn_indices) && seg.turn_indices.length ? seg.turn_indices[0] : 0;
      const label = isCompressed
        ? `压缩区间 #${seg.seq_start}–#${seg.seq_end} (${seg.turn_count || seg.turn_indices?.length || 0} 轮 · ~${fmtTokens(seg.tokens)})`
        : `#${seg.seq_start} (${seg.harness || ""}) · ~${fmtTokens(seg.tokens)}`;
      const bodyText = isCompressed ? (seg.summary || seg.preview || "") : (seg.preview || "");
      return `
        <button
          type="button"
          class="ctx-mm-seg ${isCompressed ? "is-compressed" : "is-turn"} ${seg.pinned_first ? "is-pinned" : ""} ${statusCls}"
          data-mm-idx="${idx}"
          data-jump-turn="${firstIdx}"
          aria-label="${esc(label)}"
        >
          <span class="ctx-mm-bar"></span>
          <span class="ctx-mm-tooltip" role="tooltip">
            <strong>${esc(label)}</strong>
            <span class="ctx-mm-tip-body">${esc(bodyText)}</span>
            ${seg.ledger_path ? `<span class="ctx-mm-tip-hint mono">原文账本: ${esc(seg.ledger_path)}</span>` : ""}
          </span>
        </button>
      `;
    })
    .join("");

  railEl.innerHTML = `
    <button type="button" class="ctx-mm-meter ${tone}" title="估算上下文用量 ${fmtTokens(data.estimated_tokens)} / 软上限 ${fmtTokens(data.soft_limit_tokens)} tokens（点击配置软上限）">
      <span class="ctx-mm-pct">${pct}%</span>
    </button>
    <div class="ctx-mm-track" aria-label="上下文压缩小地图">
      ${segsHtml}
    </div>
  `;

  const meterBtn = railEl.querySelector(".ctx-mm-meter");
  if (meterBtn && typeof onOpenBudgetSettings === "function") {
    meterBtn.onclick = () => onOpenBudgetSettings();
  }

  railEl.querySelectorAll(".ctx-mm-seg").forEach((btn) => {
    btn.onclick = () => {
      const tIdx = Number(btn.dataset.jumpTurn);
      if (Number.isInteger(tIdx) && typeof onJumpTurn === "function") {
        onJumpTurn(tIdx);
      }
    };
  });
}
