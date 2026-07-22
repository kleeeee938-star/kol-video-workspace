"""Private-volume inventory for recoverable blogger distillation artifacts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class DistillationArtifact:
    id: str
    display_name: str
    root: Path
    details_file: Path | None
    analysis_file: Path | None
    report_file: Path | None
    list_file: Path | None
    detail_count: int
    modified_at: str

    @property
    def has_details(self) -> bool:
        return self.details_file is not None

    @property
    def has_report(self) -> bool:
        return self.report_file is not None

    @property
    def has_list(self) -> bool:
        return self.list_file is not None

    @property
    def recoverable(self) -> bool:
        return self.has_report or self.has_details

    def public(self) -> dict:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "detail_count": self.detail_count,
            "has_details": self.has_details,
            "has_report": self.has_report,
            "has_list": self.has_list,
            "recoverable": self.recoverable,
            "artifact_status": "report" if self.has_report else "details" if self.has_details else "list_only",
            "modified_at": self.modified_at,
        }


class DistillationArtifactStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def scan(self) -> list[DistillationArtifact]:
        if not self.root.is_dir():
            return []
        roots: set[Path] = set()
        for pattern in ("*_notes_details.json", "*_videos_details.json", "*_notes_list.json", "*_videos_list.json", "*AI*任务*.md"):
            for file in self.root.rglob(pattern):
                roots.add(self._artifact_root(file))
        for pattern in ("*_details_partial.json", "request_audit.json"):
            for file in self.root.rglob(pattern):
                roots.add(self._artifact_root(file))
        artifacts = [self._build(root) for root in roots]
        return sorted((item for item in artifacts if item), key=lambda item: item.modified_at, reverse=True)

    def get(self, artifact_id: str) -> DistillationArtifact | None:
        return next((item for item in self.scan() if item.id == artifact_id), None)

    def _artifact_root(self, file: Path) -> Path:
        current = file.parent
        while current != self.root and current.parent != self.root:
            if current.name in {"data", "output"}:
                return current.parent
            current = current.parent
        return current

    def _build(self, root: Path) -> DistillationArtifact | None:
        details = (
            self._newest(root, "*_notes_details.json")
            or self._newest(root, "*_videos_details.json")
            or self._newest(root, "*_details_partial.json")
        )
        analysis = self._newest(root, "*_analysis.json")
        report = self._newest(root, "*AI*任务*.md")
        listing = self._newest(root, "*_notes_list.json") or self._newest(root, "*_videos_list.json")
        audit = self._newest(root, "request_audit.json")
        files = [item for item in (details, analysis, report, listing, audit) if item]
        if not files:
            return None
        source = details or report or listing or analysis
        name = source.name
        for suffix in ("_notes_details.json", "_videos_details.json", "_notes_list.json", "_videos_list.json", "_analysis.json"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        if "_AI" in name:
            name = name.split("_AI", 1)[0]
        if name.endswith("_details_partial.json"):
            name = name[: -len("_details_partial.json")]
        detail_count = 0
        if details:
            try:
                payload = json.loads(details.read_text(encoding="utf-8"))
                detail_count = len(payload) if isinstance(payload, list) else 0
            except (OSError, json.JSONDecodeError):
                detail_count = 0
        relative = root.resolve().relative_to(self.root.resolve()).as_posix()
        artifact_id = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:24]
        modified = max(item.stat().st_mtime for item in files)
        return DistillationArtifact(
            id=artifact_id,
            display_name=name or root.name,
            root=root,
            details_file=details,
            analysis_file=analysis,
            report_file=report,
            list_file=listing,
            detail_count=detail_count,
            modified_at=datetime.fromtimestamp(modified, tz=timezone.utc).isoformat(),
        )

    @staticmethod
    def _newest(root: Path, pattern: str) -> Path | None:
        files = list(root.rglob(pattern))
        return max(files, key=lambda item: item.stat().st_mtime) if files else None
