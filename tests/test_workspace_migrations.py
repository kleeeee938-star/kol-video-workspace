"""Database migration safety tests for persisted workspace data."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.legacy_migration import remove_legacy_formula_documents
from app.main import create_app
from app.workspace_db import FormulaCandidate, Product, Project, ProjectHistory, User


def _config(database_path) -> Config:
    config = Config("alembic.ini")
    config.set_main_option("script_location", "app/migrations")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database_path}".replace("%", "%%"))
    return config


def test_distillation_history_migration_backfills_name_and_prevents_cascade(tmp_path):
    database_path = tmp_path / "workspace.db"
    config = _config(database_path)
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
        connection.execute("INSERT INTO alembic_version VALUES ('0002_imports_and_history')")
        connection.execute(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(80), display_name VARCHAR(120), "
            "password_hash VARCHAR(256), role VARCHAR(24), is_active BOOLEAN, created_at DATETIME)"
        )
        connection.execute(
            "CREATE TABLE bloggers (id INTEGER PRIMARY KEY, name VARCHAR(160), platform VARCHAR(32), profile_url TEXT, "
            "xiaohongshu_id VARCHAR(160), samples JSON, persona TEXT, report TEXT, style_rules JSON, prohibited_styles JSON, "
            "status VARCHAR(24), distillation_version INTEGER, created_by INTEGER, approved_by INTEGER, "
            "created_at DATETIME, updated_at DATETIME)"
        )
        connection.execute(
            "CREATE TABLE distillation_jobs (id VARCHAR(64) PRIMARY KEY, blogger_id INTEGER NOT NULL "
            "REFERENCES bloggers(id) ON DELETE CASCADE, profile_url TEXT NOT NULL, xiaohongshu_id VARCHAR(160) NOT NULL, "
            "platform VARCHAR(32) NOT NULL, count INTEGER NOT NULL, transcript_enabled BOOLEAN NOT NULL, mode VARCHAR(8) NOT NULL, "
            "status VARCHAR(24) NOT NULL, progress VARCHAR(240) NOT NULL, error TEXT NOT NULL, result JSON NOT NULL, "
            "created_by INTEGER, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
        )
        connection.execute(
            "INSERT INTO users (id, username, display_name, password_hash, role, is_active, created_at) "
            "VALUES (1, 'owner', 'Owner', 'hash', 'admin', 1, ?)",
            (now,),
        )
        connection.execute(
            "INSERT INTO bloggers (id, name, platform, profile_url, xiaohongshu_id, samples, persona, report, "
            "style_rules, prohibited_styles, status, distillation_version, created_by, approved_by, created_at, updated_at) "
            "VALUES (1, 'Paid Creator', 'xiaohongshu', 'https://example.test/profile/1', 'paid-creator', '[]', '', '', "
            "'[]', '[]', 'draft', 0, 1, NULL, ?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO distillation_jobs (id, blogger_id, profile_url, xiaohongshu_id, platform, count, "
            "transcript_enabled, mode, status, progress, error, result, created_by, created_at, updated_at) "
            "VALUES ('paid-job', 1, 'https://example.test/profile/1', 'paid-creator', 'xiaohongshu', 30, "
            "0, 'A', 'failed', 'failed', 'payment error', '{}', 1, ?, ?)",
            (now, now),
        )

    command.upgrade(config, "head")

    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(distillation_jobs)")}
        assert "blogger_name" in columns
        assert connection.execute(
            "SELECT blogger_name FROM distillation_jobs WHERE id='paid-job'"
        ).fetchone() == ("Paid Creator",)

        connection.execute("DELETE FROM bloggers WHERE id=1")
        assert connection.execute(
            "SELECT blogger_id, blogger_name FROM distillation_jobs WHERE id='paid-job'"
        ).fetchone() == (None, "Paid Creator")


def test_production_startup_backs_up_sqlite_before_migration(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_SETUP_TOKEN", "test-setup-token")
    database_path = tmp_path / "workspace.db"
    initial = create_app(database_url=f"sqlite:///{database_path}", data_dir=tmp_path)
    with TestClient(initial) as client:
        client.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "safe-password-123", "setup_token": "test-setup-token"},
        )

    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    production = create_app(data_dir=tmp_path)
    with TestClient(production):
        pass

    backups = list((tmp_path / "backups").glob("workspace-*.db"))
    assert len(backups) == 1
    assert backups[0].stat().st_size > 0


def test_legacy_formula_documents_are_removed_and_project_keeps_a_history_snapshot(tmp_path):
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}")
    with TestClient(app):
        with app.state.database.sessions() as db:
            user = User(username="owner", display_name="Owner", password_hash="hash", role="admin")
            product = Product(name="Example product", status="approved")
            db.add_all([user, product])
            db.flush()
            legacy = FormulaCandidate(
                name="Legacy product notes",
                category="legacy",
                template="Product parameters copied from the old knowledge base",
                evidence="旧知识库：02-爆文公式库/old-product-notes.md",
                status="approved",
            )
            project = Project(name="Existing project", product_id=product.id, formula_ids=[], created_by=user.id)
            db.add_all([legacy, project])
            db.flush()
            project.formula_ids = [legacy.id]
            db.commit()

        assert remove_legacy_formula_documents(app.state.database) == 1
        assert remove_legacy_formula_documents(app.state.database) == 0

        with app.state.database.sessions() as db:
            assert db.get(FormulaCandidate, legacy.id) is None
            saved_project = db.get(Project, project.id)
            assert saved_project.formula_ids == []
            assert db.scalar(select(func.count()).select_from(ProjectHistory).where(ProjectHistory.project_id == project.id)) == 1
