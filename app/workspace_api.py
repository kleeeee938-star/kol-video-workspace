"""Authenticated APIs for one team or self-hosted workspace."""

from __future__ import annotations

import hashlib
import hmac
import asyncio
import io
import json
import logging
import os
import secrets
import re
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, File, Form, HTTPException, Response, UploadFile, status
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from app.workspace_db import (
    AuditLog,
    Blogger,
    Database,
    DistillationJob,
    FormulaCandidate,
    FeishuConnection,
    ImportedSource,
    LoginSession,
    OAuthState,
    Product,
    ProductRevision,
    Project,
    ProjectHistory,
    ReportFeedback,
    ReportRevision,
    User,
    ViralItem,
    utcnow,
)
from app.feishu import FeishuService, token_expiry
from app.workspace_exports import export_docx, export_pdf, export_xlsx
from app.distillation_artifacts import DistillationArtifactStore
from app.reporting import ReportFormatError, distillation_data_source, document_to_text, normalize_report_document, plain_report_document

SESSION_COOKIE = "kol_session"
ASSET_ROLES = {"admin", "editor"}
ALL_ROLES = {"admin", "editor", "project_member"}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
logger = logging.getLogger(__name__)


def _safe_distillation_error(exc: Exception) -> tuple[str, str]:
    detail = str(exc)
    lowered = detail.lower()
    if "402" in lowered and ("payment" in lowered or "insufficient balance" in lowered or "requires payment" in lowered):
        return "tikhub_payment_required", "TikHub 可用余额不足；免费额度不适用于该端点，请充值后重试"
    if "请求预算" in detail or "request budget" in lowered:
        return "request_budget_exhausted", "已达到本次 TikHub 请求硬预算；已有采集结果已保留，请先检查任务详情再决定是否继续"
    return "distillation_failed", "博主蒸馏失败，请稍后重试；如持续失败请联系管理员查看任务日志"


class SetupRequest(BaseModel):
    username: str = Field(min_length=2, max_length=80)
    display_name: str = Field(default="", max_length=120)
    password: str = Field(min_length=10, max_length=200)
    setup_token: str = ""


class LoginRequest(BaseModel):
    username: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=1, max_length=200)


class RegistrationRequest(BaseModel):
    username: str = Field(min_length=2, max_length=80)
    display_name: str = Field(default="", max_length=120)
    password: str = Field(min_length=10, max_length=200)
    password_confirmation: str = Field(min_length=10, max_length=200)
    registration_token: str = ""


class UserInput(BaseModel):
    username: str = Field(min_length=2, max_length=80)
    display_name: str = Field(default="", max_length=120)
    password: str = Field(min_length=10, max_length=200)
    role: str = "project_member"


class UserPatch(BaseModel):
    role: str
    is_active: bool


class PasswordResetRequest(BaseModel):
    password: str = Field(min_length=10, max_length=200)
    password_confirmation: str = Field(min_length=10, max_length=200)


class ProductInput(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    brand: str = ""
    model: str = ""
    audience: str = ""
    selling_points: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    prohibited_claims: list[str] = Field(default_factory=list)
    notes: str = ""
    brief_content: str = ""


class ViralInput(BaseModel):
    platform: str = "other"
    source_url: str = ""
    title: str = Field(min_length=1, max_length=240)
    content: str = Field(min_length=1)
    transcript: str = ""


class FormulaPatch(BaseModel):
    category: str | None = None
    name: str | None = None
    template: str | None = None
    use_case: str | None = None
    evidence: str | None = None


class BloggerInput(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    platform: str = "other"
    profile_url: str = ""
    xiaohongshu_id: str = ""
    samples: list[str] = Field(default_factory=list)


class BloggerPatch(BaseModel):
    name: str | None = None
    profile_url: str | None = None
    xiaohongshu_id: str | None = None
    samples: list[str] | None = None
    persona: str | None = None
    style_rules: list[str] | None = None
    prohibited_styles: list[str] | None = None
    report: str | None = None


class DistillationJobInput(BaseModel):
    profile_url: str = ""
    xiaohongshu_id: str = ""
    count: int = 50
    transcript_enabled: bool = False
    mode: str = "A"
    collection_mode: str = "economy"
    refresh_public_content: bool = False


class ProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    product_id: int
    blogger_id: int | None = None
    formula_ids: list[int] = Field(default_factory=list)
    brief: str = ""


class StrategyPatch(BaseModel):
    strategy: str = Field(min_length=1)


class ScenesPatch(BaseModel):
    scenes: list[dict[str, Any]]


class FeishuImportInput(BaseModel):
    target_type: str
    name: str = Field(min_length=1, max_length=240)
    url: str
    platform: str = "other"
    content_kind: str = "raw"
    approval_mode: str = "draft"


class ImportTextInput(BaseModel):
    target_type: str
    name: str = Field(min_length=1, max_length=240)
    platform: str = "other"
    content: str = Field(min_length=1)
    content_kind: str = "raw"
    approval_mode: str = "draft"


class ReportFeedbackInput(BaseModel):
    feedback: str = Field(min_length=3, max_length=8_000)
    section_id: str = Field(default="", max_length=80)
    quoted_text: str = Field(default="", max_length=12_000)


def _hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _now_iso(value) -> str:
    return value.isoformat() if value else ""


def _distillation_identity(profile_url: str, account_id: str, platform: str) -> str:
    """Return a stable identity that excludes expiring share-link query strings."""
    normalized_platform = "douyin" if platform == "douyin" else "xiaohongshu"
    if profile_url:
        path = unquote(urlparse(profile_url).path)
        pattern = r"/user/([^/?#]+)" if normalized_platform == "douyin" else r"/user/profile/([^/?#]+)"
        match = re.search(pattern, path)
        if match:
            return f"{normalized_platform}:user:{match.group(1).strip().lower()}"
    if account_id.strip():
        return f"{normalized_platform}:account:{account_id.strip().lower()}"
    canonical_url = profile_url.strip().split("?", 1)[0].rstrip("/").lower()
    return f"{normalized_platform}:url:{canonical_url}"


def _distillation_cache_key(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _distillation_request_plan(count: int, collection_mode: str, cached_notes: int = 0) -> dict:
    remaining = max(0, count - cached_notes)
    if remaining == 0:
        request_min = request_max = request_budget = 0
    elif collection_mode == "economy":
        request_min = remaining + 3
        request_max = remaining + 10
        request_budget = remaining + 15
    else:
        request_min = remaining + 13
        request_max = remaining + 30
        request_budget = remaining + 45
    return {
        "request_min": request_min,
        "request_max": request_max,
        "request_budget": request_budget,
    }


def _distillation_idempotency_key(identity: str, payload: DistillationJobInput) -> str:
    data = {
        "identity": identity,
        "count": payload.count,
        "transcript_enabled": payload.transcript_enabled,
        "mode": payload.mode,
        "collection_mode": payload.collection_mode,
        "refresh_public_content": payload.refresh_public_content,
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()


def build_workspace_router(database: Database, llm_service: Any, data_dir: Path, distiller_service: Any | None = None) -> APIRouter:
    router = APIRouter(prefix="/api")
    feishu = FeishuService()
    artifact_store = DistillationArtifactStore(Path(data_dir) / "distiller")
    login_failures: dict[str, list] = {}
    distillation_lock = asyncio.Lock()

    def require_distiller_configuration() -> None:
        if distiller_service is None:
            raise HTTPException(status_code=503, detail="博主蒸馏服务未配置")
        checker = getattr(distiller_service, "configuration_error", None)
        if checker:
            error = checker()
            if error: raise HTTPException(status_code=503, detail=error)

    def update_distillation_progress(job_id: str, message: str) -> None:
        with database.sessions() as progress_db:
            job = progress_db.get(DistillationJob, job_id)
            if job:
                job.progress = message[:240]
                progress_db.commit()

    def cached_distillation_notes(cache_key: str) -> int:
        if not cache_key:
            return 0
        cache_root = Path(data_dir) / "distiller" / cache_key / "data"
        counts = []
        details_files = (
            list(cache_root.glob("*_notes_details.json"))
            + list(cache_root.glob("*_videos_details.json"))
            + list(cache_root.glob("*_details_partial.json"))
            if cache_root.is_dir()
            else []
        )
        for details in details_files:
            try:
                payload = json.loads(details.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, list):
                counts.append(len([item for item in payload if isinstance(item, dict) and "_error" not in item]))
        return max(counts, default=0)

    def distillation_audit_snapshot(cache_key: str) -> tuple[dict, int]:
        if not cache_key:
            return {}, 0
        raw_dir = Path(data_dir) / "distiller" / cache_key / "data"
        audit_data = {}
        try:
            value = json.loads((raw_dir / "request_audit.json").read_text(encoding="utf-8"))
            if isinstance(value, dict):
                audit_data = value
        except (OSError, json.JSONDecodeError):
            pass
        return audit_data, cached_distillation_notes(cache_key)

    async def normalize_import_target(db: Session, target_type: str, target: Any, name: str, text: str, content_kind: str, approval_mode: str, user: User) -> None:
        if content_kind not in {"raw", "report"}: raise HTTPException(status_code=422, detail="内容类型必须是 raw 或 report")
        if approval_mode not in {"draft", "approved"}: raise HTTPException(status_code=422, detail="入库方式必须是 draft 或 approved")
        if content_kind != "report": return
        if target_type == "product": raise HTTPException(status_code=422, detail="产品 Brief 不使用报告解析模式")
        try:
            if target_type == "viral":
                result = await llm_service.normalize_viral_report(text)
                document, report = report_document_from_result(result, title=report_title("viral", target))
                target.status = approval_mode
                create_report_revision(db, asset_type="viral", item=target, document=document, report=report, user=user, source_content=text, source_kind="imported_report")
                for raw in result.get("formulas") or []:
                    db.add(FormulaCandidate(viral_item_id=target.id, category=str(raw.get("category", "结构公式")), name=str(raw.get("name", "未命名公式")), template=str(raw.get("template", "")), use_case=str(raw.get("use_case", "")), evidence=str(raw.get("evidence", "")), created_by=user.id, status="approved" if approval_mode == "approved" else "draft", approved_by=user.id if approval_mode == "approved" else None))
            else:
                result = await llm_service.normalize_blogger_report(name, text)
                document, report = report_document_from_result(result, title=report_title("blogger", target))
                target.samples = []; target.persona = str(result.get("persona", "")); target.style_rules = list(result.get("style_rules") or []); target.prohibited_styles = list(result.get("prohibited_styles") or []); target.status = approval_mode
                create_report_revision(db, asset_type="blogger", item=target, document=document, report=report, user=user, source_content=text, source_kind="imported_report")
                if approval_mode == "approved": target.approved_by = user.id
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"报告规范解析失败：{exc}") from exc

    async def execute_distillation(job_id: str) -> None:
        async with distillation_lock:
            with database.sessions() as task_db:
                job = task_db.get(DistillationJob, job_id)
                if not job: return
                pending_feedback_id = int((job.result or {}).get("feedback_id") or 0)
                job.status = "running"; job.progress = "正在准备采集"; job.error = ""; task_db.commit()
                payload = {
                    "profile_url": job.profile_url,
                    "xiaohongshu_id": job.xiaohongshu_id,
                    "platform": job.platform,
                    "count": job.count,
                    "transcript_enabled": job.transcript_enabled,
                    "mode": job.mode,
                    "collection_mode": job.collection_mode,
                    "refresh_public_content": job.refresh_public_content,
                    "request_budget": job.request_budget,
                    "cache_key": job.cache_key,
                }
            try:
                if distiller_service is None: raise RuntimeError("博主蒸馏服务未配置")
                result = await distiller_service.distill(payload, lambda message: update_distillation_progress(job_id, message))
                with database.sessions() as task_db:
                    job = task_db.get(DistillationJob, job_id); blogger = task_db.get(Blogger, job.blogger_id) if job else None
                    if not job or not blogger: return
                    blogger.name = str(result.get("name") or blogger.name); blogger.persona = str(result.get("persona", "")); blogger.style_rules = list(result.get("style_rules") or []); blogger.prohibited_styles = list(result.get("prohibited_styles") or []); blogger.status = "draft"; blogger.distillation_version += 1
                    document, report = report_document_from_result(result, title=report_title("blogger", blogger))
                    owner = task_db.get(User, job.created_by) if job.created_by else None
                    initial_revision = create_report_revision(
                        task_db,
                        asset_type="blogger",
                        item=blogger,
                        document=document,
                        report=report,
                        user=owner,
                        source_content=str(result.get("source_content", "")),
                        source_kind="distillation_task",
                    )
                    task_db.flush()
                    if pending_feedback_id:
                        feedback = task_db.get(ReportFeedback, pending_feedback_id)
                        if feedback and feedback.status == "collection_queued":
                            analysis_source = distillation_data_source(initial_revision.source_content or initial_revision.report)
                            revised = await llm_service.revise_report(
                                "blogger",
                                report_title("blogger", blogger),
                                analysis_source,
                                initial_revision.document,
                                feedback.feedback,
                            )
                            revised_document, revised_report = report_document_from_result(revised, title=report_title("blogger", blogger))
                            require_substantive_feedback_document(revised_document, analysis_source)
                            applied_revision = create_report_revision(
                                task_db,
                                asset_type="blogger",
                                item=blogger,
                                document=revised_document,
                                report=revised_report,
                                user=owner,
                                source_content=initial_revision.source_content,
                                source_kind="collection_feedback_rewrite",
                            )
                            task_db.flush()
                            feedback.status = "applied"; feedback.result_revision_id = applied_revision.id; feedback.applied_at = utcnow()
                    job.blogger_name = blogger.name
                    raw_result = dict(result.get("raw") or {})
                    job.result = raw_result
                    job.request_count = int(raw_result.get("request_count", raw_result.get("tikhub_requests", 0)) or 0)
                    job.request_stats = dict(raw_result.get("request_stats") or {})
                    job.cache_hit = bool(raw_result.get("cache_hit", False))
                    job.artifact_status = str(raw_result.get("artifact_status") or "report")
                    job.stage = "completed"
                    job.status = "completed"; job.progress = "蒸馏完成"; task_db.commit()
            except Exception as exc:
                logger.exception("Distillation job %s failed", job_id)
                error_code, safe_message = _safe_distillation_error(exc)
                with database.sessions() as task_db:
                    job = task_db.get(DistillationJob, job_id)
                    if job:
                        audit_data, cached_notes = distillation_audit_snapshot(job.cache_key)
                        job.status = "paused" if error_code == "request_budget_exhausted" else "failed"
                        job.error = safe_message
                        job.progress = "已达请求预算，等待确认" if error_code == "request_budget_exhausted" else "蒸馏失败"
                        job.request_count = int(audit_data.get("request_count", job.request_count) or 0)
                        job.request_stats = dict(audit_data.get("request_stats") or job.request_stats or {})
                        job.artifact_status = "details" if cached_notes else "none"
                        job.stage = "collection"
                        job.result = {**(job.result or {}), "error_code": error_code, "cached_notes": cached_notes}
                        task_db.commit()

    def get_db():
        yield from database.session()

    def current_user(
        session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE),
        db: Session = Depends(get_db),
    ) -> User:
        if not session_token:
            raise HTTPException(status_code=401, detail="请先登录")
        token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
        login = db.scalar(select(LoginSession).where(LoginSession.token_hash == token_hash))
        if not login or login.expires_at.replace(tzinfo=None) <= utcnow().replace(tzinfo=None):
            raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
        user = db.get(User, login.user_id)
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="账号已停用")
        return user

    def require_roles(*roles: str) -> Callable:
        def dependency(user: User = Depends(current_user)) -> User:
            if user.role not in roles:
                raise HTTPException(status_code=403, detail="当前账号没有执行此操作的权限")
            return user
        return dependency

    require_admin = require_roles("admin")
    require_asset_editor = require_roles(*ASSET_ROLES)

    def audit(db: Session, user: User | None, action: str, entity: str, entity_id: Any = "", detail: dict | None = None):
        db.add(AuditLog(user_id=user.id if user else None, action=action, entity_type=entity, entity_id=str(entity_id), detail=detail or {}))

    def report_asset(db: Session, asset_type: str, asset_id: int):
        if asset_type == "viral":
            return _get(db, ViralItem, asset_id, "爆文")
        if asset_type == "blogger":
            return _get(db, Blogger, asset_id, "博主")
        raise HTTPException(status_code=422, detail="报告类型仅支持爆文或博主")

    def report_title(asset_type: str, item: Any) -> str:
        return f"{item.title if asset_type == 'viral' else item.name}{'爆文拆解' if asset_type == 'viral' else '博主蒸馏'}报告"

    def report_document_from_result(result: dict, *, title: str) -> tuple[dict, str]:
        try:
            raw_document = result.get("document") if isinstance(result, dict) else None
            if raw_document:
                document = normalize_report_document(raw_document, fallback_title=title)
                report = str(result.get("report") or document_to_text(document))
            else:
                report = str(result.get("report", ""))
                document = plain_report_document(report, title=title)
        except ReportFormatError as exc:
            raise HTTPException(status_code=422, detail=f"报告格式不合规：{exc}") from exc
        return document, report

    def require_substantive_feedback_document(document: dict, source_content: str) -> None:
        """Do not let a feedback rewrite replace a detailed report with a one-line summary."""
        source_length = len(source_content.strip())
        if source_length < 2_400:
            return
        report_length = len(document_to_text(document))
        minimum_length = min(1_600, max(800, source_length // 5))
        if report_length < minimum_length:
            raise HTTPException(
                status_code=422,
                detail="反馈后的报告内容过短，为避免覆盖原有完整报告，未保存。请重新生成完整结构化报告。",
            )

    def create_report_revision(
        db: Session,
        *,
        asset_type: str,
        item: Any,
        document: dict,
        report: str,
        user: User | None,
        source_content: str = "",
        source_kind: str = "generated",
    ) -> ReportRevision:
        next_version = (db.scalar(select(func.max(ReportRevision.version)).where(ReportRevision.asset_type == asset_type, ReportRevision.asset_id == item.id)) or 0) + 1
        revision = ReportRevision(
            asset_type=asset_type,
            asset_id=item.id,
            version=next_version,
            document=document,
            report=report,
            source_content=source_content,
            source_kind=source_kind,
            created_by=user.id if user else None,
        )
        item.report = report
        item.report_document = document
        db.add(revision)
        return revision

    def current_report_revision(db: Session, asset_type: str, item: Any, user: User) -> ReportRevision:
        revision = db.scalar(
            select(ReportRevision)
            .where(ReportRevision.asset_type == asset_type, ReportRevision.asset_id == item.id)
            .order_by(ReportRevision.version.desc())
        )
        if revision:
            return revision
        try:
            document = item.report_document or plain_report_document(item.report, title=report_title(asset_type, item))
            document = normalize_report_document(document, fallback_title=report_title(asset_type, item))
        except ReportFormatError as exc:
            document = plain_report_document(
                "这是一份历史原始底稿，已检测到技术指令。提交反馈后会将其中的内容结论整理为可读报告。",
                title=report_title(asset_type, item),
            )
            revision = create_report_revision(
                db,
                asset_type=asset_type,
                item=item,
                document=document,
                report=document_to_text(document),
                user=user,
                source_content=item.report,
                source_kind="legacy_raw",
            )
            db.commit(); db.refresh(revision)
            return revision
        revision = create_report_revision(db, asset_type=asset_type, item=item, document=document, report=document_to_text(document), user=user, source_kind="legacy")
        db.commit(); db.refresh(revision)
        return revision

    def report_revision_payload(item: ReportRevision) -> dict:
        return {"id": item.id, "version": item.version, "report": item.report, "document": item.document or {}, "source_kind": item.source_kind, "has_source": bool(item.source_content), "created_at": _now_iso(item.created_at)}

    def report_feedback_payload(item: ReportFeedback) -> dict:
        return {"id": item.id, "revision_id": item.revision_id, "section_id": item.section_id, "quoted_text": item.quoted_text, "feedback": item.feedback, "status": item.status, "result_revision_id": item.result_revision_id, "created_at": _now_iso(item.created_at), "applied_at": _now_iso(item.applied_at)}

    def requested_collection_increment(feedback: str) -> int:
        match = re.search(r"(?:多蒸|多采|补充|增加)\s*(\d+)\s*条", feedback)
        return int(match.group(1)) if match else 0

    def collection_feedback_plan(item: Blogger, additional_count: int) -> dict:
        if not item.profile_url and not item.xiaohongshu_id:
            raise HTTPException(status_code=422, detail="补充采集前请先填写博主主页链接或小红书 ID")
        identity = _distillation_identity(item.profile_url, item.xiaohongshu_id, item.platform)
        cache_key = _distillation_cache_key(identity)
        cached_count = cached_distillation_notes(cache_key)
        target_count = cached_count + additional_count
        if target_count > 200:
            raise HTTPException(status_code=422, detail="单次补充后的蒸馏总量最多 200 条")
        request_plan = _distillation_request_plan(target_count, "economy", cached_count)
        return {"cache_key": cache_key, "cached_count": cached_count, "additional_count": additional_count, "target_count": target_count, **request_plan}

    def create_login(response: Response, user: User, db: Session) -> None:
        token = secrets.token_urlsafe(32)
        db.add(LoginSession(token_hash=hashlib.sha256(token.encode()).hexdigest(), user_id=user.id, expires_at=utcnow() + timedelta(days=7)))
        db.commit()
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=7 * 24 * 60 * 60,
            httponly=True,
            secure=os.getenv("APP_ENV") == "production",
            samesite="lax",
        )

    @router.get("/auth/setup-status")
    def setup_status(db: Session = Depends(get_db)):
        return {"setup_required": (db.scalar(select(func.count(User.id))) or 0) == 0}

    @router.get("/auth/registration-status")
    def registration_status():
        return {"enabled": bool(os.getenv("APP_REGISTRATION_TOKEN", "").strip())}

    @router.post("/auth/register", status_code=201)
    def register(payload: RegistrationRequest, response: Response, db: Session = Depends(get_db)):
        if (db.scalar(select(func.count(User.id))) or 0) == 0:
            raise HTTPException(status_code=409, detail="请先由部署者初始化管理员")
        expected = os.getenv("APP_REGISTRATION_TOKEN", "").strip()
        if not expected:
            raise HTTPException(status_code=503, detail="团队自助注册尚未开放，请联系管理员")
        if not hmac.compare_digest(payload.registration_token, expected):
            raise HTTPException(status_code=403, detail="团队注册码不正确")
        if payload.password != payload.password_confirmation:
            raise HTTPException(status_code=422, detail="两次输入的密码不一致")
        username = payload.username.strip()
        if db.scalar(select(User).where(func.lower(User.username) == username.lower())):
            raise HTTPException(status_code=409, detail="用户名已存在")
        user = User(username=username, display_name=payload.display_name.strip(), password_hash=_hash_password(payload.password), role="project_member")
        db.add(user); db.flush(); audit(db, user, "self_register", "user", user.id, {"role": user.role}); db.commit()
        create_login(response, user, db)
        return _user_dict(user)

    @router.post("/auth/setup", status_code=201)
    def setup(payload: SetupRequest, response: Response, db: Session = Depends(get_db)):
        if (db.scalar(select(func.count(User.id))) or 0) > 0:
            raise HTTPException(status_code=409, detail="系统已完成初始化")
        expected = os.getenv("APP_SETUP_TOKEN", "")
        if not expected:
            raise HTTPException(status_code=503, detail="服务器尚未配置 APP_SETUP_TOKEN，管理员初始化已禁用")
        if not hmac.compare_digest(payload.setup_token, expected):
            raise HTTPException(status_code=403, detail="初始化口令不正确")
        user = User(username=payload.username.strip(), display_name=payload.display_name.strip(), password_hash=_hash_password(payload.password), role="admin")
        db.add(user)
        db.flush()
        audit(db, user, "setup", "user", user.id)
        db.commit()
        create_login(response, user, db)
        return _user_dict(user)

    @router.post("/auth/login")
    def login(payload: LoginRequest, response: Response, db: Session = Depends(get_db)):
        key = payload.username.strip().lower()
        recent = [item for item in login_failures.get(key, []) if item > utcnow() - timedelta(minutes=10)]
        if len(recent) >= 5:
            raise HTTPException(status_code=429, detail="登录失败次数过多，请十分钟后再试")
        user = db.scalar(select(User).where(func.lower(User.username) == key))
        if not user or not _verify_password(payload.password, user.password_hash):
            recent.append(utcnow()); login_failures[key] = recent
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        if not user.is_active:
            raise HTTPException(status_code=401, detail="账号已停用")
        login_failures.pop(key, None)
        create_login(response, user, db)
        return _user_dict(user)

    @router.get("/auth/me")
    def me(user: User = Depends(current_user)):
        return _user_dict(user)

    @router.post("/auth/logout", status_code=204)
    def logout(response: Response, session_token: str | None = Cookie(default=None, alias=SESSION_COOKIE), db: Session = Depends(get_db)):
        if session_token:
            token_hash = hashlib.sha256(session_token.encode()).hexdigest()
            login_session = db.scalar(select(LoginSession).where(LoginSession.token_hash == token_hash))
            if login_session:
                db.delete(login_session)
                db.commit()
        response.delete_cookie(SESSION_COOKIE)

    @router.get("/users")
    def list_users(db: Session = Depends(get_db), _admin: User = Depends(require_admin)):
        return {"items": [_user_dict(item) for item in db.scalars(select(User).order_by(User.created_at)).all()]}

    @router.post("/users", status_code=201)
    def create_user(payload: UserInput, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
        if payload.role not in ALL_ROLES:
            raise HTTPException(status_code=422, detail="角色必须是 admin、editor 或 project_member")
        if db.scalar(select(User).where(func.lower(User.username) == payload.username.strip().lower())):
            raise HTTPException(status_code=409, detail="用户名已存在")
        user = User(username=payload.username.strip(), display_name=payload.display_name.strip(), password_hash=_hash_password(payload.password), role=payload.role)
        db.add(user); db.flush(); audit(db, admin, "create", "user", user.id, {"role": user.role}); db.commit()
        return _user_dict(user)

    @router.patch("/users/{item_id}")
    def update_user(item_id: int, payload: UserPatch, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
        if payload.role not in ALL_ROLES:
            raise HTTPException(status_code=422, detail="角色必须是 admin、editor 或 project_member")
        item = _get(db, User, item_id, "用户")
        removes_active_admin = item.role == "admin" and item.is_active and (payload.role != "admin" or not payload.is_active)
        if removes_active_admin:
            active_admins = db.scalar(select(func.count(User.id)).where(User.role == "admin", User.is_active.is_(True))) or 0
            if active_admins <= 1:
                raise HTTPException(status_code=409, detail="必须至少保留一名启用中的管理员")
        item.role = payload.role; item.is_active = payload.is_active
        if not item.is_active:
            for login_session in db.scalars(select(LoginSession).where(LoginSession.user_id == item.id)).all():
                db.delete(login_session)
        audit(db, admin, "update", "user", item.id, {"role": item.role, "is_active": item.is_active}); db.commit(); db.refresh(item)
        return _user_dict(item)

    @router.post("/users/{item_id}/reset-password", status_code=204)
    def reset_user_password(item_id: int, payload: PasswordResetRequest, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
        if payload.password != payload.password_confirmation:
            raise HTTPException(status_code=422, detail="两次输入的密码不一致")
        item = _get(db, User, item_id, "用户")
        item.password_hash = _hash_password(payload.password)
        for login_session in db.scalars(select(LoginSession).where(LoginSession.user_id == item.id)).all():
            db.delete(login_session)
        audit(db, admin, "reset_password", "user", item.id); db.commit()

    @router.get("/products")
    def list_products(db: Session = Depends(get_db), user: User = Depends(current_user)):
        query = select(Product).order_by(Product.updated_at.desc())
        if user.role == "project_member": query = query.where(Product.status == "approved")
        return {"items": [_product_dict(item) for item in db.scalars(query).all()]}

    @router.post("/products", status_code=201)
    def create_product(payload: ProductInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = Product(**payload.model_dump(), created_by=user.id)
        db.add(item); db.flush(); _save_product_revision(db, item, user.id); audit(db, user, "create", "product", item.id); db.commit(); db.refresh(item)
        return _product_dict(item)

    @router.patch("/products/{item_id}")
    def update_product(item_id: int, payload: ProductInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, Product, item_id, "产品")
        brief_changed = payload.brief_content != item.brief_content
        for key, value in payload.model_dump().items(): setattr(item, key, value)
        item.version += 1
        if brief_changed:
            projects = db.scalars(select(Project).where(Project.product_id == item.id)).all()
            for project in projects:
                db.add(ProjectHistory(project_id=project.id, reason="product_updated", snapshot=_project_dict(project), created_by=user.id))
                project.product_version = item.version
                if project.strategy.strip(): project.strategy_status = "stale"
                if project.scenes: project.script_status = "stale"
        _save_product_revision(db, item, user.id); audit(db, user, "update", "product", item.id); db.commit(); db.refresh(item)
        return _product_dict(item)

    @router.delete("/products/{item_id}", status_code=204)
    def delete_product(item_id: int, replacement_product_id: int | None = None, db: Session = Depends(get_db), user: User = Depends(require_admin)):
        item = _get(db, Product, item_id, "产品")
        projects = db.scalars(select(Project).where(Project.product_id == item.id)).all()
        if projects and replacement_product_id is None:
            raise HTTPException(status_code=409, detail={"message": "该 Brief 正被项目引用，请先选择替代 Brief", "project_ids": [p.id for p in projects]})
        replacement = None
        if projects:
            if replacement_product_id == item.id: raise HTTPException(status_code=422, detail="替代 Brief 不能是待删除 Brief")
            replacement = _get(db, Product, replacement_product_id, "替代产品")
            for project in projects:
                db.add(ProjectHistory(project_id=project.id, reason="product_replaced", snapshot=_project_dict(project), created_by=user.id))
                project.product_id = replacement.id
                project.product_version = replacement.version
                if project.strategy.strip(): project.strategy_status = "stale"
                if project.scenes: project.script_status = "stale"
        _delete_import_sources(db, data_dir, "product", item.id)
        db.delete(item); audit(db, user, "delete", "product", item.id, {"replacement_product_id": replacement.id if replacement else None}); db.commit()

    @router.get("/viral-items")
    def list_viral(db: Session = Depends(get_db), user: User = Depends(current_user)):
        if user.role == "project_member": return {"items": []}
        return {"items": [_viral_dict(item) for item in db.scalars(select(ViralItem).order_by(ViralItem.updated_at.desc())).all()]}

    @router.post("/viral-items", status_code=201)
    def create_viral(payload: ViralInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = ViralItem(**payload.model_dump(), created_by=user.id)
        db.add(item); db.flush(); audit(db, user, "create", "viral_item", item.id); db.commit(); db.refresh(item)
        return _viral_dict(item)

    @router.patch("/viral-items/{item_id}")
    def update_viral(item_id: int, payload: ViralInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, ViralItem, item_id, "爆文")
        for key, value in payload.model_dump().items(): setattr(item, key, value)
        audit(db, user, "update", "viral_item", item.id); db.commit(); db.refresh(item); return _viral_dict(item)

    @router.delete("/viral-items/{item_id}", status_code=204)
    def delete_viral(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, ViralItem, item_id, "爆文")
        for formula in db.scalars(select(FormulaCandidate).where(FormulaCandidate.viral_item_id == item.id)).all():
            if formula.status == "approved": formula.viral_item_id = None
            else: db.delete(formula)
        _delete_import_sources(db, data_dir, "viral", item.id)
        db.delete(item); audit(db, user, "delete", "viral_item", item.id); db.commit()

    @router.post("/viral-items/{item_id}/analyze")
    async def analyze_viral(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, ViralItem, item_id, "爆文")
        try:
            result = await llm_service.analyze_viral(f"标题：{item.title}\n正文：{item.content}\n口播：{item.transcript}")
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"拆解失败：{exc}") from exc
        document, report = report_document_from_result(result, title=report_title("viral", item))
        item.status = "review"
        revision = create_report_revision(
            db,
            asset_type="viral",
            item=item,
            document=document,
            report=report,
            user=user,
            source_content=f"标题：{item.title}\n正文：{item.content}\n口播：{item.transcript}",
            source_kind="analysis_input",
        )
        for previous in db.scalars(select(FormulaCandidate).where(FormulaCandidate.viral_item_id == item.id, FormulaCandidate.status == "draft")).all():
            db.delete(previous)
        candidates = []
        for raw in result.get("formulas") or []:
            candidate = FormulaCandidate(
                viral_item_id=item.id, category=str(raw.get("category", "结构公式")), name=str(raw.get("name", "未命名公式")),
                template=str(raw.get("template", "")), use_case=str(raw.get("use_case", "")), evidence=str(raw.get("evidence", "")), created_by=user.id,
            )
            db.add(candidate); db.flush(); candidates.append(candidate)
        audit(db, user, "analyze", "viral_item", item.id, {"candidate_count": len(candidates)}); db.commit()
        data = _viral_dict(item); data["revision"] = report_revision_payload(revision); data["candidates"] = [_formula_dict(x) for x in candidates]; return data

    @router.get("/viral-items/{item_id}/formula-candidates")
    def viral_candidates(item_id: int, db: Session = Depends(get_db), _user: User = Depends(require_asset_editor)):
        _get(db, ViralItem, item_id, "爆文")
        items = db.scalars(select(FormulaCandidate).where(FormulaCandidate.viral_item_id == item_id, FormulaCandidate.status == "draft").order_by(FormulaCandidate.updated_at.desc())).all()
        return {"items": [_formula_dict(item) for item in items]}

    @router.get("/reports/{asset_type}/{asset_id}/revisions")
    def list_report_revisions(asset_type: str, asset_id: int, db: Session = Depends(get_db), _user: User = Depends(current_user)):
        report_asset(db, asset_type, asset_id)
        items = db.scalars(
            select(ReportRevision)
            .where(ReportRevision.asset_type == asset_type, ReportRevision.asset_id == asset_id)
            .order_by(ReportRevision.version.desc())
        ).all()
        return {"items": [report_revision_payload(item) for item in items]}

    @router.get("/reports/{asset_type}/{asset_id}/feedback")
    def list_report_feedback(asset_type: str, asset_id: int, db: Session = Depends(get_db), _user: User = Depends(current_user)):
        report_asset(db, asset_type, asset_id)
        items = db.scalars(
            select(ReportFeedback)
            .where(ReportFeedback.asset_type == asset_type, ReportFeedback.asset_id == asset_id)
            .order_by(ReportFeedback.created_at.desc())
        ).all()
        return {"items": [report_feedback_payload(item) for item in items]}

    @router.post("/reports/{asset_type}/{asset_id}/feedback", status_code=201)
    async def submit_report_feedback(asset_type: str, asset_id: int, payload: ReportFeedbackInput, response: Response, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = report_asset(db, asset_type, asset_id)
        revision = current_report_revision(db, asset_type, item, user)
        feedback = ReportFeedback(
            asset_type=asset_type,
            asset_id=asset_id,
            revision_id=revision.id,
            section_id=payload.section_id.strip(),
            quoted_text=payload.quoted_text.strip(),
            feedback=payload.feedback.strip(),
            created_by=user.id,
        )
        db.add(feedback)
        db.flush()
        additional_count = requested_collection_increment(feedback.feedback) if asset_type == "blogger" else 0
        if additional_count:
            plan = collection_feedback_plan(item, additional_count)
            feedback.status = "awaiting_collection_confirmation"
            audit(db, user, "plan_collection_feedback", "blogger_report", asset_id, {"feedback_id": feedback.id, **plan})
            db.commit(); db.refresh(feedback)
            response.status_code = status.HTTP_202_ACCEPTED
            return {"feedback": report_feedback_payload(feedback), "collection": {key: value for key, value in plan.items() if key != "cache_key"}}
        try:
            source_content = revision.source_content or revision.report
            analysis_source = distillation_data_source(source_content)
            result = await llm_service.revise_report(
                asset_type,
                report_title(asset_type, item),
                analysis_source,
                revision.document or {},
                feedback.feedback,
            )
            document, report = report_document_from_result(result, title=report_title(asset_type, item))
            require_substantive_feedback_document(document, analysis_source)
        except HTTPException:
            feedback.status = "format_rejected"; db.commit(); raise
        except Exception as exc:
            feedback.status = "failed"; db.commit()
            raise HTTPException(status_code=503, detail=f"根据反馈修改报告失败：{exc}") from exc
        next_revision = create_report_revision(
            db,
            asset_type=asset_type,
            item=item,
            document=document,
            report=report,
            user=user,
            source_content=source_content,
            source_kind="feedback_rewrite",
        )
        db.flush()
        feedback.status = "applied"; feedback.result_revision_id = next_revision.id; feedback.applied_at = utcnow()
        audit(db, user, "apply_feedback", f"{asset_type}_report", asset_id, {"feedback_id": feedback.id, "revision": next_revision.version})
        db.commit(); db.refresh(next_revision); db.refresh(feedback)
        return {"feedback": report_feedback_payload(feedback), "current_revision": report_revision_payload(next_revision)}

    @router.post("/reports/blogger/{asset_id}/feedback/{feedback_id}/confirm-collection", status_code=202)
    def confirm_feedback_collection(asset_id: int, feedback_id: int, background: BackgroundTasks, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = report_asset(db, "blogger", asset_id)
        feedback = db.scalar(select(ReportFeedback).where(ReportFeedback.id == feedback_id, ReportFeedback.asset_type == "blogger", ReportFeedback.asset_id == asset_id))
        if not feedback:
            raise HTTPException(status_code=404, detail="补充采集反馈不存在")
        if feedback.status != "awaiting_collection_confirmation":
            raise HTTPException(status_code=409, detail="该反馈不等待采集确认")
        additional_count = requested_collection_increment(feedback.feedback)
        if not additional_count:
            raise HTTPException(status_code=422, detail="反馈中没有可确认的新增采集数量")
        plan = collection_feedback_plan(item, additional_count)
        require_distiller_configuration()
        job_payload = DistillationJobInput(
            profile_url=item.profile_url,
            xiaohongshu_id=item.xiaohongshu_id,
            count=plan["target_count"],
            transcript_enabled=False,
            mode="A",
            collection_mode="economy",
        )
        job_data = create_distillation_job(job_payload, background, db, user)
        job = db.get(DistillationJob, job_data["id"])
        job.result = {"feedback_id": feedback.id, "collection_plan": plan}
        feedback.status = "collection_queued"
        audit(db, user, "confirm_collection_feedback", "blogger_report", asset_id, {"feedback_id": feedback.id, **plan, "job_id": job.id})
        db.commit(); db.refresh(job); db.refresh(feedback)
        return {"feedback": report_feedback_payload(feedback), "job": _distillation_job_dict(job)}

    @router.post("/reports/{asset_type}/{asset_id}/revisions/{revision_id}/restore")
    def restore_report_revision(asset_type: str, asset_id: int, revision_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = report_asset(db, asset_type, asset_id)
        revision = db.scalar(select(ReportRevision).where(ReportRevision.id == revision_id, ReportRevision.asset_type == asset_type, ReportRevision.asset_id == asset_id))
        if not revision:
            raise HTTPException(status_code=404, detail="报告历史版本不存在")
        restored = create_report_revision(
            db,
            asset_type=asset_type,
            item=item,
            document=revision.document,
            report=revision.report,
            user=user,
            source_content=revision.source_content,
            source_kind="restored",
        )
        audit(db, user, "restore_report", f"{asset_type}_report", asset_id, {"from_revision": revision.version, "to_revision": restored.version})
        db.commit(); db.refresh(restored)
        return report_revision_payload(restored)

    @router.get("/reports/{asset_type}/{asset_id}/revisions/{revision_id}/source")
    def download_report_source(asset_type: str, asset_id: int, revision_id: int, db: Session = Depends(get_db), _user: User = Depends(current_user)):
        report_asset(db, asset_type, asset_id)
        revision = db.scalar(select(ReportRevision).where(ReportRevision.id == revision_id, ReportRevision.asset_type == asset_type, ReportRevision.asset_id == asset_id))
        if not revision or not revision.source_content:
            raise HTTPException(status_code=404, detail="该报告没有可下载的原始底稿")
        return Response(content=revision.source_content, media_type="text/markdown; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{asset_type}-report-source-{revision.version}.md"'})

    @router.get("/reports/{asset_type}/{asset_id}/download")
    def download_current_report(asset_type: str, asset_id: int, db: Session = Depends(get_db), _user: User = Depends(current_user)):
        item = report_asset(db, asset_type, asset_id)
        if not item.report:
            raise HTTPException(status_code=404, detail="该条目尚未生成可下载的报告")
        return Response(
            content=item.report,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{asset_type}-report-current.md"'},
        )

    @router.patch("/formula-candidates/{item_id}")
    def update_formula(item_id: int, payload: FormulaPatch, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, FormulaCandidate, item_id, "候选公式")
        for key, value in payload.model_dump(exclude_none=True).items(): setattr(item, key, value)
        if item.status == "approved": item.status = "draft"; item.approved_by = None
        audit(db, user, "update", "formula", item.id); db.commit(); db.refresh(item); return _formula_dict(item)

    @router.post("/formula-candidates/{item_id}/approve")
    def approve_formula(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, FormulaCandidate, item_id, "候选公式")
        item.status = "approved"; item.approved_by = user.id; audit(db, user, "approve", "formula", item.id); db.commit(); db.refresh(item)
        return _formula_dict(item)

    @router.get("/formulas")
    def list_formulas(db: Session = Depends(get_db), _user: User = Depends(current_user)):
        rows = db.execute(
            select(FormulaCandidate, ViralItem.title)
            .join(ViralItem, FormulaCandidate.viral_item_id == ViralItem.id)
            .where(FormulaCandidate.status == "approved")
            .order_by(FormulaCandidate.updated_at.desc())
        ).all()
        return {"items": [_formula_dict(item, source_title=source_title) for item, source_title in rows]}

    @router.get("/bloggers")
    def list_bloggers(db: Session = Depends(get_db), user: User = Depends(current_user)):
        query = select(Blogger).order_by(Blogger.updated_at.desc())
        if user.role == "project_member": query = query.where(Blogger.status == "approved")
        return {"items": [_blogger_dict(item) for item in db.scalars(query).all()]}

    @router.post("/bloggers", status_code=201)
    def create_blogger(payload: BloggerInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = Blogger(**payload.model_dump(), created_by=user.id)
        db.add(item); db.flush(); audit(db, user, "create", "blogger", item.id); db.commit(); db.refresh(item); return _blogger_dict(item)

    @router.get("/bloggers/distill-estimate")
    def estimate_distillation(
        profile_url: str = "",
        xiaohongshu_id: str = "",
        count: int = 50,
        collection_mode: str = "economy",
        refresh_public_content: bool = False,
        _user: User = Depends(require_asset_editor),
    ):
        if not 1 <= count <= 200:
            raise HTTPException(status_code=422, detail="蒸馏数量必须在 1 到 200 条之间")
        if collection_mode not in {"economy", "deep"}:
            raise HTTPException(status_code=422, detail="采集模式必须是 economy 或 deep")
        platform = "douyin" if "douyin.com" in profile_url.lower() else "xiaohongshu"
        identity = _distillation_identity(profile_url.strip(), xiaohongshu_id.strip(), platform)
        cache_key = _distillation_cache_key(identity)
        cached_notes = 0
        if not refresh_public_content:
            for artifact in artifact_store.scan():
                if artifact.root.name == cache_key:
                    cached_notes = max(cached_notes, artifact.detail_count)
        plan = _distillation_request_plan(count, collection_mode, cached_notes)
        return {
            "collection_mode": collection_mode,
            "requested_notes": count,
            **plan,
            "cache_hit": cached_notes >= count,
            "cached_notes": cached_notes,
            "estimated_paid_requests": {"min": plan["request_min"], "max": plan["request_max"]},
            "estimated_usd": {"min": round(plan["request_min"] * 0.01, 2), "max": round(plan["request_max"] * 0.01, 2)},
        }

    @router.post("/bloggers/{item_id}/distill", status_code=202)
    def distill_blogger(item_id: int, background: BackgroundTasks, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, Blogger, item_id, "博主")
        if not item.profile_url and not item.xiaohongshu_id: raise HTTPException(status_code=422, detail="请填写主页链接或小红书 ID，不需要手工提供素材")
        platform = "douyin" if item.platform == "douyin" else "xiaohongshu"
        identity = _distillation_identity(item.profile_url, item.xiaohongshu_id, platform)
        cache_key = _distillation_cache_key(identity)
        cached_notes = cached_distillation_notes(cache_key)
        if cached_notes < 50:
            require_distiller_configuration()
        plan = _distillation_request_plan(50, "economy", cached_notes)
        job = DistillationJob(id=secrets.token_urlsafe(18), blogger_id=item.id, blogger_name=item.name, normalized_identity=identity, cache_key=cache_key, profile_url=item.profile_url, xiaohongshu_id=item.xiaohongshu_id, platform=platform, count=50, transcript_enabled=False, mode="A", collection_mode="economy", request_budget=plan["request_budget"], created_by=user.id)
        db.add(job); audit(db, user, "create", "distillation_job", job.id, {"blogger_id": item.id}); db.commit(); background.add_task(execute_distillation, job.id)
        return _distillation_job_dict(job)

    @router.patch("/bloggers/{item_id}")
    def update_blogger(item_id: int, payload: BloggerPatch, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, Blogger, item_id, "博主")
        changes = payload.model_dump(exclude_none=True)
        report_changed = "report" in changes and changes["report"] != item.report
        for key, value in changes.items(): setattr(item, key, value)
        if report_changed:
            try:
                document = plain_report_document(item.report, title=report_title("blogger", item))
            except ReportFormatError as exc:
                raise HTTPException(status_code=422, detail=f"手工报告含不可读技术指令：{exc}") from exc
            create_report_revision(db, asset_type="blogger", item=item, document=document, report=document_to_text(document), user=user, source_kind="manual_edit")
        if item.status == "approved": item.status = "draft"; item.approved_by = None
        audit(db, user, "update", "blogger", item.id); db.commit(); db.refresh(item); return _blogger_dict(item)

    @router.post("/bloggers/{item_id}/approve")
    def approve_blogger(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, Blogger, item_id, "博主")
        if not item.persona: raise HTTPException(status_code=422, detail="请先生成或填写博主人设")
        item.status = "approved"; item.approved_by = user.id; audit(db, user, "approve", "blogger", item.id); db.commit(); db.refresh(item); return _blogger_dict(item)

    @router.get("/bloggers/distill-jobs")
    def list_distillation_jobs(db: Session = Depends(get_db), _user: User = Depends(require_asset_editor)):
        jobs = db.scalars(select(DistillationJob).order_by(DistillationJob.updated_at.desc()).limit(30)).all()
        items = []
        for job in jobs:
            blogger = db.get(Blogger, job.blogger_id) if job.blogger_id else None
            items.append(_distillation_job_dict(job, blogger.name if blogger else job.blogger_name or "已删除博主"))
        return {"items": items}

    @router.post("/bloggers/distill-jobs", status_code=202)
    def create_distillation_job(payload: DistillationJobInput, background: BackgroundTasks, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        profile_url = payload.profile_url.strip(); xhs_id = payload.xiaohongshu_id.strip()
        if not profile_url and not xhs_id: raise HTTPException(status_code=422, detail="主页链接和小红书 ID 至少填写一项")
        if not 1 <= payload.count <= 200: raise HTTPException(status_code=422, detail="蒸馏数量必须在 1 到 200 条之间")
        if payload.mode not in {"A", "B"}: raise HTTPException(status_code=422, detail="蒸馏模式必须是 A 或 B")
        if payload.collection_mode not in {"economy", "deep"}: raise HTTPException(status_code=422, detail="采集模式必须是 economy 或 deep")
        platform = "douyin" if "douyin.com" in profile_url.lower() else "xiaohongshu"
        normalized_identity = _distillation_identity(profile_url, xhs_id, platform)
        cache_key = _distillation_cache_key(normalized_identity)
        idempotency_key = _distillation_idempotency_key(normalized_identity, payload)
        if db.bind is not None and db.bind.dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        cached_notes = 0 if payload.refresh_public_content else cached_distillation_notes(cache_key)
        if cached_notes < payload.count:
            require_distiller_configuration()
        identity_filters = [DistillationJob.normalized_identity == normalized_identity]
        if profile_url: identity_filters.append(DistillationJob.profile_url == profile_url)
        if xhs_id: identity_filters.append(DistillationJob.xiaohongshu_id == xhs_id)
        active = db.scalar(select(DistillationJob).where(DistillationJob.status.in_(["queued", "running"]), or_(*identity_filters)))
        if active and active.idempotency_key == idempotency_key:
            return _distillation_job_dict(active)
        if active: raise HTTPException(status_code=409, detail={"message": "该账号已有蒸馏任务在运行", "job_id": active.id})
        by_profile = db.scalar(select(Blogger).where(Blogger.profile_url == profile_url)) if profile_url else None
        by_xhs_id = db.scalar(select(Blogger).where(Blogger.xiaohongshu_id == xhs_id)) if xhs_id else None
        if by_profile and by_xhs_id and by_profile.id != by_xhs_id.id:
            raise HTTPException(status_code=409, detail="主页链接与小红书 ID 分别属于两个已有博主，请核对后再提交")
        blogger = by_profile or by_xhs_id
        if blogger is None:
            blogger = Blogger(name=xhs_id or "待识别博主", platform=platform, profile_url=profile_url, xiaohongshu_id=xhs_id, created_by=user.id)
            db.add(blogger); db.flush()
        else:
            if profile_url: blogger.profile_url = profile_url
            if xhs_id: blogger.xiaohongshu_id = xhs_id
        request_plan = _distillation_request_plan(payload.count, payload.collection_mode, cached_notes)
        job = DistillationJob(
            id=secrets.token_urlsafe(18),
            blogger_id=blogger.id,
            blogger_name=blogger.name,
            normalized_identity=normalized_identity,
            cache_key=cache_key,
            idempotency_key=idempotency_key,
            profile_url=profile_url,
            xiaohongshu_id=xhs_id,
            platform=platform,
            count=payload.count,
            transcript_enabled=payload.transcript_enabled,
            mode=payload.mode,
            collection_mode=payload.collection_mode,
            refresh_public_content=payload.refresh_public_content,
            request_budget=request_plan["request_budget"],
            created_by=user.id,
        )
        db.add(job); audit(db, user, "create", "distillation_job", job.id, {"blogger_id": blogger.id}); db.commit()
        background.add_task(execute_distillation, job.id)
        return _distillation_job_dict(job)

    @router.get("/bloggers/distill-jobs/{job_id}")
    def get_distillation_job(job_id: str, db: Session = Depends(get_db), _user: User = Depends(require_asset_editor)):
        job = db.get(DistillationJob, job_id)
        if not job: raise HTTPException(status_code=404, detail="蒸馏任务不存在")
        return _distillation_job_dict(job)

    @router.post("/bloggers/distill-jobs/{job_id}/retry", status_code=202)
    def retry_distillation_job(job_id: str, background: BackgroundTasks, confirm_paid_collection: bool = False, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        job = db.get(DistillationJob, job_id)
        if not job: raise HTTPException(status_code=404, detail="蒸馏任务不存在")
        if job.status in {"queued", "running"}: raise HTTPException(status_code=409, detail="任务仍在运行")
        cached_notes = cached_distillation_notes(job.cache_key)
        if cached_notes < job.count and not confirm_paid_collection:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"现有缓存只有 {cached_notes} 条，继续重试可能产生新的 TikHub 请求",
                    "confirmation_required": True,
                    "cached_notes": cached_notes,
                    "request_budget": job.request_budget,
                },
            )
        if cached_notes < job.count:
            require_distiller_configuration()
        job.status = "queued"; job.progress = "等待重试"; job.error = ""; job.result = {}; audit(db, user, "retry", "distillation_job", job.id); db.commit()
        background.add_task(execute_distillation, job.id)
        return _distillation_job_dict(job)

    @router.get("/bloggers/distill-capabilities")
    def distillation_capabilities(_user: User = Depends(require_asset_editor)):
        root = Path(os.getenv("BLOGGER_DISTILLER_DIR", "/app/blogger-distiller"))
        return {
            "configured": bool(os.getenv("TIKHUB_API_TOKEN", "").strip()) and (root / "scripts" / "crawl_blogger.py").is_file(),
            "tikhub_configured": bool(os.getenv("TIKHUB_API_TOKEN", "").strip()),
            "distiller_installed": (root / "scripts" / "crawl_blogger.py").is_file(),
            "whisper_model": os.getenv("WHISPER_MODEL", "base"),
        }

    @router.delete("/bloggers/{item_id}", status_code=204)
    def delete_blogger(item_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        item = _get(db, Blogger, item_id, "博主")
        referenced = db.scalar(select(func.count(Project.id)).where(Project.blogger_id == item.id)) or 0
        if referenced: raise HTTPException(status_code=409, detail="该博主仍被项目引用，请先更换项目博主")
        _delete_import_sources(db, data_dir, "blogger", item.id)
        db.delete(item); audit(db, user, "delete", "blogger", item.id); db.commit()

    @router.get("/projects")
    def list_projects(db: Session = Depends(get_db), _user: User = Depends(current_user)):
        return {"items": [_project_dict(item) for item in db.scalars(select(Project).order_by(Project.updated_at.desc())).all()]}

    @router.post("/projects", status_code=201)
    def create_project(payload: ProjectInput, db: Session = Depends(get_db), user: User = Depends(current_user)):
        product = _get(db, Product, payload.product_id, "产品")
        if payload.blogger_id:
            blogger = _get(db, Blogger, payload.blogger_id, "博主")
            if blogger.status != "approved": raise HTTPException(status_code=422, detail="项目只能选择已批准的博主人设")
        for formula_id in payload.formula_ids:
            formula = _get(db, FormulaCandidate, formula_id, "公式")
            if formula.status != "approved" or not formula.viral_item_id or not db.get(ViralItem, formula.viral_item_id):
                raise HTTPException(status_code=422, detail="项目只能选择有爆文来源且已批准的公式")
        item = Project(**payload.model_dump(), product_version=product.version, created_by=user.id)
        db.add(item); db.flush(); audit(db, user, "create", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.patch("/projects/{item_id}")
    def update_project(item_id: int, payload: ProjectInput, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        product = _get(db, Product, payload.product_id, "产品")
        if payload.blogger_id:
            blogger = _get(db, Blogger, payload.blogger_id, "博主")
            if blogger.status != "approved": raise HTTPException(status_code=422, detail="项目只能选择已批准的博主人设")
        for formula_id in payload.formula_ids:
            formula = _get(db, FormulaCandidate, formula_id, "公式")
            if formula.status != "approved" or not formula.viral_item_id or not db.get(ViralItem, formula.viral_item_id):
                raise HTTPException(status_code=422, detail="项目只能选择有爆文来源且已批准的公式")
        context_changed = (
            item.product_id != payload.product_id
            or item.blogger_id != payload.blogger_id
            or sorted(item.formula_ids) != sorted(payload.formula_ids)
        )
        if context_changed and (item.strategy.strip() or item.scenes):
            db.add(ProjectHistory(project_id=item.id, reason="project_context_updated", snapshot=_project_dict(item), created_by=user.id))
        for key, value in payload.model_dump().items(): setattr(item, key, value)
        item.product_version = product.version
        if context_changed:
            if item.strategy.strip(): item.strategy_status = "stale"
            if item.scenes: item.script_status = "stale"
        audit(db, user, "update", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.get("/projects/{item_id}/history")
    def project_history(item_id: int, db: Session = Depends(get_db), _user: User = Depends(current_user)):
        _get(db, Project, item_id, "项目")
        items = db.scalars(select(ProjectHistory).where(ProjectHistory.project_id == item_id).order_by(ProjectHistory.created_at.desc())).all()
        return {"items": [{"id": x.id, "reason": x.reason, "snapshot": x.snapshot, "created_at": _now_iso(x.created_at)} for x in items]}

    @router.post("/projects/{item_id}/strategy/generate")
    async def generate_strategy(item_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        context = _project_context(db, item)
        try: item.strategy = await llm_service.generate_strategy(context)
        except Exception as exc: raise HTTPException(status_code=503, detail=f"策略生成失败：{exc}") from exc
        item.strategy_status = "draft"; audit(db, user, "generate_strategy", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.patch("/projects/{item_id}/strategy")
    def update_strategy(item_id: int, payload: StrategyPatch, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        if item.strategy_status == "stale": raise HTTPException(status_code=409, detail="策略基于旧 Brief，请重新生成")
        item.strategy = payload.strategy; item.strategy_status = "draft"
        audit(db, user, "update_strategy", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.post("/projects/{item_id}/strategy/confirm")
    def confirm_strategy(item_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        if item.strategy_status == "stale": raise HTTPException(status_code=409, detail="策略基于旧 Brief，请重新生成")
        if not item.strategy.strip(): raise HTTPException(status_code=422, detail="请先填写项目策略")
        item.strategy_status = "confirmed"; audit(db, user, "confirm_strategy", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.post("/projects/{item_id}/script/generate")
    async def generate_script(item_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        if item.strategy_status != "confirmed": raise HTTPException(status_code=409, detail="必须先人工确认策略")
        try: scenes = await llm_service.generate_script(_project_context(db, item) + f"\n已确认策略：{item.strategy}")
        except Exception as exc: raise HTTPException(status_code=503, detail=f"脚本生成失败：{exc}") from exc
        item.scenes = scenes; item.script_status = "draft"; audit(db, user, "generate_script", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.patch("/projects/{item_id}/script")
    def update_script(item_id: int, payload: ScenesPatch, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        if item.script_status == "stale": raise HTTPException(status_code=409, detail="脚本基于旧 Brief，请重新生成")
        item.scenes = payload.scenes; item.script_status = "draft"
        audit(db, user, "update_script", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.post("/projects/{item_id}/script/approve")
    def approve_script(item_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        if item.script_status == "stale": raise HTTPException(status_code=409, detail="脚本基于旧 Brief，请重新生成")
        if not item.scenes: raise HTTPException(status_code=422, detail="请先生成或填写分镜脚本")
        item.script_status = "approved"; audit(db, user, "approve_script", "project", item.id); db.commit(); db.refresh(item); return _project_dict(item)

    @router.get("/projects/{item_id}/export/{file_type}")
    def export_project(item_id: int, file_type: str, db: Session = Depends(get_db), _user: User = Depends(current_user)):
        item = _get(db, Project, item_id, "项目")
        if item.script_status == "stale": raise HTTPException(status_code=409, detail="脚本基于旧 Brief，请重新生成后导出")
        if not item.scenes: raise HTTPException(status_code=422, detail="项目还没有可导出的分镜脚本")
        project = _project_dict(item)
        exporters = {
            "docx": (export_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            "pdf": (export_pdf, "application/pdf"),
            "xlsx": (export_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        }
        if file_type not in exporters: raise HTTPException(status_code=404, detail="导出格式必须是 docx、pdf 或 xlsx")
        exporter, media_type = exporters[file_type]
        content = exporter(project)
        return StreamingResponse(io.BytesIO(content), media_type=media_type, headers={"Content-Disposition": f'attachment; filename="project-{item.id}.{file_type}"'})

    @router.post("/imports/file", status_code=201)
    async def import_file(
        target_type: str = Form(...), name: str = Form(""), platform: str = Form("other"),
        content_kind: str = Form("raw"), approval_mode: str = Form("draft"),
        upload: UploadFile = File(...), db: Session = Depends(get_db), user: User = Depends(require_asset_editor),
    ):
        if target_type not in {"product", "viral", "blogger"}: raise HTTPException(status_code=422, detail="导入目标不支持")
        content_bytes = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(content_bytes) > MAX_UPLOAD_BYTES: raise HTTPException(status_code=413, detail="文件超过 50 MB 限制")
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in {".txt", ".md", ".docx", ".pdf", ".html", ".htm"}: raise HTTPException(status_code=415, detail="仅支持 TXT、MD、DOCX、PDF、HTML")
        try: text = _extract_text(content_bytes, suffix)
        except Exception as exc: raise HTTPException(status_code=422, detail=f"文件解析失败：{exc}") from exc
        if not text.strip(): raise HTTPException(status_code=422, detail="文件中没有可读取的文字")
        content_hash = _content_hash(text)
        duplicate = db.scalar(select(ImportedSource).where(ImportedSource.target_type == target_type, ImportedSource.content_hash == content_hash))
        if duplicate:
            raise HTTPException(status_code=409, detail={"message": "相同内容已经入库", "target_type": target_type, "target_id": duplicate.target_id})
        uploads = data_dir / "uploads"; uploads.mkdir(parents=True, exist_ok=True)
        stored = uploads / f"{secrets.token_hex(12)}{suffix}"
        target = _create_import_target(db, target_type, name, platform, text, user.id)
        await normalize_import_target(db, target_type, target, name or upload.filename or "导入报告", text, content_kind, approval_mode, user)
        stored.write_bytes(content_bytes)
        db.flush(); source = ImportedSource(provider="file", source_kind=content_kind, target_type=target_type, target_id=target.id, title=upload.filename or name, content=text, content_hash=content_hash, stored_path=str(stored.relative_to(data_dir)), imported_by=user.id)
        db.add(source); audit(db, user, "import_file", target_type, target.id, {"filename": upload.filename}); db.commit()
        return {"target_type": target_type, "item": _target_dict(target_type, target), "source_id": source.id}

    @router.post("/imports/text", status_code=201)
    async def import_text(payload: ImportTextInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        if payload.target_type not in {"product", "viral", "blogger"}: raise HTTPException(status_code=422, detail="导入目标不支持")
        digest = _content_hash(payload.content)
        duplicate = db.scalar(select(ImportedSource).where(ImportedSource.target_type == payload.target_type, ImportedSource.content_hash == digest))
        if duplicate: raise HTTPException(status_code=409, detail={"message": "相同内容已经入库", "target_type": payload.target_type, "target_id": duplicate.target_id})
        target = _create_import_target(db, payload.target_type, payload.name, payload.platform, payload.content, user.id)
        await normalize_import_target(db, payload.target_type, target, payload.name, payload.content, payload.content_kind, payload.approval_mode, user)
        db.flush()
        source = ImportedSource(provider="paste", source_kind=payload.content_kind, target_type=payload.target_type, target_id=target.id, title=payload.name, content=payload.content, content_hash=digest, imported_by=user.id)
        db.add(source); audit(db, user, "import_text", payload.target_type, target.id, {"content_kind": payload.content_kind, "approval_mode": payload.approval_mode}); db.commit(); db.refresh(target)
        return {"target_type": payload.target_type, "item": _target_dict(payload.target_type, target), "source_id": source.id}

    @router.get("/integrations/feishu/status")
    def feishu_status(db: Session = Depends(get_db), user: User = Depends(current_user)):
        connection = db.scalar(select(FeishuConnection).where(FeishuConnection.user_id == user.id))
        return {
            "configured": feishu.configured,
            "oauth_configured": feishu.configured,
            "public_link_import": True,
            "missing_variables": feishu.missing_variables,
            "connected": bool(connection),
            "open_id": connection.open_id if connection else "",
        }

    @router.get("/admin/distillation-diagnostics")
    def distillation_diagnostics(db: Session = Depends(get_db), _admin: User = Depends(require_admin)):
        counts = {
            status_name: count
            for status_name, count in db.execute(
                select(DistillationJob.status, func.count(DistillationJob.id)).group_by(DistillationJob.status)
            ).all()
        }
        job_ids = set(db.scalars(select(DistillationJob.id)).all())
        registered_cache_keys = {key for key in db.scalars(select(DistillationJob.cache_key)).all() if key}
        recovered_artifact_ids = {
            str(item.detail.get("artifact_id"))
            for item in db.scalars(select(AuditLog).where(AuditLog.action == "recover", AuditLog.entity_type == "blogger")).all()
            if isinstance(item.detail, dict) and item.detail.get("artifact_id")
        }
        audits = db.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type.in_(["distillation_job", "blogger"]))
            .order_by(AuditLog.created_at.desc())
            .limit(30)
        ).all()
        recent = [
            {
                "action": item.action,
                "entity_type": item.entity_type,
                "entity_id": item.entity_id,
                "job_exists": item.entity_id in job_ids if item.entity_type == "distillation_job" else None,
                "created_at": _now_iso(item.created_at),
            }
            for item in audits
        ]
        return {
            "storage_writable": Path(data_dir).is_dir() and os.access(data_dir, os.W_OK),
            "jobs": counts,
            "recent_audits": recent,
            "artifacts": [artifact.public() for artifact in artifact_store.scan() if artifact.root.name not in registered_cache_keys and artifact.id not in recovered_artifact_ids],
        }

    @router.post("/admin/distillation-artifacts/{artifact_id}/recover", status_code=201)
    async def recover_distillation_artifact(
        artifact_id: str,
        db: Session = Depends(get_db),
        admin: User = Depends(require_admin),
    ):
        artifact = artifact_store.get(artifact_id)
        if not artifact:
            raise HTTPException(status_code=404, detail="未找到该 Volume 蒸馏产物")
        already_recovered = any(
            isinstance(item.detail, dict) and str(item.detail.get("artifact_id")) == artifact_id
            for item in db.scalars(select(AuditLog).where(AuditLog.action == "recover", AuditLog.entity_type == "blogger")).all()
        )
        if already_recovered:
            raise HTTPException(status_code=409, detail="该蒸馏产物已经恢复过，请直接编辑现有博主草稿")
        if not artifact.recoverable:
            raise HTTPException(status_code=422, detail="只找到主页列表，缺少详情或报告，无法免费恢复")
        recoverer = getattr(distiller_service, "recover", None)
        if not recoverer:
            raise HTTPException(status_code=503, detail="当前蒸馏服务不支持从本地产物恢复")
        result = await recoverer(
            {**artifact.public(), "details_file": artifact.details_file, "analysis_file": artifact.analysis_file, "report_file": artifact.report_file, "root": artifact.root},
            lambda _message: None,
        )
        name = str(result.get("name") or artifact.display_name or "恢复的博主")
        blogger = db.scalar(select(Blogger).where(Blogger.name == name))
        if blogger is None:
            blogger = Blogger(name=name, platform="xiaohongshu", created_by=admin.id)
            db.add(blogger)
            db.flush()
        blogger.persona = str(result.get("persona", ""))
        blogger.style_rules = list(result.get("style_rules") or [])
        blogger.prohibited_styles = list(result.get("prohibited_styles") or [])
        blogger.report = str(result.get("report", ""))
        document, report = report_document_from_result(result, title=report_title("blogger", blogger))
        blogger.report = report
        blogger.report_document = document
        blogger.status = "draft"
        blogger.distillation_version += 1
        create_report_revision(
            db,
            asset_type="blogger",
            item=blogger,
            report=report,
            document=document,
            source_content=str(result.get("source_content") or ""),
            source_kind="artifact_recovery",
            user=admin,
        )
        audit(db, admin, "recover", "blogger", blogger.id, {"artifact_id": artifact.id, "tikhub_requests": 0})
        db.commit()
        db.refresh(blogger)
        return {"item": _blogger_dict(blogger), "tikhub_requests": 0, "artifact_status": artifact.public()["artifact_status"]}

    @router.post("/integrations/feishu/connect")
    def feishu_connect(db: Session = Depends(get_db), user: User = Depends(current_user)):
        if not feishu.configured:
            raise HTTPException(status_code=503, detail="飞书尚未配置，请管理员设置 FEISHU_APP_ID、FEISHU_APP_SECRET、PUBLIC_URL 和 APP_ENCRYPTION_KEY")
        state_value = secrets.token_urlsafe(32)
        db.add(OAuthState(state_hash=hashlib.sha256(state_value.encode()).hexdigest(), user_id=user.id, expires_at=utcnow() + timedelta(minutes=10)))
        db.commit()
        return {"authorization_url": feishu.authorization_url(state_value)}

    @router.get("/integrations/feishu/callback")
    async def feishu_callback(code: str, state: str, db: Session = Depends(get_db)):
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        oauth_state = db.scalar(select(OAuthState).where(OAuthState.state_hash == state_hash))
        if not oauth_state or oauth_state.expires_at.replace(tzinfo=None) <= utcnow().replace(tzinfo=None):
            raise HTTPException(status_code=400, detail="飞书授权已过期，请重新绑定")
        try: token_data = await feishu.exchange_code(code)
        except Exception as exc: raise HTTPException(status_code=502, detail=f"飞书授权失败：{exc}") from exc
        connection = db.scalar(select(FeishuConnection).where(FeishuConnection.user_id == oauth_state.user_id))
        values = {
            "access_token": feishu.encrypt(str(token_data.get("access_token", ""))),
            "refresh_token": feishu.encrypt(str(token_data.get("refresh_token", ""))) if token_data.get("refresh_token") else "",
            "expires_at": token_expiry(token_data.get("expires_in")),
            "open_id": str(token_data.get("open_id", "")),
        }
        if connection:
            for key, value in values.items(): setattr(connection, key, value)
        else:
            connection = FeishuConnection(user_id=oauth_state.user_id, **values); db.add(connection)
        db.delete(oauth_state); audit(db, db.get(User, connection.user_id), "connect", "feishu"); db.commit()
        return RedirectResponse(url="/?feishu=connected", status_code=303)

    @router.delete("/integrations/feishu", status_code=204)
    def feishu_disconnect(db: Session = Depends(get_db), user: User = Depends(current_user)):
        connection = db.scalar(select(FeishuConnection).where(FeishuConnection.user_id == user.id))
        if connection: db.delete(connection); audit(db, user, "disconnect", "feishu"); db.commit()

    async def read_feishu(payload: FeishuImportInput, db: Session, user: User) -> dict:
        if payload.target_type not in {"product", "viral", "blogger"}: raise HTTPException(status_code=422, detail="导入目标不支持")
        connection = db.scalar(select(FeishuConnection).where(FeishuConnection.user_id == user.id))
        if connection and feishu.configured:
            try:
                if connection.expires_at and connection.expires_at.replace(tzinfo=None) <= utcnow().replace(tzinfo=None):
                    if not connection.refresh_token: raise RuntimeError("飞书授权已过期，请解绑后重新绑定")
                    refreshed = await feishu.refresh_access_token(feishu.decrypt(connection.refresh_token))
                    connection.access_token = feishu.encrypt(str(refreshed.get("access_token", "")))
                    if refreshed.get("refresh_token"): connection.refresh_token = feishu.encrypt(str(refreshed["refresh_token"]))
                    connection.expires_at = token_expiry(refreshed.get("expires_in")); db.commit()
                document = await feishu.fetch_document(payload.url, feishu.decrypt(connection.access_token))
                return {**document, "access_mode": "oauth"}
            except Exception:
                logger.warning("OAuth Feishu read failed; trying anonymous public link", exc_info=True)
        try:
            return await feishu.fetch_public_document(payload.url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="读取飞书公开文档失败，请稍后重试或上传导出文件") from exc

    @router.post("/imports/feishu/preview")
    async def preview_feishu(payload: FeishuImportInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        document = await read_feishu(payload, db, user)
        return {"title": document["title"], "content": document["content"], "revision": document["revision"], "external_id": document["external_id"], "access_mode": document["access_mode"]}

    @router.post("/imports/feishu/commit", status_code=201)
    async def commit_feishu(payload: FeishuImportInput, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        document = await read_feishu(payload, db, user)
        target = _create_import_target(db, payload.target_type, payload.name, payload.platform, document["content"], user.id); db.flush()
        digest = _content_hash(document["content"])
        duplicate = db.scalar(select(ImportedSource).where(ImportedSource.target_type == payload.target_type, ImportedSource.content_hash == digest))
        if duplicate: raise HTTPException(status_code=409, detail={"message": "相同内容已经入库", "target_type": payload.target_type, "target_id": duplicate.target_id})
        await normalize_import_target(db, payload.target_type, target, payload.name, document["content"], payload.content_kind, payload.approval_mode, user)
        provider = "feishu" if document["access_mode"] == "oauth" else "feishu_public"
        source = ImportedSource(provider=provider, source_kind=payload.content_kind, target_type=payload.target_type, target_id=target.id, source_url=payload.url, external_id=document["external_id"], revision=document["revision"], title=document["title"], content=document["content"], content_hash=digest, imported_by=user.id)
        db.add(source); audit(db, user, "import_feishu", payload.target_type, target.id); db.commit()
        return {"target_type": payload.target_type, "item": _target_dict(payload.target_type, target), "source_id": source.id, "revision": source.revision, "access_mode": document["access_mode"]}

    @router.post("/imports/feishu/{source_id}/refresh")
    async def refresh_feishu(source_id: int, db: Session = Depends(get_db), user: User = Depends(require_asset_editor)):
        old = _get(db, ImportedSource, source_id, "导入记录")
        if old.provider not in {"feishu", "feishu_public"}: raise HTTPException(status_code=422, detail="该记录不是飞书来源")
        document = await read_feishu(FeishuImportInput(target_type=old.target_type, name=old.title or "飞书文档", url=old.source_url), db, user)
        provider = "feishu" if document["access_mode"] == "oauth" else "feishu_public"
        fresh = ImportedSource(provider=provider, target_type=old.target_type, target_id=old.target_id, source_url=old.source_url, external_id=document["external_id"], revision=document["revision"], title=document["title"], content=document["content"], imported_by=user.id)
        db.add(fresh); db.flush(); audit(db, user, "refresh_feishu", old.target_type, old.target_id, {"source_id": fresh.id}); db.commit()
        return {"source_id": fresh.id, "revision": fresh.revision, "content": fresh.content, "analysis_stale": True, "message": "已保存新快照，原有分析和已批准资产未被覆盖"}

    @router.get("/workspace/export")
    def export_workspace(db: Session = Depends(get_db), admin: User = Depends(require_admin)):
        payload = {
            "format": "kol-workspace-export-v1", "exported_at": _now_iso(utcnow()),
            "products": [_product_dict(x) for x in db.scalars(select(Product)).all()],
            "viral_items": [_viral_dict(x) for x in db.scalars(select(ViralItem)).all()],
            "formulas": [_formula_dict(x) for x in db.scalars(select(FormulaCandidate)).all()],
            "bloggers": [_blogger_dict(x) for x in db.scalars(select(Blogger)).all()],
            "projects": [_project_dict(x) for x in db.scalars(select(Project)).all()],
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps({"format": payload["format"], "exported_at": payload["exported_at"]}, ensure_ascii=False, indent=2))
            archive.writestr("workspace.json", json.dumps(payload, ensure_ascii=False, indent=2))
            for source in db.scalars(select(ImportedSource).where(ImportedSource.stored_path != "")).all():
                path = (data_dir / source.stored_path).resolve()
                if path.is_file() and data_dir.resolve() in path.parents:
                    archive.write(path, f"uploads/{path.name}")
        audit(db, admin, "export", "workspace"); db.commit(); buffer.seek(0)
        return StreamingResponse(buffer, media_type="application/zip", headers={"Content-Disposition": 'attachment; filename="kol-workspace-export.zip"'})

    return router


def _get(db: Session, model, item_id: int, label: str):
    item = db.get(model, item_id)
    if not item: raise HTTPException(status_code=404, detail=f"{label}不存在")
    return item


def _extract_text(content: bytes, suffix: str) -> str:
    if suffix in {".txt", ".md"}: return content.decode("utf-8-sig", errors="replace")
    if suffix in {".html", ".htm"}:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(content, "html.parser")
        for unsafe in soup(["script", "style", "noscript", "template"]): unsafe.decompose()
        return "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    if suffix == ".docx":
        from docx import Document
        doc = Document(io.BytesIO(content)); return "\n".join(p.text for p in doc.paragraphs)
    from pypdf import PdfReader
    return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages)


def _create_import_target(db, target_type, name, platform, text, user_id):
    if target_type == "product":
        identity = _infer_product_identity(text, name)
        item = Product(**identity, brief_content=text, evidence=["文档导入"], created_by=user_id)
    elif target_type == "viral": item = ViralItem(title=name, content=text, platform=platform, created_by=user_id)
    else: item = Blogger(name=name, platform=platform, samples=[text], created_by=user_id)
    db.add(item)
    db.flush()
    if target_type == "product": _save_product_revision(db, item, user_id)
    return item


def _infer_product_identity(text: str, supplied_name: str = "") -> dict[str, str]:
    lines = [line.strip().lstrip("#").strip() for line in text.splitlines() if line.strip()]
    name = supplied_name.strip() or (lines[0] if lines else "未命名产品")
    values = {"name": name[:160], "brand": "", "model": ""}
    for line in lines:
        match = re.match(r"^(品牌|型号)\s*[：:]\s*(.+)$", line, re.I)
        if match:
            values["brand" if match.group(1) == "品牌" else "model"] = match.group(2).strip()[:120]
    return values


def _content_hash(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").strip().split("\n"))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _delete_import_sources(db: Session, data_dir: Path, target_type: str, target_id: int) -> None:
    for source in db.scalars(select(ImportedSource).where(ImportedSource.target_type == target_type, ImportedSource.target_id == target_id)).all():
        if source.stored_path:
            path = (data_dir / source.stored_path).resolve()
            if path.is_file() and data_dir.resolve() in path.parents:
                path.unlink(missing_ok=True)
        db.delete(source)


def _save_product_revision(db: Session, item: Product, user_id: int | None) -> None:
    db.add(ProductRevision(product_id=item.id, version=item.version, snapshot=_product_dict(item), created_by=user_id))


def _target_dict(target_type, item):
    return {"product": _product_dict, "viral": _viral_dict, "blogger": _blogger_dict}[target_type](item)


def _user_dict(item): return {"id": item.id, "username": item.username, "display_name": item.display_name, "role": item.role, "is_active": item.is_active}
def _product_dict(item): return {"id": item.id, "name": item.name, "brand": item.brand, "model": item.model, "audience": item.audience, "selling_points": item.selling_points or [], "evidence": item.evidence or [], "prohibited_claims": item.prohibited_claims or [], "notes": item.notes, "brief_content": item.brief_content or item.notes, "status": item.status, "version": item.version, "updated_at": _now_iso(item.updated_at)}
def _viral_dict(item): return {"id": item.id, "platform": item.platform, "source_url": item.source_url, "title": item.title, "content": item.content, "transcript": item.transcript, "report": item.report, "report_document": item.report_document or {}, "status": item.status, "updated_at": _now_iso(item.updated_at)}
def _formula_dict(item, source_title=""): return {"id": item.id, "viral_item_id": item.viral_item_id, "category": item.category, "name": item.name, "template": item.template, "use_case": item.use_case, "evidence": item.evidence, "source_title": source_title, "status": item.status, "updated_at": _now_iso(item.updated_at)}
def _blogger_dict(item): return {"id": item.id, "name": item.name, "platform": item.platform, "profile_url": item.profile_url, "xiaohongshu_id": item.xiaohongshu_id, "samples": item.samples or [], "persona": item.persona, "report": item.report, "report_document": item.report_document or {}, "style_rules": item.style_rules or [], "prohibited_styles": item.prohibited_styles or [], "status": item.status, "distillation_version": item.distillation_version, "updated_at": _now_iso(item.updated_at)}
def _distillation_job_dict(item, blogger_name=None):
    payload = {
        "id": item.id,
        "blogger_id": item.blogger_id,
        "profile_url": item.profile_url,
        "xiaohongshu_id": item.xiaohongshu_id,
        "platform": item.platform,
        "count": item.count,
        "transcript_enabled": item.transcript_enabled,
        "mode": item.mode,
        "collection_mode": item.collection_mode,
        "refresh_public_content": item.refresh_public_content,
        "request_budget": item.request_budget,
        "request_count": item.request_count,
        "estimated_usd": round(item.request_count * 0.01, 2),
        "request_stats": item.request_stats or {},
        "cache_hit": item.cache_hit,
        "stage": item.stage,
        "artifact_status": item.artifact_status,
        "status": item.status,
        "progress": item.progress,
        "error": item.error,
        "result": item.result or {},
        "created_at": _now_iso(item.created_at),
        "updated_at": _now_iso(item.updated_at),
    }
    payload["blogger_name"] = blogger_name if blogger_name is not None else item.blogger_name
    return payload
def _project_dict(item): return {"id": item.id, "name": item.name, "product_id": item.product_id, "product_version": item.product_version, "blogger_id": item.blogger_id, "formula_ids": item.formula_ids or [], "brief": item.brief, "strategy": item.strategy, "strategy_status": item.strategy_status, "scenes": item.scenes or [], "script_status": item.script_status, "updated_at": _now_iso(item.updated_at)}


def _project_context(db: Session, item: Project) -> str:
    product = db.get(Product, item.product_id)
    blogger = db.get(Blogger, item.blogger_id) if item.blogger_id else None
    formulas = [db.get(FormulaCandidate, formula_id) for formula_id in (item.formula_ids or [])]
    return json.dumps({"project": item.name, "brief": item.brief, "product": _product_dict(product), "blogger": _blogger_dict(blogger) if blogger else None, "formulas": [_formula_dict(x) for x in formulas if x]}, ensure_ascii=False)
