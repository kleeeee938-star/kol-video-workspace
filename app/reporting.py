"""Safe, structured report documents for workspace assets."""

from __future__ import annotations

import re
from typing import Any


class ReportFormatError(ValueError):
    """Raised when model output contains presentation or executable instructions."""


_FORBIDDEN = re.compile(
    r"```|<\s*/?\s*(?:style|script|html|table|div|span)\b|"
    r"\b(?:css|javascript|html)\s*[：:]|新增\s*(?:css|样式)|html\s*结构",
    re.IGNORECASE,
)
_BLOCK_TYPES = {"paragraph", "list", "table"}
_DISTILLATION_INSTRUCTION_SECTION = re.compile(
    r"^\s*#\s*第二部分\s*[：:].*$", re.MULTILINE
)


def _text(value: Any, *, limit: int = 12_000) -> str:
    return str(value or "").strip()[:limit]


def _ensure_safe(value: Any) -> str:
    text = _text(value)
    if _FORBIDDEN.search(text):
        raise ReportFormatError("最终报告包含技术指令或代码，未保存为可读报告")
    return text


def distillation_data_source(source: str) -> str:
    """Keep only the crawler's factual data when deep_analyze embeds output templates."""
    match = _DISTILLATION_INSTRUCTION_SECTION.search(source or "")
    return (source[: match.start()] if match else source).strip()


def normalize_report_document(payload: Any, *, fallback_title: str) -> dict[str, Any]:
    """Validate a small JSON report schema suitable for safe HTML rendering."""
    if not isinstance(payload, dict):
        raise ReportFormatError("最终报告必须是结构化对象")
    title = _ensure_safe(payload.get("title") or fallback_title) or fallback_title
    summary = _ensure_safe(payload.get("summary"))
    sections: list[dict[str, Any]] = []
    raw_sections = payload.get("sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        raise ReportFormatError("最终报告至少需要一个内容章节")
    for section_index, raw_section in enumerate(raw_sections[:16], start=1):
        if not isinstance(raw_section, dict):
            raise ReportFormatError("报告章节格式无效")
        section_title = _ensure_safe(raw_section.get("title"))
        if not section_title:
            raise ReportFormatError("报告章节缺少标题")
        blocks: list[dict[str, Any]] = []
        raw_blocks = raw_section.get("blocks")
        if not isinstance(raw_blocks, list) or not raw_blocks:
            raise ReportFormatError("报告章节缺少内容")
        for raw_block in raw_blocks[:30]:
            if not isinstance(raw_block, dict) or raw_block.get("type") not in _BLOCK_TYPES:
                raise ReportFormatError("报告内容块格式无效")
            block_type = raw_block["type"]
            if block_type == "paragraph":
                text = _ensure_safe(raw_block.get("text"))
                if text:
                    blocks.append({"type": "paragraph", "text": text})
            elif block_type == "list":
                items = [_ensure_safe(item) for item in (raw_block.get("items") or [])[:20]]
                items = [item for item in items if item]
                if items:
                    blocks.append({"type": "list", "items": items})
            else:
                columns = [_ensure_safe(item) for item in (raw_block.get("columns") or [])[:8]]
                rows = [
                    [_ensure_safe(cell) for cell in row[: len(columns)]]
                    for row in (raw_block.get("rows") or [])[:30]
                    if isinstance(row, list)
                ]
                if not columns or not rows or any(len(row) != len(columns) for row in rows):
                    raise ReportFormatError("报告表格格式无效")
                blocks.append({"type": "table", "columns": columns, "rows": rows})
        if not blocks:
            raise ReportFormatError("报告章节没有可读内容")
        sections.append({"id": f"section-{section_index}", "title": section_title, "blocks": blocks})
    return {"title": title, "summary": summary, "sections": sections}


def plain_report_document(report: str, *, title: str) -> dict[str, Any]:
    """Make legacy plain-text reports readable without trusting any markup."""
    return normalize_report_document(
        {"title": title, "summary": "", "sections": [{"title": "报告正文", "blocks": [{"type": "paragraph", "text": report or "尚未生成报告。"}]}]},
        fallback_title=title,
    )


def document_to_text(document: dict[str, Any]) -> str:
    """Keep a plain-text current report for script-generation compatibility."""
    parts = [document.get("title", ""), document.get("summary", "")]
    for section in document.get("sections", []):
        parts.append(section.get("title", ""))
        for block in section.get("blocks", []):
            if block.get("type") == "paragraph":
                parts.append(block.get("text", ""))
            elif block.get("type") == "list":
                parts.extend(f"- {item}" for item in block.get("items", []))
            elif block.get("type") == "table":
                parts.append(" | ".join(block.get("columns", [])))
                parts.extend(" | ".join(row) for row in block.get("rows", []))
    return "\n\n".join(part for part in parts if part).strip()
