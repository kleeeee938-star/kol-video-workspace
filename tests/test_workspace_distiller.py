"""Compatibility tests against the pinned blogger-distiller command interface."""

import asyncio

import pytest

from app.services.workspace_distiller import WorkspaceDistiller


class FakeNormalizer:
    async def normalize_blogger_report(self, name, report):
        return {
            "persona": f"{name} persona",
            "style_rules": ["specific scenes"],
            "prohibited_styles": ["exaggeration"],
            "report": report,
        }


def test_xhs_homepage_url_is_converted_to_user_id_without_paid_account_search():
    args = WorkspaceDistiller._identity_args(
        {
            "profile_url": "https://www.xiaohongshu.com/user/profile/64f0abc123?xsec_token=test",
            "xiaohongshu_id": "kle-home",
        },
        "xhs",
    )

    assert args == ["--user-id", "64f0abc123"]


def test_douyin_homepage_url_is_converted_to_sec_user_id():
    args = WorkspaceDistiller._identity_args(
        {"profile_url": "https://www.douyin.com/user/MS4wLjABAAAA-test", "xiaohongshu_id": ""},
        "douyin",
    )

    assert args == ["--user-id", "MS4wLjABAAAA-test"]


def test_unrecognized_homepage_can_fall_back_to_supplied_account_id():
    args = WorkspaceDistiller._identity_args(
        {"profile_url": "https://example.com/share/unknown", "xiaohongshu_id": "kle-home"},
        "xhs",
    )

    assert args == ["kle-home"]


def test_existing_report_is_recovered_without_running_paid_crawler(tmp_path):
    report = tmp_path / "Recovered Creator_AI蒸馏任务.md"
    report.write_text("paid collection report", encoding="utf-8")
    distiller = WorkspaceDistiller(FakeNormalizer(), tmp_path)

    async def crawler_must_not_run(*_args, **_kwargs):
        raise AssertionError("paid crawler must not run during artifact recovery")

    distiller._run = crawler_must_not_run
    result = asyncio.run(
        distiller.recover(
            {
                "display_name": "Recovered Creator",
                "has_report": True,
                "has_details": False,
                "report_file": report,
                "details_file": None,
                "root": tmp_path,
            },
            lambda _message: None,
        )
    )

    assert result["name"] == "Recovered Creator"
    assert result["persona"] == "Recovered Creator persona"
    assert result["report"] == "paid collection report"
    assert result["raw"]["tikhub_requests"] == 0


def test_existing_details_run_only_local_analysis_before_recovery(tmp_path):
    root = tmp_path / "artifact"
    data = root / "data"
    output = root / "output"
    data.mkdir(parents=True)
    output.mkdir()
    details = data / "Details Creator_notes_details.json"
    details.write_text('[{"note":{"title":"one","desc":"body"}}]', encoding="utf-8")
    distiller = WorkspaceDistiller(FakeNormalizer(), tmp_path)
    distiller.root = tmp_path / "pinned-distiller"
    (distiller.root / "scripts").mkdir(parents=True)

    commands = []

    async def local_commands_only(command, _timeout):
        commands.append(command)
        assert "crawl_blogger.py" not in " ".join(command)
        if "analyze.py" in " ".join(command):
            (data / "Details Creator_analysis.json").write_text("{}", encoding="utf-8")
        if "deep_analyze.py" in " ".join(command):
            (output / "Details Creator_AI蒸馏任务.md").write_text("report from cached details", encoding="utf-8")

    distiller._run = local_commands_only
    result = asyncio.run(
        distiller.recover(
            {
                "display_name": "Details Creator",
                "has_report": False,
                "has_details": True,
                "report_file": None,
                "details_file": details,
                "root": root,
            },
            lambda _message: None,
        )
    )

    assert len(commands) == 2
    assert result["report"] == "report from cached details"
    assert result["raw"] == {"artifact_status": "details", "tikhub_requests": 0}


def test_economy_mode_uses_stable_cache_and_skips_paid_crawl(tmp_path, monkeypatch):
    cache_key = "a" * 64
    work = tmp_path / "distiller" / cache_key
    data = work / "data"
    output = work / "output"
    data.mkdir(parents=True)
    output.mkdir()
    details = data / "Cached Creator_notes_details.json"
    details.write_text(
        "[" + ",".join('{\"note\":{\"title\":\"cached\"}}' for _ in range(30)) + "]",
        encoding="utf-8",
    )
    report = output / "Cached Creator_AI蒸馏任务.md"
    report.write_text("cached paid report", encoding="utf-8")
    distiller = WorkspaceDistiller(FakeNormalizer(), tmp_path)

    async def crawler_must_not_run(*_args, **_kwargs):
        raise AssertionError("a sufficient cache must not call TikHub")

    distiller._run = crawler_must_not_run
    monkeypatch.delenv("TIKHUB_API_TOKEN", raising=False)
    result = asyncio.run(
        distiller.distill(
            {
                "profile_url": "https://www.xiaohongshu.com/user/profile/cached",
                "xiaohongshu_id": "",
                "platform": "xiaohongshu",
                "count": 30,
                "cache_key": cache_key,
                "collection_mode": "economy",
                "refresh_public_content": False,
                "request_budget": 45,
            },
            lambda _message: None,
        )
    )

    assert result["report"] == "cached paid report"
    assert result["raw"]["cache_hit"] is True
    assert result["raw"]["cached_notes"] == 30
    assert result["raw"]["request_count"] == 0


def test_economy_mode_passes_strict_budget_flags_to_pinned_crawler(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKHUB_API_TOKEN", "fake-token-never-sent")
    distiller = WorkspaceDistiller(FakeNormalizer(), tmp_path)
    distiller.root = tmp_path / "pinned-distiller"
    (distiller.root / "scripts").mkdir(parents=True)
    (distiller.root / "scripts" / "crawl_blogger.py").write_text("# fake", encoding="utf-8")
    commands = []

    async def fake_commands(command, _timeout):
        commands.append(command)
        joined = " ".join(command)
        raw_dir = tmp_path / "distiller" / ("b" * 64) / "data"
        output_dir = tmp_path / "distiller" / ("b" * 64) / "output"
        if "crawl_blogger.py" in joined:
            details = "[" + ",".join(['{"note":{"title":"one"}}'] * 24) + "]"
            (raw_dir / "Creator_notes_details.json").write_text(details, encoding="utf-8")
            (raw_dir / "request_audit.json").write_text('{"request_count":4,"request_stats":{"profile":2,"detail":2}}', encoding="utf-8")
        elif "deep_analyze.py" in joined:
            (output_dir / "Creator_AI蒸馏任务.md").write_text("new report", encoding="utf-8")
        elif "analyze.py" in joined:
            (raw_dir / "Creator_analysis.json").write_text("{}", encoding="utf-8")

    distiller._run = fake_commands
    result = asyncio.run(
        distiller.distill(
            {
                "profile_url": "https://www.xiaohongshu.com/user/profile/creator",
                "platform": "xiaohongshu",
                "count": 30,
                "cache_key": "b" * 64,
                "collection_mode": "economy",
                "refresh_public_content": False,
                "request_budget": 45,
            },
            lambda _message: None,
        )
    )

    crawl = commands[0]
    assert "--economy" in crawl
    assert "--token" not in crawl
    assert "fake-token-never-sent" not in crawl
    assert crawl[crawl.index("--max-notes") + 1] == "30"
    assert crawl[crawl.index("--request-budget") + 1] == "45"
    assert result["raw"]["request_count"] == 4
    assert result["raw"]["request_stats"] == {"profile": 2, "detail": 2}


def test_economy_mode_pauses_before_analysis_when_effective_notes_are_below_eighty_percent(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKHUB_API_TOKEN", "fake-token-never-sent")
    distiller = WorkspaceDistiller(FakeNormalizer(), tmp_path)
    distiller.root = tmp_path / "pinned-distiller"
    (distiller.root / "scripts").mkdir(parents=True)
    (distiller.root / "scripts" / "crawl_blogger.py").write_text("# fake", encoding="utf-8")
    commands = []

    async def fake_commands(command, _timeout):
        commands.append(command)
        if "crawl_blogger.py" in " ".join(command):
            raw_dir = tmp_path / "distiller" / ("c" * 64) / "data"
            details = "[" + ",".join(['{"note":{"title":"one"}}'] * 23) + "]"
            (raw_dir / "Creator_notes_details.json").write_text(details, encoding="utf-8")
            (raw_dir / "request_audit.json").write_text('{"request_count":28}', encoding="utf-8")

    distiller._run = fake_commands
    with pytest.raises(RuntimeError, match="请求预算"):
        asyncio.run(
            distiller.distill(
                {
                    "profile_url": "https://www.xiaohongshu.com/user/profile/creator",
                    "platform": "xiaohongshu",
                    "count": 30,
                    "cache_key": "c" * 64,
                    "collection_mode": "economy",
                    "request_budget": 45,
                },
                lambda _message: None,
            )
        )

    assert len(commands) == 1


def test_douyin_economy_mode_reads_video_detail_artifact(tmp_path, monkeypatch):
    monkeypatch.setenv("TIKHUB_API_TOKEN", "fake-token-never-sent")
    distiller = WorkspaceDistiller(FakeNormalizer(), tmp_path)
    distiller.root = tmp_path / "pinned-distiller"
    (distiller.root / "scripts").mkdir(parents=True)
    (distiller.root / "scripts" / "crawl_blogger.py").write_text("# fake", encoding="utf-8")
    raw_dir = tmp_path / "distiller" / ("d" * 64) / "data"
    output_dir = tmp_path / "distiller" / ("d" * 64) / "output"

    async def fake_commands(command, _timeout):
        joined = " ".join(command)
        if "crawl_blogger.py" in joined:
            details = "[" + ",".join(['{"video":{"title":"one"}}'] * 24) + "]"
            (raw_dir / "Douyin Creator_videos_details.json").write_text(details, encoding="utf-8")
        elif "deep_analyze.py" in joined:
            (output_dir / "Douyin Creator_AI蒸馏任务.md").write_text("douyin report", encoding="utf-8")
        elif "analyze.py" in joined:
            (raw_dir / "Douyin Creator_analysis.json").write_text("{}", encoding="utf-8")

    distiller._run = fake_commands
    result = asyncio.run(
        distiller.distill(
            {
                "profile_url": "https://www.douyin.com/user/MS4wLjABAAAA-test",
                "platform": "douyin",
                "count": 30,
                "cache_key": "d" * 64,
                "collection_mode": "economy",
                "request_budget": 45,
            },
            lambda _message: None,
        )
    )

    assert result["name"] == "Douyin Creator"
    assert result["raw"]["details_file"] == "Douyin Creator_videos_details.json"
