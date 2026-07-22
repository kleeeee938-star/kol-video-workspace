import asyncio
import json

from app.workspace_llm import WorkspaceLLM


class _FakeCompletions:
    def __init__(self):
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        message = type("Message", (), {"content": json.dumps({"report": "ok", "document": {"title": "x", "summary": "", "sections": [{"title": "正文", "blocks": [{"type": "paragraph", "text": "ok"}]}]}})})()
        return type("Response", (), {"choices": [type("Choice", (), {"message": message})()]})()


def test_full_report_rewrite_requests_an_adequate_output_budget(monkeypatch):
    monkeypatch.delenv("LLM_REPORT_MAX_TOKENS", raising=False)
    completions = _FakeCompletions()
    llm = WorkspaceLLM()
    llm.client = type("Client", (), {"chat": type("Chat", (), {"completions": completions})()})()

    asyncio.run(llm.revise_report("blogger", "测试报告", "数据原材料", {}, "删除技术指令"))

    assert completions.kwargs["max_tokens"] == 8192


def test_viral_formula_prompt_requires_reusable_patterns_with_source_evidence(monkeypatch):
    completions = _FakeCompletions()
    llm = WorkspaceLLM()
    llm.client = type("Client", (), {"chat": type("Chat", (), {"completions": completions})()})()

    asyncio.run(llm.analyze_viral("标题：一篇爆文\n正文：真实内容"))

    prompt = completions.kwargs["messages"][0]["content"]
    assert "产品卖点" in prompt
    assert "Brief" in prompt
    assert "可复用模板" in prompt
    assert "爆文证据" in prompt
