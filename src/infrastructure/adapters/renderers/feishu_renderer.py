from __future__ import annotations

import re

from .base import BaseRenderer


class FeishuRenderer(BaseRenderer[str]):
    """把模型输出的 Markdown 整理成飞书 lark_md 文本：标题加粗，表格改写为列表。"""

    def render(self, content: str) -> str:
        return self._render_as_markdown_text(content)


    def _strip_inline_markdown(self, text: str) -> str:
        cleaned = text
        # bold / italic / inline code
        cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)
        cleaned = re.sub(r"\*(.*?)\*", r"\1", cleaned)
        cleaned = re.sub(r"`(.*?)`", r"\1", cleaned)
        # links [x](y) -> x
        cleaned = re.sub(r"\[(.*?)\]\((.*?)\)", r"\1", cleaned)
        return cleaned.strip()

    def _render_as_markdown_text(self, content: str) -> str:
        lines = content.splitlines()
        out: list[str] = []
        table_buffer: list[str] = []

        def flush_table() -> None:
            nonlocal table_buffer
            if not table_buffer:
                return
            rows: list[list[str]] = []
            for raw in table_buffer:
                cols = [c.strip() for c in raw.strip().strip("|").split("|")]
                if cols:
                    rows.append(cols)
            if len(rows) >= 3:
                headers = [self._strip_inline_markdown(cell) for cell in rows[0]]
                for row in rows[2:]:
                    pairs: list[str] = []
                    for idx, cell in enumerate(row):
                        if not cell:
                            continue
                        key = headers[idx] if idx < len(headers) else f"列{idx+1}"
                        pairs.append(f"{key}: {self._strip_inline_markdown(cell)}")
                    if pairs:
                        out.append(f"- {' | '.join(pairs)}")
            table_buffer = []

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("|") and stripped.endswith("|"):
                table_buffer.append(line)
                continue
            if table_buffer:
                flush_table()

            if re.fullmatch(r"\s*[-*_]{3,}\s*", stripped):
                continue

            heading = re.match(r"^\s*#{1,6}\s*(.+?)\s*$", line)
            if heading:
                title = heading.group(1).strip()
                if title:
                    out.append(f"**{title}**")
                continue

            out.append(line)

        if table_buffer:
            flush_table()

        normalized = "\n".join(out)
        normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
        return normalized or "（空响应）"
