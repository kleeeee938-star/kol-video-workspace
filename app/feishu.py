"""Optional per-user Feishu OAuth and read-only Docx/Wiki snapshots."""

from __future__ import annotations

import base64
import asyncio
import hashlib
import ipaddress
import os
import re
import socket
from datetime import timedelta
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet

from app.workspace_db import utcnow


class FeishuService:
    api_base = "https://open.feishu.cn/open-apis"
    public_max_bytes = 5 * 1024 * 1024

    def __init__(self, public_transport=None, resolver=socket.getaddrinfo) -> None:
        self.app_id = os.getenv("FEISHU_APP_ID", "")
        self.app_secret = os.getenv("FEISHU_APP_SECRET", "")
        self.public_url = os.getenv("PUBLIC_URL", "").rstrip("/")
        encryption_secret = os.getenv("APP_ENCRYPTION_KEY", "")
        self._configuration = {
            "FEISHU_APP_ID": bool(self.app_id.strip()),
            "FEISHU_APP_SECRET": bool(self.app_secret.strip()),
            "PUBLIC_URL": bool(self.public_url.strip()),
            "APP_ENCRYPTION_KEY": bool(encryption_secret.strip()),
        }
        self._fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(encryption_secret.encode()).digest())) if encryption_secret else None
        self._public_transport = public_transport
        self._resolver = resolver

    @property
    def configured(self) -> bool:
        return not self.missing_variables

    @property
    def missing_variables(self) -> list[str]:
        return [name for name, present in self._configuration.items() if not present]

    @property
    def callback_url(self) -> str:
        return f"{self.public_url}/api/integrations/feishu/callback"

    def authorization_url(self, state: str) -> str:
        params = {"app_id": self.app_id, "redirect_uri": self.callback_url, "state": state}
        return "https://accounts.feishu.cn/open-apis/authen/v1/authorize?" + urlencode(params)

    def encrypt(self, value: str) -> str:
        if not self._fernet: raise RuntimeError("APP_ENCRYPTION_KEY 未配置")
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        if not self._fernet: raise RuntimeError("APP_ENCRYPTION_KEY 未配置")
        return self._fernet.decrypt(value.encode()).decode()

    async def exchange_code(self, code: str) -> dict:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{self.api_base}/authen/v2/oauth/token",
                json={"grant_type": "authorization_code", "client_id": self.app_id, "client_secret": self.app_secret, "code": code, "redirect_uri": self.callback_url},
            )
        response.raise_for_status(); data = response.json()
        if data.get("code", 0) not in {0, None}: raise RuntimeError(data.get("msg") or "飞书授权失败")
        return data.get("data") or data

    async def refresh_access_token(self, refresh_token: str) -> dict:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{self.api_base}/authen/v2/oauth/token",
                json={"grant_type": "refresh_token", "client_id": self.app_id, "client_secret": self.app_secret, "refresh_token": refresh_token},
            )
        response.raise_for_status(); data = response.json()
        if data.get("code", 0) not in {0, None}: raise RuntimeError(data.get("msg") or "飞书授权续期失败")
        return data.get("data") or data

    async def fetch_document(self, url: str, access_token: str) -> dict:
        match = re.search(r"/(docx|wiki)/([A-Za-z0-9_-]+)", url)
        if not match: raise ValueError("请输入有效的飞书 Docx 或 Wiki 链接")
        kind, token = match.groups()
        headers = {"Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient(timeout=30, headers=headers) as client:
            if kind == "wiki":
                resolved = await client.get(f"{self.api_base}/wiki/v2/spaces/get_node", params={"token": token})
                resolved.raise_for_status(); node_data = resolved.json().get("data", {}).get("node", {})
                if node_data.get("obj_type") != "docx": raise ValueError("当前 Wiki 节点不是飞书文档，v1 暂不读取表格或多维表格")
                token = node_data.get("obj_token", "")
            response = await client.get(f"{self.api_base}/docx/v1/documents/{token}/raw_content")
            response.raise_for_status(); payload = response.json()
        if payload.get("code", 0) != 0: raise RuntimeError(payload.get("msg") or "读取飞书文档失败")
        data = payload.get("data") or {}
        return {"external_id": token, "title": data.get("title") or "飞书文档", "content": data.get("content") or "", "revision": str(data.get("revision_id") or "latest")}

    async def fetch_public_document(self, url: str) -> dict:
        current_url = url.strip()
        headers = {"User-Agent": "Mozilla/5.0 (compatible; KOLWorkspace/3.0)", "Accept": "text/html,application/xhtml+xml"}
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, headers=headers, transport=self._public_transport) as client:
            for _ in range(4):
                await self._validate_public_url(current_url)
                async with client.stream("GET", current_url) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location", "")
                        if not location:
                            raise ValueError("飞书公开链接的重定向地址无效")
                        current_url = urljoin(current_url, location)
                        continue
                    if response.status_code in {401, 403}:
                        raise ValueError("该飞书文档需要登录，请绑定飞书或上传导出文件")
                    response.raise_for_status()
                    declared = int(response.headers.get("content-length") or 0)
                    if declared > self.public_max_bytes:
                        raise ValueError("飞书公开页面超过 5 MB 读取限制")
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.public_max_bytes:
                            raise ValueError("飞书公开页面超过 5 MB 读取限制")
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                return self._parse_public_html(raw, current_url)
        raise ValueError("飞书公开链接重定向次数过多")

    async def _validate_public_url(self, url: str) -> None:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed = host in {"feishu.cn", "larksuite.com"} or host.endswith(".feishu.cn") or host.endswith(".larksuite.com")
        if parsed.scheme != "https" or not allowed or parsed.username or parsed.password or parsed.port not in {None, 443}:
            raise ValueError("仅支持飞书或 Lark 的 HTTPS 公开文档链接")
        try:
            answers = await asyncio.to_thread(self._resolver, host, parsed.port or 443, type=socket.SOCK_STREAM)
            addresses = {item[4][0] for item in answers}
        except (OSError, socket.gaierror) as exc:
            raise ValueError("飞书公开链接域名无法解析") from exc
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValueError("飞书公开链接未通过网络安全校验")

    @staticmethod
    def _parse_public_html(raw: bytes, source_url: str) -> dict:
        soup = BeautifulSoup(raw, "html.parser")
        title_node = soup.select_one('meta[property="og:title"]')
        title = (title_node.get("content", "") if title_node else "") or (soup.title.get_text(" ", strip=True) if soup.title else "") or "飞书公开文档"
        root = soup.select_one("article, main, [data-docx-content]") or soup.body
        if root is None:
            raise ValueError("公开飞书页面中没有可读取的正文")
        for unsafe in root.select("script, style, noscript, template, nav, footer"):
            unsafe.decompose()
        content = "\n".join(line.strip() for line in root.get_text("\n").splitlines() if line.strip())
        lowered = content.lower()
        if len(content) < 10 or ("登录飞书" in content and len(content) < 200) or "sign in to lark" in lowered:
            raise ValueError("该飞书文档不是可匿名读取的公开文档，请绑定飞书或上传导出文件")
        match = re.search(r"/(?:docx|wiki)/([A-Za-z0-9_-]+)", urlsplit(source_url).path)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        return {"external_id": match.group(1) if match else digest, "title": title.strip(), "content": content, "revision": digest, "access_mode": "public"}


def token_expiry(seconds: int | None):
    return utcnow() + timedelta(seconds=max(int(seconds or 7200) - 60, 60))
