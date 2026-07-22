"""One-time import of the repository's legacy Markdown knowledge base."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import select

from app.workspace_db import Blogger, Database, FormulaCandidate, LegacyImport, Product, Project, ProjectHistory


LEGACY_FORMULA_EVIDENCE_PREFIX = "旧知识库：02-"


def remove_legacy_formula_documents(database: Database) -> int:
    """Remove the former Markdown-as-formula import without touching authored formulas."""
    with database.sessions() as db:
        legacy_formulas = list(
            db.scalars(
                select(FormulaCandidate).where(
                    FormulaCandidate.viral_item_id.is_(None),
                    FormulaCandidate.evidence.like(f"{LEGACY_FORMULA_EVIDENCE_PREFIX}%"),
                )
            )
        )
        if not legacy_formulas:
            return 0

        removed_ids = {item.id for item in legacy_formulas}
        for project in db.scalars(select(Project)):
            previous_ids = list(project.formula_ids or [])
            retained_ids = [formula_id for formula_id in previous_ids if formula_id not in removed_ids]
            if retained_ids == previous_ids:
                continue
            db.add(
                ProjectHistory(
                    project_id=project.id,
                    reason="移除无爆文来源的旧公式",
                    snapshot={"formula_ids": previous_ids, "removed_formula_ids": sorted(removed_ids)},
                    created_by=project.created_by,
                )
            )
            project.formula_ids = retained_ids

        for formula in legacy_formulas:
            db.delete(formula)
        db.commit()
        return len(legacy_formulas)


def migrate_legacy_assets(database: Database, kb_root: Path) -> dict[str, int]:
    counts = {"products": 0, "formulas": 0, "bloggers": 0}
    if not kb_root.exists():
        return counts
    with database.sessions() as db:
        for path in sorted(kb_root.rglob("*.md")):
            relative = path.relative_to(kb_root).as_posix()
            if path.name.startswith("_") or path.name.lower() == "readme.md":
                continue
            if db.scalar(select(LegacyImport).where(LegacyImport.source_path == relative)):
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            target_type = ""
            target_id = 0
            if relative.startswith("01-"):
                item = Product(name=path.stem, notes=content, brief_content=content, evidence=[f"旧知识库：{relative}"], status="approved")
                db.add(item)
                db.flush()
                target_type, target_id = "product", item.id
                counts["products"] += 1
            elif relative.startswith("03-"):
                item = Blogger(name=path.stem, persona=content, status="approved")
                db.add(item)
                db.flush()
                target_type, target_id = "blogger", item.id
                counts["bloggers"] += 1
            if target_type:
                db.add(LegacyImport(source_path=relative, digest=digest, target_type=target_type, target_id=target_id))
        db.commit()
    return counts
