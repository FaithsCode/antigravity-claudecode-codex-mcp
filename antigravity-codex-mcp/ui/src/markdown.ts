import { escapeHtml } from "./shared.js";

function renderInline(raw: string): string {
  let html = escapeHtml(raw);
  html = html.replace(/`([^`]+)`/g, '<code class="md-code">$1</code>');
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  return html;
}

export function renderLightMarkdown(source: string): string {
  const text = (source || "").replace(/\r\n/g, "\n").trim();
  if (!text) return "";

  const blocks = text.split(/```/);
  const parts: string[] = [];

  blocks.forEach((segment, idx) => {
    if (idx % 2 === 1) {
      const nl = segment.indexOf("\n");
      const code = nl >= 0 ? segment.slice(nl + 1) : segment;
      parts.push(`<pre class="detail-pre">${escapeHtml(code.trimEnd())}</pre>`);
      return;
    }

    const lines = segment.split("\n");
    let listBuffer: string[] = [];
    let paraBuffer: string[] = [];

    const flushPara = () => {
      if (!paraBuffer.length) return;
      parts.push(`<p>${paraBuffer.map(renderInline).join("<br/>")}</p>`);
      paraBuffer = [];
    };
    const flushList = () => {
      if (!listBuffer.length) return;
      parts.push(`<ul>${listBuffer.map((item) => `<li>${renderInline(item)}</li>`).join("")}</ul>`);
      listBuffer = [];
    };

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        flushPara();
        flushList();
        continue;
      }
      const heading = line.match(/^#{1,3}\s+(.+)$/);
      if (heading) {
        flushPara();
        flushList();
        parts.push(`<div class="md-h">${renderInline(heading[1])}</div>`);
        continue;
      }
      const bullet = line.match(/^(?:[-*+]|\d+\.)\s+(.+)$/);
      if (bullet) {
        flushPara();
        listBuffer.push(bullet[1]);
        continue;
      }
      flushList();
      paraBuffer.push(line);
    }
    flushPara();
    flushList();
  });

  return `<div class="md-body">${parts.join("")}</div>`;
}
