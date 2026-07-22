"""Run the pinned blogger-distiller scripts for the authenticated workspace."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse


class WorkspaceDistiller:
    def __init__(self, llm_service, data_root: Path) -> None:
        self.llm = llm_service
        self.root = Path(os.getenv("BLOGGER_DISTILLER_DIR", "/app/blogger-distiller"))
        self.data_root = Path(data_root) / "distiller"

    def configuration_error(self) -> str:
        if not os.getenv("TIKHUB_API_TOKEN", "").strip():
            return "尚未配置 TIKHUB_API_TOKEN，无法采集公开博主内容"
        if not (self.root / "scripts" / "crawl_blogger.py").is_file():
            return f"blogger-distiller 未安装到 {self.root}"
        return ""

    async def distill(self, payload: dict, progress: Callable[[str], None]) -> dict:
        identifier = payload.get("profile_url") or payload.get("xiaohongshu_id")
        safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', "-", identifier).strip("-")[:80] or "blogger"
        cache_key = str(payload.get("cache_key") or safe)
        work = self.data_root / cache_key
        raw_dir = work / "data"
        output_dir = work / "output"
        raw_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        platform = "douyin" if payload.get("platform") == "douyin" else "xhs"
        details_pattern = "*_videos_details.json" if platform == "douyin" else "*_notes_details.json"
        details_suffix = "_videos_details.json" if platform == "douyin" else "_notes_details.json"
        requested_count = int(payload.get("count", 50))

        cached_details = self._optional_newest(raw_dir, details_pattern)
        cached_count = self._valid_detail_count(cached_details)
        if cached_details and cached_count >= requested_count and not payload.get("refresh_public_content"):
            progress("正在复用已付费采集缓存")
            cached_report = self._optional_newest(output_dir, "*AI*任务*.md", recursive=True)
            result = await self.recover(
                {
                    "display_name": cached_details.name.removesuffix(details_suffix),
                    "details_file": cached_details,
                    "report_file": cached_report,
                    "root": work,
                },
                progress,
            )
            result["raw"].update(
                {
                    "cache_hit": True,
                    "cached_notes": cached_count,
                    "request_count": 0,
                    "request_stats": {},
                }
            )
            return result

        error = self.configuration_error()
        if error:
            raise RuntimeError(error)
        if payload.get("transcript_enabled"):
            config_dir = Path.home() / ".xiaohongshu"
            config_dir.mkdir(parents=True, exist_ok=True)
            config_path = config_dir / "tikhub_config.json"
            config = {}
            if config_path.is_file():
                try: config = json.loads(config_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError): config = {}
            config.update({"whisper_available": True, "whisper_model": os.getenv("WHISPER_MODEL", "base")})
            config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

        progress("采集公开笔记")
        identity_args = self._identity_args(payload, platform)
        audit_file = raw_dir / "request_audit.json"
        # The pinned crawler reads TIKHUB_API_TOKEN from the inherited environment.
        # Keeping the secret out of argv prevents it from appearing in process listings.
        crawl = [sys.executable, str(self.root / "scripts" / "crawl_blogger.py"), *identity_args, "-o", str(raw_dir), "--max-notes", str(requested_count), "--platform", platform]
        if payload.get("collection_mode", "economy") == "economy":
            crawl.append("--economy")
        crawl.extend(["--request-budget", str(int(payload.get("request_budget", requested_count + 15))), "--audit-file", str(audit_file)])
        if payload.get("transcript_enabled"): crawl.append("--transcript")
        await self._run(crawl, 3900)

        details = self._newest(raw_dir, details_pattern)
        effective_count = self._valid_detail_count(details)
        minimum_effective = (requested_count * 4 + 4) // 5
        if payload.get("collection_mode", "economy") == "economy" and effective_count < minimum_effective:
            raise RuntimeError(
                f"请求预算内只获得 {effective_count}/{requested_count} 条有效内容；"
                "已保留采集详情，请确认后再决定是否增加付费请求"
            )
        progress("统计内容规律")
        await self._run([sys.executable, str(self.root / "scripts" / "analyze.py"), str(details), "-o", str(raw_dir)], 600)

        analysis = self._matching_analysis(raw_dir, details)
        display_name = details.name.removesuffix(details_suffix)
        progress("生成蒸馏底稿")
        await self._run([
            sys.executable, str(self.root / "scripts" / "deep_analyze.py"), str(analysis), display_name,
            "-o", str(output_dir), "--details", str(details), "--mode", str(payload.get("mode", "A")),
        ], 600)

        task_file = self._newest(output_dir, "*AI蒸馏任务*.md", recursive=True)
        progress("LLM 规范化蒸馏报告")
        task_content = task_file.read_text(encoding="utf-8")
        result = await self.llm.normalize_blogger_report(display_name, task_content)
        audit = self._read_request_audit(audit_file)
        return {
            "name": display_name,
            "persona": str(result.get("persona", "")),
            "style_rules": list(result.get("style_rules") or []),
            "prohibited_styles": list(result.get("prohibited_styles") or []),
            "report": str(result.get("report") or task_content),
            "document": result.get("document"),
            "source_content": task_content,
            "raw": {
                "details_file": details.name,
                "analysis_file": analysis.name,
                "transcript_enabled": bool(payload.get("transcript_enabled")),
                "cache_hit": False,
                "cached_notes": cached_count,
                "request_count": int(audit.get("request_count", 0)),
                "request_stats": dict(audit.get("request_stats") or {}),
                "artifact_status": "report",
            },
        }

    async def recover(self, artifact: dict, progress: Callable[[str], None]) -> dict:
        """Rebuild a blogger draft from private-volume artifacts without TikHub."""
        display_name = str(artifact.get("display_name") or "恢复的博主")
        report_file = artifact.get("report_file")
        artifact_status = "report"
        details_file = artifact.get("details_file")
        if not report_file and details_file:
            details = Path(details_file)
            artifact_root = Path(artifact.get("root") or details.parent.parent)
            raw_dir = details.parent
            output_dir = artifact_root / "output"
            output_dir.mkdir(parents=True, exist_ok=True)

            progress("正在用已有详情生成本地分析")
            await self._run(
                [
                    sys.executable,
                    str(self.root / "scripts" / "analyze.py"),
                    str(details),
                    "-o",
                    str(raw_dir),
                ],
                600,
            )
            analysis = self._matching_analysis(raw_dir, details)
            await self._run(
                [
                    sys.executable,
                    str(self.root / "scripts" / "deep_analyze.py"),
                    str(analysis),
                    display_name,
                    "-o",
                    str(output_dir),
                    "--details",
                    str(details),
                    "--mode",
                    "A",
                ],
                600,
            )
            report_file = self._newest(output_dir, "*AI*任务*.md", recursive=True)
            artifact_status = "details"
        if not report_file:
            raise RuntimeError("缺少可恢复的蒸馏报告")
        progress("正在读取 Volume 中的已有报告")
        task_content = Path(report_file).read_text(encoding="utf-8")
        result = await self.llm.normalize_blogger_report(display_name, task_content)
        return {
            "name": display_name,
            "persona": str(result.get("persona", "")),
            "style_rules": list(result.get("style_rules") or []),
            "prohibited_styles": list(result.get("prohibited_styles") or []),
            "report": str(result.get("report") or task_content),
            "document": result.get("document"),
            "source_content": task_content,
            "raw": {"artifact_status": artifact_status, "tikhub_requests": 0},
        }

    async def _run(self, command: list[str], timeout: int) -> None:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(self.root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError("博主蒸馏步骤执行超时")
        if process.returncode != 0:
            message = output.decode("utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"博主蒸馏脚本失败（{process.returncode}）：{message}")

    @staticmethod
    def _newest(root: Path, pattern: str, recursive: bool = False) -> Path:
        files = list(root.rglob(pattern) if recursive else root.glob(pattern))
        if not files:
            raise RuntimeError(f"蒸馏产物缺失：{pattern}")
        return max(files, key=lambda item: item.stat().st_mtime)

    @staticmethod
    def _optional_newest(root: Path, pattern: str, recursive: bool = False) -> Path | None:
        files = list(root.rglob(pattern) if recursive else root.glob(pattern))
        return max(files, key=lambda item: item.stat().st_mtime) if files else None

    @staticmethod
    def _valid_detail_count(details: Path | None) -> int:
        if not details:
            return 0
        try:
            payload = json.loads(details.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        if not isinstance(payload, list):
            return 0
        return len([item for item in payload if isinstance(item, dict) and "_error" not in item])

    @staticmethod
    def _read_request_audit(path: Path) -> dict:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _matching_analysis(self, raw_dir: Path, details: Path) -> Path:
        expected_name = details.name.replace("_notes_details.json", "_analysis.json").replace("_videos_details.json", "_analysis.json")
        expected = raw_dir / expected_name
        return expected if expected.is_file() else self._newest(raw_dir, "*_analysis.json")

    @staticmethod
    def _identity_args(payload: dict, platform: str) -> list[str]:
        profile_url = str(payload.get("profile_url") or "").strip()
        account_id = str(payload.get("xiaohongshu_id") or "").strip()
        internal_id = ""
        if profile_url:
            path = unquote(urlparse(profile_url).path)
            pattern = r"/user/profile/([^/?#]+)" if platform == "xhs" else r"/user/([^/?#]+)"
            match = re.search(pattern, path)
            if match: internal_id = match.group(1)

        args = ["--user-id", internal_id] if internal_id else ([account_id] if account_id else [])
        if not args:
            raise RuntimeError("无法从主页链接识别账号 ID，请粘贴完整主页链接，或同时填写平台账号 ID")
        return args
