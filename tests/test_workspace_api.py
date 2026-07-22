"""Project workspace API behavior tests."""

import asyncio
import io
import json
import socket
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app.feishu import FeishuService
from app.main import create_app
from app.workspace_db import Blogger, DistillationJob, FormulaCandidate, ViralItem


@pytest.fixture(autouse=True)
def configured_setup_token(monkeypatch):
    monkeypatch.setenv("APP_SETUP_TOKEN", "test-setup-token")


class FakeWorkspaceLLM:
    async def analyze_viral(self, content: str) -> dict:
        assert "恒温" in content
        return {
            "report": "这篇内容以痛点开场，用体验反差完成说服。",
            "formulas": [
                {
                    "category": "开头钩子",
                    "name": "痛点反问",
                    "template": "你是不是也遇到过___？",
                    "use_case": "家电种草",
                    "evidence": "洗澡水忽冷忽热",
                }
            ],
        }

    async def distill_blogger(self, name: str, samples: list[str]) -> dict:
        return {
            "persona": f"{name}擅长用生活体验解释产品",
            "style_rules": ["短句", "先讲痛点"],
            "prohibited_styles": ["夸大功效"],
        }

    async def normalize_viral_report(self, report: str) -> dict:
        return {"report": report, "formulas": []}

    async def normalize_blogger_report(self, name: str, report: str) -> dict:
        return {
            "persona": f"{name}：专业但不端着",
            "style_rules": ["先讲具体场景"],
            "prohibited_styles": ["空泛口号"],
            "report": report,
        }

    async def revise_report(self, asset_type: str, title: str, source_content: str, current_document: dict, feedback: str) -> dict:
        return {
            "report": f"已按反馈调整：{feedback}",
            "document": {
                "title": f"{title} 报告",
                "summary": "已根据人工反馈调整。",
                "sections": [{"title": "调整后的结论", "blocks": [{"type": "paragraph", "text": feedback}]}],
            },
        }

    async def generate_strategy(self, context: str) -> str:
        return "从洗澡水温不稳的真实场景切入，用产品证据完成解释。"

    async def generate_script(self, context: str) -> list[dict]:
        return [{"duration": "0-3s", "visual": "打开花洒", "voiceover": "你也遇到过吗？", "subtitle": "水温忽冷忽热", "notes": "近景"}]


class FakeBloggerDistiller:
    async def distill(self, payload: dict, progress):
        assert payload["profile_url"] == "https://www.xiaohongshu.com/user/profile/abc"
        assert payload["xiaohongshu_id"] == "kle-test"
        assert payload["count"] == 50
        assert payload["transcript_enabled"] is False
        progress("正在生成报告")
        return {
            "name": "测试博主",
            "persona": "真实体验型创作者",
            "style_rules": ["用具体场景开头"],
            "prohibited_styles": ["夸大效果"],
            "report": "完整蒸馏报告",
            "raw": {"collected": 50},
        }


def test_admin_can_create_a_standalone_product_brief(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        assert client.get("/api/auth/setup-status").json() == {"setup_required": True}

        setup = client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        assert setup.status_code == 201

        created = client.post(
            "/api/products",
            json={
                "name": "示例热水器",
                "brand": "示例品牌",
                "model": "JSQ30",
                "audience": "重视恒温体验的家庭",
                "selling_points": ["恒温", "低噪"],
                "evidence": ["产品 Brief"],
                "prohibited_claims": ["绝对零噪音"],
                "notes": "合作产品基础资料",
            },
        )
        assert created.status_code == 201
        assert created.json()["name"] == "示例热水器"

        products = client.get("/api/products")
        assert products.status_code == 200
        assert products.json()["items"][0]["selling_points"] == ["恒温", "低噪"]


def test_formula_picker_only_returns_approved_formulas_with_a_viral_source(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        with app.state.database.sessions() as db:
            source = ViralItem(title="真实爆文标题", content="真实爆文正文", status="approved")
            db.add(source)
            db.flush()
            db.add_all(
                [
                    FormulaCandidate(
                        viral_item_id=source.id,
                        category="开头钩子",
                        name="反差提问",
                        template="你是否也遇到过 {痛点}？",
                        evidence="爆文开头用反差提问拉停",
                        status="approved",
                    ),
                    FormulaCandidate(
                        category="产品知识",
                        name="无来源旧条目",
                        template="产品参数说明",
                        evidence="没有爆文来源",
                        status="approved",
                    ),
                ]
            )
            db.commit()

        response = client.get("/api/formulas")

    assert response.status_code == 200
    assert response.json()["items"] == [
        {
            "id": 1,
            "viral_item_id": 1,
            "category": "开头钩子",
            "name": "反差提问",
            "template": "你是否也遇到过 {痛点}？",
            "use_case": "",
            "evidence": "爆文开头用反差提问拉停",
            "source_title": "真实爆文标题",
            "status": "approved",
            "updated_at": response.json()["items"][0]["updated_at"],
        }
    ]


def test_product_api_requires_login(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        response = client.get("/api/products")

    assert response.status_code == 401


def test_report_feedback_immediately_creates_a_new_viral_report_revision(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        created = client.post("/api/viral-items", json={"title": "测试爆文", "content": "恒温热水器真实体验", "platform": "xiaohongshu"})
        item_id = created.json()["id"]
        analyzed = client.post(f"/api/viral-items/{item_id}/analyze")
        assert analyzed.status_code == 200

        revised = client.post(
            f"/api/reports/viral/{item_id}/feedback",
            json={"feedback": "删掉空泛描述，保留真实体验", "section_id": "section-1", "quoted_text": "原结论"},
        )
        assert revised.status_code == 201
        assert revised.json()["feedback"]["status"] == "applied"
        assert revised.json()["current_revision"]["version"] == 2

        history = client.get(f"/api/reports/viral/{item_id}/revisions")
        assert [revision["version"] for revision in history.json()["items"]] == [2, 1]
        assert history.json()["items"][0]["document"]["sections"][0]["title"] == "调整后的结论"


def test_current_report_download_is_available_without_a_raw_source_snapshot(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        blogger = client.post(
            "/api/bloggers",
            json={"name": "旧报告博主", "platform": "xiaohongshu"},
        ).json()
        client.patch(f"/api/bloggers/{blogger['id']}", json={"report": "这是一份可读的旧报告。"})
        response = client.get(f"/api/reports/blogger/{blogger['id']}/download")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "这是一份可读的旧报告。" in response.text


def test_feedback_can_repair_a_legacy_raw_report_with_technical_instructions(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        with app.state.database.sessions() as db:
            blogger = Blogger(
                name="旧报告博主",
                platform="xiaohongshu",
                report="**新增 CSS**\\n```css\\n.report { color: red; }\\n```",
            )
            db.add(blogger)
            db.commit()
            db.refresh(blogger)
            blogger_id = blogger.id

        revised = client.post(
            f"/api/reports/blogger/{blogger_id}/feedback",
            json={"feedback": "删掉技术指令，只保留内容结论"},
        )
        history = client.get(f"/api/reports/blogger/{blogger_id}/revisions")

    assert revised.status_code == 201
    assert revised.json()["feedback"]["status"] == "applied"
    assert history.json()["items"][0]["document"]["sections"][0]["title"] == "调整后的结论"
    assert history.json()["items"][1]["source_kind"] == "legacy_raw"
    assert history.json()["items"][1]["has_source"] is True


def test_feedback_sends_only_distillation_data_not_embedded_html_instructions_to_llm(tmp_path):
    class SourceCapturingLLM(FakeWorkspaceLLM):
        async def revise_report(self, asset_type, title, source_content, current_document, feedback):
            assert "笔记统计数据" in source_content
            assert "新增 CSS" not in source_content
            return await super().revise_report(asset_type, title, source_content, current_document, feedback)

    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=SourceCapturingLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        with app.state.database.sessions() as db:
            blogger = Blogger(
                name="底稿分离博主",
                platform="xiaohongshu",
                report="# 第一部分：数据原材料\n笔记统计数据\n# 第二部分：任务一 — 生成 HTML 蒸馏报告\n**新增 CSS**",
            )
            db.add(blogger)
            db.commit()
            db.refresh(blogger)
            blogger_id = blogger.id

        response = client.post(f"/api/reports/blogger/{blogger_id}/feedback", json={"feedback": "整理为可读报告"})

    assert response.status_code == 201


def test_feedback_does_not_replace_a_long_report_with_only_a_summary(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        with app.state.database.sessions() as db:
            blogger = Blogger(name="完整报告博主", platform="xiaohongshu", report="真实内容结论。" * 800)
            db.add(blogger)
            db.commit()
            db.refresh(blogger)
            blogger_id = blogger.id

        response = client.post(
            f"/api/reports/blogger/{blogger_id}/feedback",
            json={"feedback": "调整表达，但保留完整报告"},
        )
        history = client.get(f"/api/reports/blogger/{blogger_id}/revisions")

    assert response.status_code == 422
    assert "内容过短" in response.json()["detail"]
    assert len(history.json()["items"]) == 1


def test_blogger_collection_feedback_requires_budget_confirmation_before_tikhub(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        blogger = client.post("/api/bloggers", json={"name": "测试博主", "platform": "xiaohongshu", "xiaohongshu_id": "creator-1"}).json()

        response = client.post(f"/api/reports/blogger/{blogger['id']}/feedback", json={"feedback": "请再多蒸 10 条内容后重写结论"})

    assert response.status_code == 202
    payload = response.json()
    assert payload["feedback"]["status"] == "awaiting_collection_confirmation"
    assert payload["collection"]["additional_count"] == 10
    assert payload["collection"]["request_budget"] > 0


def test_confirmed_collection_feedback_uses_total_cache_target_and_then_rewrites(tmp_path):
    class IncrementalDistiller:
        calls = []

        async def distill(self, payload, progress):
            self.calls.append(payload)
            progress("补充采集完成")
            return {
                "name": "测试博主",
                "persona": "真实体验型创作者",
                "style_rules": ["具体场景"],
                "prohibited_styles": ["空泛口号"],
                "report": "补充后的原始报告",
                "source_content": "可复用的蒸馏底稿",
                "raw": {"request_count": 10, "request_stats": {"detail": 10}},
            }

    cache_key = __import__("hashlib").sha256(b"xiaohongshu:account:creator-1").hexdigest()
    cache_dir = tmp_path / "distiller" / cache_key / "data"
    cache_dir.mkdir(parents=True)
    (cache_dir / "Creator_notes_details.json").write_text(json.dumps([{"note": {"id": str(index)}} for index in range(30)]), encoding="utf-8")
    distiller = IncrementalDistiller()
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM(), distiller_service=distiller, data_dir=tmp_path)
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        blogger = client.post("/api/bloggers", json={"name": "测试博主", "platform": "xiaohongshu", "xiaohongshu_id": "creator-1"}).json()
        feedback = client.post(f"/api/reports/blogger/{blogger['id']}/feedback", json={"feedback": "请多蒸 10 条，再调整总结"}).json()["feedback"]
        confirmed = client.post(f"/api/reports/blogger/{blogger['id']}/feedback/{feedback['id']}/confirm-collection")
        history = client.get(f"/api/reports/blogger/{blogger['id']}/revisions").json()["items"]

    assert confirmed.status_code == 202
    assert distiller.calls[0]["count"] == 40
    assert len(history) == 3
    assert history[0]["source_kind"] == "collection_feedback_rewrite"


def test_team_member_can_self_register_with_shared_token_and_confirmed_password(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_REGISTRATION_TOKEN", "shared-team-registration-token")
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        client.post("/api/auth/logout")
        assert client.get("/api/auth/registration-status").json() == {"enabled": True}

        mismatch = client.post(
            "/api/auth/register",
            json={
                "username": "member-one",
                "display_name": "成员一",
                "password": "member-password-123",
                "password_confirmation": "different-password",
                "registration_token": "shared-team-registration-token",
            },
        )
        registered = client.post(
            "/api/auth/register",
            json={
                "username": "member-one",
                "display_name": "成员一",
                "password": "member-password-123",
                "password_confirmation": "member-password-123",
                "registration_token": "shared-team-registration-token",
            },
        )
        me = client.get("/api/auth/me")

    assert mismatch.status_code == 422
    assert "两次输入的密码不一致" in mismatch.json()["detail"]
    assert registered.status_code == 201
    assert registered.json()["role"] == "project_member"
    assert me.json()["username"] == "member-one"


def test_self_registration_is_disabled_without_shared_token(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_REGISTRATION_TOKEN", raising=False)
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        client.post("/api/auth/logout")
        status = client.get("/api/auth/registration-status")
        response = client.post(
            "/api/auth/register",
            json={
                "username": "member-one",
                "display_name": "成员一",
                "password": "member-password-123",
                "password_confirmation": "member-password-123",
                "registration_token": "anything",
            },
        )

    assert status.json() == {"enabled": False}
    assert response.status_code == 503


def test_admin_can_change_registered_member_role_and_active_state(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_REGISTRATION_TOKEN", "shared-team-registration-token")
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        owner = client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"}).json()
        client.post("/api/auth/logout")
        member = client.post(
            "/api/auth/register",
            json={
                "username": "member-one",
                "display_name": "成员一",
                "password": "member-password-123",
                "password_confirmation": "member-password-123",
                "registration_token": "shared-team-registration-token",
            },
        ).json()
        client.post("/api/auth/logout")
        client.post("/api/auth/login", json={"username": "owner", "password": "safe-password-123"})

        promoted = client.patch(f"/api/users/{member['id']}", json={"role": "editor", "is_active": True})
        last_admin = client.patch(f"/api/users/{owner['id']}", json={"role": "project_member", "is_active": True})
        disabled = client.patch(f"/api/users/{member['id']}", json={"role": "editor", "is_active": False})
        client.post("/api/auth/logout")
        disabled_login = client.post("/api/auth/login", json={"username": "member-one", "password": "member-password-123"})

    assert promoted.status_code == 200
    assert promoted.json()["role"] == "editor"
    assert last_admin.status_code == 409
    assert disabled.json()["is_active"] is False
    assert disabled_login.status_code == 401
    assert disabled_login.json()["detail"] == "账号已停用"


def test_admin_can_reset_member_password_and_username_login_is_case_insensitive(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        member = client.post(
            "/api/users",
            json={"username": "Member-One", "display_name": "成员一", "password": "old-password-123", "role": "project_member"},
        ).json()
        mismatch = client.post(
            f"/api/users/{member['id']}/reset-password",
            json={"password": "new-password-123", "password_confirmation": "different-password"},
        )
        reset = client.post(
            f"/api/users/{member['id']}/reset-password",
            json={"password": "new-password-123", "password_confirmation": "new-password-123"},
        )
        client.post("/api/auth/logout")
        login = client.post("/api/auth/login", json={"username": "member-one", "password": "new-password-123"})

    assert mismatch.status_code == 422
    assert reset.status_code == 204
    assert login.status_code == 200
    assert login.json()["username"] == "Member-One"


def test_setup_refuses_to_create_admin_when_setup_token_is_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_SETUP_TOKEN", raising=False)
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        response = client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "anything"},
        )

        assert response.status_code == 503
        assert response.json()["detail"] == "服务器尚未配置 APP_SETUP_TOKEN，管理员初始化已禁用"
        assert client.get("/api/auth/setup-status").json() == {"setup_required": True}


def test_same_host_setup_is_allowed_when_reverse_proxy_changes_scheme(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        response = client.post(
            "/api/auth/setup",
            headers={"Origin": "https://testserver"},
            json={
                "username": "owner",
                "password": "safe-password-123",
                "setup_token": "test-setup-token",
            },
        )

        assert response.status_code == 201


def test_cross_site_setup_remains_blocked(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")

    with TestClient(app) as client:
        response = client.post(
            "/api/auth/setup",
            headers={"Origin": "https://attacker.example"},
            json={
                "username": "owner",
                "password": "safe-password-123",
                "setup_token": "test-setup-token",
            },
        )

        assert response.status_code == 403
        assert response.json()["detail"] == "已拦截跨站写入请求"
        assert client.get("/api/auth/setup-status").json() == {"setup_required": True}


def test_viral_formula_requires_human_review_before_entering_library(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
    )

    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        item = client.post(
            "/api/viral-items",
            json={
                "platform": "xiaohongshu",
                "source_url": "https://www.xiaohongshu.com/explore/example",
                "title": "洗澡水忽冷忽热怎么办",
                "content": "洗澡水忽冷忽热，换了恒温热水器之后终于稳定。",
                "transcript": "",
            },
        ).json()

        analyzed = client.post(f"/api/viral-items/{item['id']}/analyze")
        assert analyzed.status_code == 200
        assert analyzed.json()["status"] == "review"
        candidate = analyzed.json()["candidates"][0]

        assert client.get("/api/formulas").json()["items"] == []

        edited = client.patch(
            f"/api/formula-candidates/{candidate['id']}",
            json={"use_case": "厨卫家电种草"},
        )
        assert edited.json()["use_case"] == "厨卫家电种草"

        approved = client.post(f"/api/formula-candidates/{candidate['id']}/approve")
        assert approved.status_code == 200
        assert client.get("/api/formulas").json()["items"][0]["status"] == "approved"

        changed = client.patch(f"/api/formula-candidates/{candidate['id']}", json={"name": "人工再次修改"})
        assert changed.json()["status"] == "draft"
        assert client.get("/api/formulas").json()["items"] == []


def test_roles_protect_shared_knowledge_but_members_can_create_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_SETUP_TOKEN", "one-time-token")
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())

    with TestClient(app) as admin:
        denied = admin.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "wrong"})
        assert denied.status_code == 403
        assert admin.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "one-time-token"}).status_code == 201
        admin.post("/api/users", json={"username": "editor", "password": "safe-password-123", "role": "editor"})
        admin.post("/api/users", json={"username": "member", "password": "safe-password-123", "role": "project_member"})

    with TestClient(app) as editor:
        editor.post("/api/auth/login", json={"username": "editor", "password": "safe-password-123"})
        product = editor.post("/api/products", json={"name": "测试产品"})
        assert product.status_code == 201

    with TestClient(app) as member:
        member.post("/api/auth/login", json={"username": "member", "password": "safe-password-123"})
        assert member.post("/api/products", json={"name": "越权产品"}).status_code == 403
        project = member.post("/api/projects", json={"name": "合作项目", "product_id": product.json()["id"]})
        assert project.status_code == 201


def test_two_instances_never_share_workspace_data(tmp_path):
    app_a = create_app(database_url=f"sqlite:///{tmp_path / 'a.db'}")
    app_b = create_app(database_url=f"sqlite:///{tmp_path / 'b.db'}")

    with TestClient(app_a) as a:
        a.post("/api/auth/setup", json={"username": "owner-a", "password": "safe-password-123", "setup_token": "test-setup-token"})
        a.post("/api/products", json={"name": "只属于 A 的产品"})
        assert len(a.get("/api/products").json()["items"]) == 1
    with TestClient(app_b) as b:
        b.post("/api/auth/setup", json={"username": "owner-b", "password": "safe-password-123", "setup_token": "test-setup-token"})
        assert b.get("/api/products").json()["items"] == []


def test_strategy_must_be_confirmed_before_script_generation(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        product = client.post("/api/products", json={"name": "恒温热水器"}).json()
        project = client.post("/api/projects", json={"name": "七月合作", "product_id": product["id"]}).json()
        assert client.post(f"/api/projects/{project['id']}/script/generate").status_code == 409
        generated = client.post(f"/api/projects/{project['id']}/strategy/generate")
        assert generated.json()["strategy_status"] == "draft"
        client.patch(f"/api/projects/{project['id']}/strategy", json={"strategy": "人工修改后的策略"})
        client.post(f"/api/projects/{project['id']}/strategy/confirm")
        script = client.post(f"/api/projects/{project['id']}/script/generate")
        assert script.status_code == 200
        assert script.json()["scenes"][0]["duration"] == "0-3s"


def test_optional_feishu_and_safe_workspace_export(tmp_path, monkeypatch):
    for key in ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "PUBLIC_URL", "APP_ENCRYPTION_KEY"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_API_KEY", "must-not-be-exported")
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        assert client.get("/api/integrations/feishu/status").json() == {
            "configured": False,
            "oauth_configured": False,
            "public_link_import": True,
            "missing_variables": ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "PUBLIC_URL", "APP_ENCRYPTION_KEY"],
            "connected": False,
            "open_id": "",
        }
        assert client.post("/api/integrations/feishu/connect").status_code == 503
        client.post("/api/products", json={"name": "可导出的产品"})
        exported = client.get("/api/workspace/export")
        assert exported.status_code == 200
        with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
            workspace = json.loads(archive.read("workspace.json"))
            combined = archive.read("workspace.json").decode("utf-8")
        assert workspace["products"][0]["name"] == "可导出的产品"
        assert "must-not-be-exported" not in combined
        assert "password_hash" not in combined
        assert "access_token" not in combined


def test_public_feishu_reader_extracts_shared_doc_and_blocks_unsafe_targets(monkeypatch):
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)

    def public_resolver(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    def handler(request: httpx.Request):
        if request.url.path == "/docx/shared":
            return httpx.Response(302, headers={"location": "https://docs.feishu.cn/docx/final"})
        return httpx.Response(
            200,
            text="<html><head><title>公开产品 Brief</title></head><body><article><h1>公开产品 Brief</h1><p>核心卖点是恒温和低噪运行。</p></article></body></html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )

    service = FeishuService(public_transport=httpx.MockTransport(handler), resolver=public_resolver)
    document = asyncio.run(service.fetch_public_document("https://docs.feishu.cn/docx/shared"))

    assert document["title"] == "公开产品 Brief"
    assert "核心卖点是恒温和低噪运行" in document["content"]
    assert document["access_mode"] == "public"
    assert document["revision"]

    with pytest.raises(ValueError, match="仅支持飞书"):
        asyncio.run(service.fetch_public_document("https://example.com/docx/shared"))

    def private_resolver(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    unsafe = FeishuService(public_transport=httpx.MockTransport(handler), resolver=private_resolver)
    with pytest.raises(ValueError, match="安全校验"):
        asyncio.run(unsafe.fetch_public_document("https://docs.feishu.cn/docx/shared"))


def test_public_feishu_link_import_works_without_oauth_and_saves_snapshot(tmp_path, monkeypatch):
    for key in ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "PUBLIC_URL", "APP_ENCRYPTION_KEY"]:
        monkeypatch.delenv(key, raising=False)

    async def fake_public_document(self, url):
        assert url == "https://docs.feishu.cn/docx/shared"
        return {
            "external_id": "shared",
            "title": "恒温热水器 Brief",
            "content": "产品名称：恒温热水器\n完整正文：核心卖点是恒温和低噪运行。",
            "revision": "public-123",
            "access_mode": "public",
        }

    monkeypatch.setattr(FeishuService, "fetch_public_document", fake_public_document)
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", data_dir=tmp_path)
    payload = {
        "target_type": "product",
        "name": "恒温热水器",
        "url": "https://docs.feishu.cn/docx/shared",
        "content_kind": "raw",
        "approval_mode": "draft",
    }
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        preview = client.post("/api/imports/feishu/preview", json=payload)
        committed = client.post("/api/imports/feishu/commit", json=payload)
        product = client.get("/api/products").json()["items"][0]

    assert preview.status_code == 200
    assert preview.json()["access_mode"] == "public"
    assert committed.status_code == 201
    assert committed.json()["access_mode"] == "public"
    assert product["brief_content"] == "产品名称：恒温热水器\n完整正文：核心卖点是恒温和低噪运行。"


def test_text_file_import_creates_asset_without_running_llm(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        imported = client.post(
            "/api/imports/file",
            data={"target_type": "viral", "name": "手工上传爆文", "platform": "xiaohongshu"},
            files={"upload": ("note.txt", "只导入文字，不自动拆解。".encode("utf-8"), "text/plain")},
        )
        assert imported.status_code == 201
        item = imported.json()["item"]
        assert item["status"] == "draft"
        assert item["report"] == ""


def test_product_import_keeps_full_brief_and_extracts_only_core_identity(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        data_dir=tmp_path,
    )
    brief = "# 示例热水器\n\n品牌：示例品牌\n型号：EX-30\n\n这是需要完整交给脚本生成模型的产品正文。"

    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        imported = client.post(
            "/api/imports/file",
            data={"target_type": "product", "name": "", "platform": "other"},
            files={"upload": ("热水器-Brief.md", brief.encode("utf-8"), "text/markdown")},
        )

    assert imported.status_code == 201
    item = imported.json()["item"]
    assert item["name"] == "示例热水器"
    assert item["brand"] == "示例品牌"
    assert item["model"] == "EX-30"
    assert item["brief_content"] == brief
    assert item["selling_points"] == []
    assert item["audience"] == ""


def test_html_import_blocks_duplicate_draft_and_draft_can_be_deleted(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", data_dir=tmp_path)
    html = b"<html><script>alert('unsafe')</script><body><h1>Three-step hook</h1><p>Useful report</p></body></html>"

    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        first = client.post(
            "/api/imports/file",
            data={"target_type": "viral", "name": "External report", "platform": "xiaohongshu"},
            files={"upload": ("report.html", html, "text/html")},
        )
        duplicate = client.post(
            "/api/imports/file",
            data={"target_type": "viral", "name": "External report copy", "platform": "xiaohongshu"},
            files={"upload": ("report-copy.html", html, "text/html")},
        )
        deleted = client.delete(f"/api/viral-items/{first.json()['item']['id']}")
        remaining = client.get("/api/viral-items").json()["items"]

    assert first.status_code == 201
    assert "Useful report" in first.json()["item"]["content"]
    assert "unsafe" not in first.json()["item"]["content"]
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["target_id"] == first.json()["item"]["id"]
    assert deleted.status_code == 204
    assert remaining == []


def test_referenced_product_requires_replacement_and_preserves_project_history(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        old_product = client.post("/api/products", json={"name": "旧 Brief", "brief_content": "已经过时的完整产品信息"}).json()
        replacement = client.post("/api/products", json={"name": "新 Brief", "brief_content": "当前正确的完整产品信息"}).json()
        project = client.post("/api/projects", json={"name": "合作项目", "product_id": old_product["id"]}).json()
        client.patch(f"/api/projects/{project['id']}/strategy", json={"strategy": "旧策略"})
        client.post(f"/api/projects/{project['id']}/strategy/confirm")
        client.post(f"/api/projects/{project['id']}/script/generate")

        blocked = client.delete(f"/api/products/{old_product['id']}")
        deleted = client.delete(f"/api/products/{old_product['id']}?replacement_product_id={replacement['id']}")
        rebound = client.get("/api/projects").json()["items"][0]
        history = client.get(f"/api/projects/{project['id']}/history")
        export = client.get(f"/api/projects/{project['id']}/export/docx")
        stale_strategy_edit = client.patch(f"/api/projects/{project['id']}/strategy", json={"strategy": "试图复用旧策略"})
        stale_script_edit = client.patch(f"/api/projects/{project['id']}/script", json={"scenes": rebound["scenes"]})

    assert blocked.status_code == 409
    assert blocked.json()["detail"]["project_ids"] == [project["id"]]
    assert deleted.status_code == 204
    assert rebound["product_id"] == replacement["id"]
    assert rebound["strategy_status"] == "stale"
    assert rebound["script_status"] == "stale"
    assert history.status_code == 200
    assert history.json()["items"][0]["snapshot"]["product_id"] == old_product["id"]
    assert history.json()["items"][0]["snapshot"]["scenes"]
    assert export.status_code == 409
    assert stale_strategy_edit.status_code == 409
    assert stale_script_edit.status_code == 409


def test_changing_full_brief_marks_referencing_outputs_stale(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        product = client.post("/api/products", json={"name": "产品", "brief_content": "第一版完整正文"}).json()
        project = client.post("/api/projects", json={"name": "项目", "product_id": product["id"]}).json()
        client.patch(f"/api/projects/{project['id']}/strategy", json={"strategy": "第一版策略"})
        client.post(f"/api/projects/{project['id']}/strategy/confirm")
        updated = client.patch("/api/products/%s" % product["id"], json={"name": "产品", "brief_content": "第二版完整正文"})
        refreshed = client.get("/api/projects").json()["items"][0]
        history = client.get(f"/api/projects/{project['id']}/history").json()["items"]

    assert updated.json()["version"] == 2
    assert refreshed["product_version"] == 2
    assert refreshed["strategy_status"] == "stale"
    assert history[0]["snapshot"]["strategy"] == "第一版策略"


def test_existing_blogger_report_can_be_normalized_and_directly_approved(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        imported = client.post(
            "/api/imports/text",
            json={
                "target_type": "blogger",
                "name": "外部博主",
                "platform": "xiaohongshu",
                "content": "这是在其他地方已经完成的完整蒸馏报告。",
                "content_kind": "report",
                "approval_mode": "approved",
            },
        )

    assert imported.status_code == 201
    item = imported.json()["item"]
    assert item["status"] == "approved"
    assert item["persona"] == "外部博主：专业但不端着"
    assert item["report"] == "这是在其他地方已经完成的完整蒸馏报告。"


def test_blogger_distillation_accepts_profile_url_and_id_without_samples(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        created = client.post(
            "/api/bloggers/distill-jobs",
            json={
                "profile_url": "https://www.xiaohongshu.com/user/profile/abc",
                "xiaohongshu_id": "kle-test",
                "count": 50,
                "transcript_enabled": False,
            },
        )
        job = client.get(f"/api/bloggers/distill-jobs/{created.json()['id']}")
        blogger = client.get("/api/bloggers").json()["items"][0]

    assert created.status_code == 202
    assert job.json()["status"] == "completed"
    assert blogger["name"] == "测试博主"
    assert blogger["samples"] == []
    assert blogger["persona"] == "真实体验型创作者"
    assert blogger["report"] == "完整蒸馏报告"


def test_editor_can_list_persisted_distillation_jobs_after_page_reload(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        created = client.post(
            "/api/bloggers/distill-jobs",
            json={
                "profile_url": "https://www.xiaohongshu.com/user/profile/abc",
                "xiaohongshu_id": "kle-test",
                "count": 50,
            },
        ).json()

        # A fresh page has no in-memory job id and must recover from this collection.
        response = client.get("/api/bloggers/distill-jobs")

    assert response.status_code == 200
    recovered = response.json()["items"][0]
    assert recovered["id"] == created["id"]
    assert recovered["blogger_name"] == "测试博主"
    assert recovered["status"] == "completed"
    assert recovered["count"] == 50


def test_distillation_estimate_uses_economy_budget_without_paid_call(tmp_path):
    class EstimateOnlyDistiller:
        paid_calls = 0

        async def distill(self, payload, progress):
            self.paid_calls += 1
            raise AssertionError("an estimate must never call TikHub")

    distiller = EstimateOnlyDistiller()
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=distiller,
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        response = client.get(
            "/api/bloggers/distill-estimate",
            params={
                "profile_url": "https://www.xiaohongshu.com/user/profile/64f0abc123?xsec_token=test",
                "xiaohongshu_id": "kle-test",
                "count": 30,
                "collection_mode": "economy",
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "collection_mode": "economy",
        "requested_notes": 30,
        "request_min": 33,
        "request_max": 40,
        "request_budget": 45,
        "cache_hit": False,
        "cached_notes": 0,
        "estimated_paid_requests": {"min": 33, "max": 40},
        "estimated_usd": {"min": 0.33, "max": 0.4},
    }
    assert distiller.paid_calls == 0


def test_identical_active_distillation_submission_returns_same_job(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    payload = {
        "profile_url": "https://www.xiaohongshu.com/user/profile/abc?xsec_token=first",
        "xiaohongshu_id": "",
        "count": 50,
        "collection_mode": "economy",
        "refresh_public_content": False,
    }
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        first = client.post("/api/bloggers/distill-jobs", json=payload).json()
        with app.state.database.sessions() as db:
            job = db.get(DistillationJob, first["id"])
            job.status = "running"
            db.commit()
        duplicate_payload = {**payload, "profile_url": "https://www.xiaohongshu.com/user/profile/abc?xsec_token=refreshed"}
        duplicate = client.post("/api/bloggers/distill-jobs", json=duplicate_payload)

    assert duplicate.status_code == 202
    assert duplicate.json()["id"] == first["id"]
    assert duplicate.json()["collection_mode"] == "economy"
    assert duplicate.json()["request_budget"] == 65


def test_deleting_blogger_preserves_paid_distillation_history(tmp_path):
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        created = client.post(
            "/api/bloggers/distill-jobs",
            json={
                "profile_url": "https://www.xiaohongshu.com/user/profile/abc",
                "xiaohongshu_id": "kle-test",
                "count": 50,
            },
        ).json()

        assert client.delete(f"/api/bloggers/{created['blogger_id']}").status_code == 204
        history = client.get("/api/bloggers/distill-jobs").json()["items"]

    assert len(history) == 1
    assert history[0]["id"] == created["id"]
    assert history[0]["blogger_id"] is None
    assert history[0]["blogger_name"] == "测试博主"


def test_admin_diagnostics_find_orphaned_distillation_artifacts_without_exposing_paths(tmp_path):
    artifact_root = tmp_path / "distiller" / "legacy-creator"
    (artifact_root / "data").mkdir(parents=True)
    (artifact_root / "output").mkdir(parents=True)
    (artifact_root / "data" / "Legacy Creator_notes_details.json").write_text(
        json.dumps([{"note": {"title": "one"}}, {"note": {"title": "two"}}]),
        encoding="utf-8",
    )
    (artifact_root / "output" / "Legacy Creator_AI蒸馏任务.md").write_text(
        "# Legacy Creator\n\n已付费采集后留下的报告",
        encoding="utf-8",
    )

    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        response = client.get("/api/admin/distillation-diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["storage_writable"] is True
    assert payload["jobs"] == {}
    assert len(payload["artifacts"]) == 1
    artifact = payload["artifacts"][0]
    assert artifact["display_name"] == "Legacy Creator"
    assert artifact["detail_count"] == 2
    assert artifact["has_report"] is True
    assert artifact["recoverable"] is True
    assert "path" not in json.dumps(payload).lower()
    assert str(tmp_path) not in json.dumps(payload)


def test_admin_diagnostics_recognizes_partial_details_checkpoint_as_recoverable(tmp_path):
    artifact_root = tmp_path / "distiller" / "interrupted-creator" / "data"
    artifact_root.mkdir(parents=True)
    (artifact_root / "Interrupted Creator_details_partial.json").write_text(
        json.dumps([{"note": {"title": "already paid"}}]), encoding="utf-8"
    )
    (artifact_root / "request_audit.json").write_text(
        json.dumps({"request_count": 9}), encoding="utf-8"
    )
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        artifacts = client.get("/api/admin/distillation-diagnostics").json()["artifacts"]

    assert len(artifacts) == 1
    assert artifacts[0]["detail_count"] == 1
    assert artifacts[0]["has_details"] is True
    assert artifacts[0]["recoverable"] is True


def test_admin_can_recover_orphaned_report_without_paid_distillation(tmp_path):
    artifact_root = tmp_path / "distiller" / "recoverable"
    (artifact_root / "output").mkdir(parents=True)
    (artifact_root / "output" / "Recovered Creator_AI蒸馏任务.md").write_text(
        "# Recovered Creator\n\n已付费采集的完整报告",
        encoding="utf-8",
    )

    class RecoveryOnlyDistiller:
        paid_calls = 0
        recovery_calls = 0

        async def distill(self, payload, progress):
            self.paid_calls += 1
            raise AssertionError("recovery must never call paid distillation")

        async def recover(self, artifact, progress):
            self.recovery_calls += 1
            assert artifact["has_report"] is True
            progress("正在从已有报告恢复")
            return {
                "name": artifact["display_name"],
                "persona": "恢复的人设",
                "style_rules": ["真实场景"],
                "prohibited_styles": ["夸大效果"],
                "report": "已付费采集的完整报告",
                "raw": {"artifact_status": "report"},
            }

    distiller = RecoveryOnlyDistiller()
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=distiller,
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        artifact_id = client.get("/api/admin/distillation-diagnostics").json()["artifacts"][0]["id"]
        recovered = client.post(f"/api/admin/distillation-artifacts/{artifact_id}/recover")
        duplicate_recovery = client.post(f"/api/admin/distillation-artifacts/{artifact_id}/recover")
        diagnostics_after = client.get("/api/admin/distillation-diagnostics").json()
        bloggers = client.get("/api/bloggers").json()["items"]

    assert recovered.status_code == 201
    assert recovered.json()["item"]["name"] == "Recovered Creator"
    assert recovered.json()["tikhub_requests"] == 0
    assert distiller.paid_calls == 0
    assert distiller.recovery_calls == 1
    assert bloggers[0]["report"] == "已付费采集的完整报告"
    assert duplicate_recovery.status_code == 409
    assert diagnostics_after["artifacts"] == []


def test_restart_marks_active_distillation_as_interrupted_for_manual_retry(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'workspace.db'}"
    first_app = create_app(
        database_url=database_url,
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(first_app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        job_id = client.post(
            "/api/bloggers/distill-jobs",
            json={
                "profile_url": "https://www.xiaohongshu.com/user/profile/abc",
                "xiaohongshu_id": "kle-test",
                "count": 50,
            },
        ).json()["id"]

    with first_app.state.database.sessions() as db:
        job = db.get(DistillationJob, job_id)
        job.status = "running"
        job.progress = "正在采集公开笔记"
        job.error = ""
        job.result = {}
        db.commit()

    restarted_app = create_app(
        database_url=database_url,
        llm_service=FakeWorkspaceLLM(),
        distiller_service=FakeBloggerDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(restarted_app) as client:
        client.post("/api/auth/login", json={"username": "owner", "password": "safe-password-123"})
        recovered = client.get("/api/bloggers/distill-jobs").json()["items"][0]

    assert recovered["status"] == "failed"
    assert recovered["progress"] == "服务重启后等待重试"
    assert recovered["result"]["error_code"] == "service_interrupted"
    assert "人工重试" in recovered["error"]


def test_tikhub_payment_error_is_safe_and_same_job_can_retry(tmp_path):
    class PaymentThenSuccessDistiller:
        def __init__(self):
            self.calls = 0

        async def distill(self, payload: dict, progress):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError(
                    '博主蒸馏脚本失败（1）：Traceback (most recent call last):\n'
                    'urllib.error.HTTPError: HTTP Error 402: Payment Required\n'
                    'TikHubError: {"message":"Insufficient balance, this endpoint requires payment"}'
                )
            progress("正在生成报告")
            return {
                "name": "重试成功博主",
                "persona": "真实体验型创作者",
                "style_rules": [],
                "prohibited_styles": [],
                "report": "充值后成功生成的报告",
                "raw": {"collected": payload["count"]},
            }

    distiller = PaymentThenSuccessDistiller()
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=distiller,
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )
        created = client.post(
            "/api/bloggers/distill-jobs",
            json={"profile_url": "https://www.xiaohongshu.com/user/profile/payment", "count": 30},
        ).json()
        failed = client.get(f"/api/bloggers/distill-jobs/{created['id']}").json()

        confirmation = client.post(f"/api/bloggers/distill-jobs/{created['id']}/retry")
        retried = client.post(f"/api/bloggers/distill-jobs/{created['id']}/retry?confirm_paid_collection=true")
        completed = client.get(f"/api/bloggers/distill-jobs/{created['id']}").json()
        bloggers = client.get("/api/bloggers").json()["items"]

    assert failed["status"] == "failed"
    assert failed["result"]["error_code"] == "tikhub_payment_required"
    assert failed["error"] == "TikHub 可用余额不足；免费额度不适用于该端点，请充值后重试"
    assert "Traceback" not in failed["error"]
    assert confirmation.status_code == 409
    assert confirmation.json()["detail"]["confirmation_required"] is True
    assert distiller.calls == 2
    assert retried.status_code == 202
    assert retried.json()["id"] == created["id"]
    assert completed["status"] == "completed"
    assert completed["progress"] == "蒸馏完成"
    assert len(bloggers) == 1
    assert bloggers[0]["name"] == "重试成功博主"


def test_request_budget_exhaustion_pauses_job_and_preserves_partial_cache(tmp_path):
    class BudgetDistiller:
        async def distill(self, payload: dict, progress):
            raw_dir = tmp_path / "distiller" / payload["cache_key"] / "data"
            raw_dir.mkdir(parents=True, exist_ok=True)
            (raw_dir / "Budget Creator_notes_details.json").write_text(
                json.dumps([{"note": {"title": str(index)}} for index in range(20)]),
                encoding="utf-8",
            )
            (raw_dir / "request_audit.json").write_text(
                json.dumps({"request_count": 45, "request_stats": {"profile": 3, "detail": 42}}),
                encoding="utf-8",
            )
            raise RuntimeError("TikHub 请求预算已用完（45/45）")

    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'workspace.db'}",
        llm_service=FakeWorkspaceLLM(),
        distiller_service=BudgetDistiller(),
        data_dir=tmp_path,
    )
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        created = client.post(
            "/api/bloggers/distill-jobs",
            json={"profile_url": "https://www.xiaohongshu.com/user/profile/budget", "count": 30},
        ).json()
        job = client.get(f"/api/bloggers/distill-jobs/{created['id']}").json()

    assert job["status"] == "paused"
    assert job["result"]["error_code"] == "request_budget_exhausted"
    assert job["result"]["cached_notes"] == 20
    assert job["request_count"] == 45
    assert job["request_stats"] == {"profile": 3, "detail": 42}


def test_blogger_distillation_reports_missing_configuration_before_creating_draft(tmp_path, monkeypatch):
    monkeypatch.delenv("TIKHUB_API_TOKEN", raising=False)
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", data_dir=tmp_path)
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        response = client.post(
            "/api/bloggers/distill-jobs",
            json={"profile_url": "https://www.xiaohongshu.com/user/profile/abc", "count": 50},
        )
        bloggers = client.get("/api/bloggers").json()["items"]

    assert response.status_code == 503
    assert "TIKHUB_API_TOKEN" in response.json()["detail"]
    assert bloggers == []


def test_project_script_exports_open_as_docx_pdf_and_xlsx(tmp_path):
    from docx import Document
    from openpyxl import load_workbook
    from pypdf import PdfReader

    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", llm_service=FakeWorkspaceLLM())
    with TestClient(app) as client:
        client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
        product = client.post("/api/products", json={"name": "恒温热水器"}).json()
        project = client.post("/api/projects", json={"name": "导出项目", "product_id": product["id"]}).json()
        client.patch(f"/api/projects/{project['id']}/strategy", json={"strategy": "已经人工确认的策略"})
        client.post(f"/api/projects/{project['id']}/strategy/confirm")
        client.post(f"/api/projects/{project['id']}/script/generate")

        docx_response = client.get(f"/api/projects/{project['id']}/export/docx")
        pdf_response = client.get(f"/api/projects/{project['id']}/export/pdf")
        xlsx_response = client.get(f"/api/projects/{project['id']}/export/xlsx")

    doc = Document(io.BytesIO(docx_response.content))
    assert "导出项目" in "\n".join(p.text for p in doc.paragraphs)
    assert len(PdfReader(io.BytesIO(pdf_response.content)).pages) >= 1
    workbook = load_workbook(io.BytesIO(xlsx_response.content))
    assert workbook["分镜脚本"]["A4"].value == "序号"


def test_legacy_markdown_migration_is_idempotent(tmp_path):
    kb = tmp_path / "knowledge-base"
    product_dir = kb / "01-产品库"
    product_dir.mkdir(parents=True)
    (product_dir / "历史产品.md").write_text("# 历史产品\n\n已有卖点资料", encoding="utf-8")
    database_url = f"sqlite:///{tmp_path / 'workspace.db'}"

    for _ in range(2):
        app = create_app(database_url=database_url, legacy_kb_root=kb)
        with TestClient(app) as client:
            if client.get("/api/auth/setup-status").json()["setup_required"]:
                client.post("/api/auth/setup", json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"})
            else:
                client.post("/api/auth/login", json={"username": "owner", "password": "safe-password-123"})
            products = client.get("/api/products").json()["items"]
            assert [item["name"] for item in products] == ["历史产品"]
