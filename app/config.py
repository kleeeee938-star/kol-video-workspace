"""Environment-only configuration shared with legacy v2 services."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


class Settings:
    LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY", "")
    DASHSCOPE_API_KEY = LLM_API_KEY
    LLM_MODEL = os.getenv("LLM_MODEL", "qwen-plus")
    LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")

    DATA_ROOT = Path(os.getenv("DATA_ROOT", Path(__file__).parent / "data"))
    KB_ROOT = Path(os.getenv("KB_ROOT", "/app/knowledge-base" if Path("/app/knowledge-base").exists() else Path(__file__).parent.parent / "knowledge-base"))
    HOST = os.getenv("HOST", "0.0.0.0")
    PORT = int(os.getenv("PORT", "8000"))

    SESSION_DIR = DATA_ROOT / "sessions"
    TASK_DIR = DATA_ROOT / "tasks"
    GETNOTE_API_KEY = os.getenv("GETNOTE_API_KEY", "")
    GETNOTE_CLIENT_ID = os.getenv("GETNOTE_CLIENT_ID", "")
    GETNOTE_API_URL = os.getenv("GETNOTE_API_URL", "https://openapi.biji.com")
    GETNOTE_BIN = os.getenv("GETNOTE_BIN", "getnote")

    TIKHUB_API_TOKEN = os.getenv("TIKHUB_API_TOKEN", "")
    TIKHUB_RPS = os.getenv("TIKHUB_RPS", "10")
    BLOGGER_DISTILLER_DIR = Path(os.getenv("BLOGGER_DISTILLER_DIR", "/app/blogger-distiller"))
    BLOGGER_DISTILLER_DATA_DIR = Path(os.getenv("BLOGGER_DISTILLER_DATA_DIR", DATA_ROOT / "distiller_data"))
    BLOGGER_DISTILLER_OUTPUT_DIR = Path(os.getenv("BLOGGER_DISTILLER_OUTPUT_DIR", DATA_ROOT / "distiller_output"))
    CATEGORIES = {name: name for name in ["01-产品库", "02-爆文公式库", "03-博主库", "04-脚本产出"]}

    @property
    def kb_root_resolved(self) -> Path:
        if not self.KB_ROOT.exists():
            raise FileNotFoundError(f"知识库目录不存在: {self.KB_ROOT}")
        return self.KB_ROOT


settings = Settings()
for directory in [settings.DATA_ROOT, settings.SESSION_DIR, settings.TASK_DIR, settings.BLOGGER_DISTILLER_DATA_DIR, settings.BLOGGER_DISTILLER_OUTPUT_DIR]:
    directory.mkdir(parents=True, exist_ok=True)
