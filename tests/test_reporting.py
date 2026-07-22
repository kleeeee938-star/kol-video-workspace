import pytest

from app.reporting import ReportFormatError, distillation_data_source, normalize_report_document


def test_report_document_keeps_readable_sections_and_tables():
    document = normalize_report_document(
        {
            "title": "博主蒸馏报告",
            "summary": "真实体验型创作者。",
            "sections": [
                {
                    "title": "语言特征",
                    "blocks": [
                        {"type": "paragraph", "text": "短句密集，使用具体场景。"},
                        {"type": "list", "items": ["先讲场景", "再给结论"]},
                        {
                            "type": "table",
                            "columns": ["维度", "特征"],
                            "rows": [["开头", "问题切入"]],
                        },
                    ],
                }
            ],
        },
        fallback_title="博主蒸馏报告",
    )

    assert document["title"] == "博主蒸馏报告"
    assert document["sections"][0]["blocks"][2]["rows"] == [["开头", "问题切入"]]


def test_report_document_rejects_code_and_style_instructions():
    with pytest.raises(ReportFormatError, match="技术指令"):
        normalize_report_document(
            {"title": "报告", "summary": "", "sections": [{"title": "内容", "blocks": [{"type": "paragraph", "text": "```css\nbody { color:red }\n```"}]}]},
            fallback_title="报告",
        )


def test_distillation_data_source_excludes_embedded_report_generation_instructions():
    source = """# 第一部分：数据原材料
统计数据与笔记正文。

# 第二部分：任务一 — 生成 HTML 蒸馏报告
**新增 CSS**
```css
.report { color: red; }
```
"""

    cleaned = distillation_data_source(source)

    assert "统计数据与笔记正文" in cleaned
    assert "新增 CSS" not in cleaned
    assert "生成 HTML 蒸馏报告" not in cleaned
