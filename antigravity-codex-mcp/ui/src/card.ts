import { App } from "@modelcontextprotocol/ext-apps";
import { onLangChange, t, toggleLang } from "./i18n.js";
import { renderLightMarkdown } from "./markdown.js";
import {
  applyThemeFromContext,
  bindThemeLifecycle,
  cacheHitRate,
  CODEX_MARK_SVG,
  copyWithFeedback,
  escapeHtml,
  extractStructuredPayload,
  formatDuration,
  formatTokens,
  FROSTED_BASE_CSS,
  openFileInAuxPane,
  renderColorizedDiff,
  renderEffortPips,
  renderFileChips,
  renderLangButton,
  renderModelBadge,
  renderStepsStrip,
  renderTokenBreakdown,
  renderTokenVial,
  shortCwd,
  type CodexCallPayload,
} from "./shared.js";

const CARD_CSS = `
${FROSTED_BASE_CSS}
body { background: transparent; padding: 2px; }
.card-shell { overflow: hidden; }
.card-body { display: grid; gap: 10px; padding: 12px 14px; }
.card-top { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px 12px; }
.brand-mark { display: inline-flex; align-items: center; gap: 6px; font-weight: 700; letter-spacing: .04em; font-size: 12.5px; }
.card-right { font-size: 11.5px; color: var(--fg-muted); }
.prompt-line { color: var(--fg-muted); font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.vial-row { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; }
.vial-row .vial-track { flex: 1 1 90px; }
.vial-total { font-size: 11.5px; font-weight: 600; color: var(--fg-text); }
.card-details { border-top: 1px solid var(--fg-border); padding-top: 8px; }
.card-details > summary { cursor: pointer; font-weight: 600; font-size: 12px; color: var(--fg-muted); user-select: none; }
.detail-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
.card-meta { margin: 0 0 8px; display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 5px 12px; font-size: 12px; }
.card-meta dt { color: var(--fg-subtle); }
.card-meta dd { margin: 0; overflow-wrap: anywhere; }
.err-box {
  padding: 8px 10px; border-radius: var(--fg-radius-sm);
  color: var(--fg-err);
  background: color-mix(in srgb, var(--fg-err) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--fg-err) 22%, transparent);
  font-size: 12px; overflow-wrap: anywhere;
}
`;

const root = document.getElementById("app") as HTMLDivElement;
const style = document.createElement("style");
style.textContent = CARD_CSS;
document.head.append(style);

interface CallInput {
  model?: string;
  reasoning_effort?: string;
  sandbox?: string;
  cwd?: string;
  prompt?: string;
}

type CardState =
  | { kind: "idle" }
  | { kind: "loading"; args: CallInput }
  | { kind: "result"; raw: Parameters<NonNullable<App["ontoolresult"]>>[0] }
  | { kind: "cancelled"; reason?: string };

let state: CardState = { kind: "idle" };
let lastInputArgs: CallInput = {};
let resultCwd = "";
let resultThreadId = "";
let lastOutputText = "";
let activeTabIndex = 0;
let detailsOpen = false;
let activeTimer: number | undefined;
let elapsedOrigin = 0;

function statusLabel(status: "RUNNING" | "COMPLETED" | "FAILED" | "CANCELLED"): string {
  if (status === "RUNNING") return t("cardRunning");
  if (status === "COMPLETED") return t("cardCompleted");
  if (status === "FAILED") return t("cardFailed");
  return t("cardCancelled");
}

function renderCard(
  data: CodexCallPayload,
  status: "RUNNING" | "COMPLETED" | "FAILED" | "CANCELLED",
  body: string,
  elapsedHtml: string,
): void {
  const isRunning = status === "RUNNING";
  const statusClass = isRunning ? "pill-run" : status === "COMPLETED" ? "pill-ok" : "pill-err";
  const cwd = data.cwd || lastInputArgs.cwd || "";
  root.innerHTML = `
    <div class="fg-shell card-shell">
      <div class="card-body">
        <div class="card-top">
          <div class="controls">
            <span class="brand-mark">${CODEX_MARK_SVG} CODEX</span>
            <span class="pill ${statusClass}"><span class="dot ${isRunning ? "dot-pulse" : ""}"></span>${escapeHtml(statusLabel(status))}</span>
            ${renderModelBadge(data.model || lastInputArgs.model)}
            ${renderEffortPips(data.reasoning_effort || lastInputArgs.reasoning_effort)}
            ${data.sandbox ? `<span class="pill pill-mono">${escapeHtml(data.sandbox)}</span>` : ""}
          </div>
          <div class="controls card-right mono tabular">
            ${cwd ? `<span title="${escapeHtml(cwd)}">${escapeHtml(shortCwd(cwd))}</span>` : ""}
            <span>${elapsedHtml}</span>
            ${renderLangButton()}
          </div>
        </div>
        ${body}
      </div>
    </div>`;
}

function startTimer(elapsed = 0): void {
  window.clearInterval(activeTimer);
  const clock = document.getElementById("live-elapsed");
  if (!clock) return;
  elapsedOrigin = performance.now() - elapsed;
  activeTimer = window.setInterval(() => {
    const el = document.getElementById("live-elapsed");
    if (el) el.textContent = formatDuration(performance.now() - elapsedOrigin);
  }, 200);
}

function renderDetails(data: CodexCallPayload, output: string): string {
  const count = data.changed_files?.length ?? 0;
  const tabLabels = [t("tabSummary"), t("tabDiff"), t("tabMeta")];
  return `
    <details class="card-details" id="card-details" ${detailsOpen ? "open" : ""}>
      <summary>${escapeHtml(t("details"))}${count ? ` · ${escapeHtml(t("filesChanged", { n: count }))}` : ""}</summary>
      <div class="detail-head">
        <div class="segmented" role="tablist" aria-label="${escapeHtml(t("details"))}">
          ${tabLabels
            .map(
              (label, i) => `<button type="button" class="seg-btn" role="tab"
            id="tab-${i}" data-tab-idx="${i}" aria-controls="detail-${i}" aria-selected="${i === activeTabIndex}" tabindex="${i === activeTabIndex ? 0 : -1}">${escapeHtml(label)}</button>`,
            )
            .join("")}
        </div>
        ${output ? `<button type="button" class="btn btn-subtle" id="copy-summary">${escapeHtml(t("copySummary"))}</button>` : ""}
      </div>
      <div id="detail-0" role="tabpanel" aria-labelledby="tab-0" tabindex="0" ${activeTabIndex !== 0 ? "hidden" : ""}>
        ${output ? renderLightMarkdown(output) : `<span class="muted">${escapeHtml(t("noOutput"))}</span>`}
      </div>
      <div id="detail-1" role="tabpanel" aria-labelledby="tab-1" tabindex="0" ${activeTabIndex !== 1 ? "hidden" : ""}>
        ${
          data.diff_stat?.trim()
            ? renderColorizedDiff(data.diff_stat)
            : `<span class="muted">${escapeHtml(count ? t("noDiff") : t("noFileChanges"))}</span>`
        }
      </div>
      <div id="detail-2" role="tabpanel" aria-labelledby="tab-2" tabindex="0" ${activeTabIndex !== 2 ? "hidden" : ""}>
        <dl class="card-meta">
          <dt>${escapeHtml(t("metaProtocol"))}</dt><dd class="mono">${escapeHtml(t("metaProtocolVal"))}</dd>
          <dt>${escapeHtml(t("metaThread"))}</dt><dd class="controls"><span class="mono">${escapeHtml(resultThreadId || "—")}</span>
            ${resultThreadId ? `<button type="button" class="btn" id="copy-thread">${escapeHtml(t("copyThread"))}</button>` : ""}</dd>
          <dt>${escapeHtml(t("metaCwd"))}</dt><dd class="mono">${escapeHtml(resultCwd || "—")}</dd>
          <dt>${escapeHtml(t("metaTurn"))}</dt><dd class="mono">${escapeHtml(data.turn_id || "—")}</dd>
        </dl>
        <div class="tokens">${renderTokenBreakdown(data.token_usage)}</div>
      </div>
    </details>`;
}

function renderLoading(args: CallInput): void {
  state = { kind: "loading", args };
  lastInputArgs = args;
  const prompt = escapeHtml(args.prompt);
  renderCard(
    args,
    "RUNNING",
    prompt ? `<div class="prompt-line" title="${prompt}">${prompt}</div>` : "",
    '<span id="live-elapsed">0ms</span>',
  );
  startTimer(0);
}

function renderResult(result: Parameters<NonNullable<App["ontoolresult"]>>[0]): void {
  state = { kind: "result", raw: result };
  window.clearInterval(activeTimer);
  const payload = extractStructuredPayload<CodexCallPayload>(result);
  const data = { ...payload, ...payload?.result };
  const status =
    data.status === "cancelled"
      ? "CANCELLED"
      : result.isError || data.status === "failed"
        ? "FAILED"
        : data.status === "running"
          ? "RUNNING"
          : "COMPLETED";
  const firstText = result.content?.find((block) => block.type === "text");
  const output = data.text || data.summary_preview || data.error || firstText?.text || "";
  resultCwd = data.cwd || lastInputArgs.cwd || "";
  resultThreadId = data.thread_id || "";
  lastOutputText = output;
  const elapsed = formatDuration(data.duration_ms ?? data.elapsed_ms);
  const usage = data.token_usage;
  const stepsHtml = status === "RUNNING"
    ? (data.steps?.length
        ? renderStepsStrip(data.steps, 3)
        : data.progress_note
          ? `<div class="prompt-line">${escapeHtml(data.progress_note)}</div>`
          : "")
    : "";
  const body = `
    ${stepsHtml}
    ${
      usage
        ? `<div class="vial-row">
      ${renderTokenVial(usage)}
      <span class="mono tabular vial-total">${formatTokens(usage.total_tokens)}</span>
      <span class="pill">${escapeHtml(t("cacheHitShort", { rate: cacheHitRate(usage).toFixed(0) }))}</span>
    </div>`
        : ""
    }
    ${renderFileChips(data.changed_files)}
    ${data.error ? `<div class="err-box">${escapeHtml(data.error)}</div>` : ""}
    ${renderDetails(data, output)}`;
  renderCard(data, status, body, status === "RUNNING" ? `<span id="live-elapsed">${elapsed}</span>` : elapsed);
  if (status === "RUNNING") startTimer(data.elapsed_ms || 0);
}

function rerenderState(): void {
  if (state.kind === "loading") {
    const elapsed = performance.now() - elapsedOrigin;
    renderLoading(state.args);
    startTimer(elapsed);
  } else if (state.kind === "result") {
    renderResult(state.raw);
  } else if (state.kind === "cancelled") {
    renderCard({}, "CANCELLED", state.reason ? `<div class="err-box">${escapeHtml(state.reason)}</div>` : "", "");
  }
}

const app = new App({ name: "Codex Call Card", version: "2.0.0" }, {});

root.addEventListener("toggle", (event) => {
  const target = event.target as HTMLDetailsElement;
  if (target.id === "card-details") detailsOpen = target.open;
}, true);

root.addEventListener("click", (event) => {
  const button = (event.target as HTMLElement).closest("button");
  if (!button) return;
  if (button.hasAttribute("data-toggle-lang")) {
    toggleLang();
    return;
  }
  if (button.dataset.file) void openFileInAuxPane(app, resultCwd, button.dataset.file);
  if (button.id === "copy-thread") void copyWithFeedback(resultThreadId, "Thread ID");
  if (button.id === "copy-summary") void copyWithFeedback(lastOutputText, t("tabSummary"));
  if (button.getAttribute("role") === "tab") {
    activeTabIndex = Number(button.dataset.tabIdx || 0);
    root.querySelectorAll<HTMLButtonElement>('[role="tab"]').forEach((tab, idx) => {
      const selected = idx === activeTabIndex;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
      const panel = document.getElementById(`detail-${idx}`);
      if (panel) panel.hidden = !selected;
    });
  }
});

onLangChange(() => rerenderState());

app.ontoolinput = ({ arguments: args }) => renderLoading(args || {});
app.ontoolresult = renderResult;
app.ontoolcancelled = ({ reason }) => {
  state = { kind: "cancelled", reason };
  window.clearInterval(activeTimer);
  renderCard({}, "CANCELLED", reason ? `<div class="err-box">${escapeHtml(reason)}</div>` : "", "");
};
bindThemeLifecycle(app);

await app.connect();
applyThemeFromContext(app.getHostContext());
