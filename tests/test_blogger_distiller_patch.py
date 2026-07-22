"""Audit the patch applied to the pinned MIT blogger-distiller dependency."""

from pathlib import Path


PATCH = Path(__file__).parents[1] / "patches" / "blogger-distiller-economy.patch"
DOCKERFILE = Path(__file__).parents[1] / "Dockerfile"


def test_economy_patch_removes_hidden_paid_work_and_enforces_budget():
    content = PATCH.read_text(encoding="utf-8")

    assert "buffer = max_notes + (0 if economy else 10)" in content
    assert 'quality_stats = {"economy_mode": True, "repaired": 0, "comments_fetched": 0}' in content
    assert "if self.request_budget and self.request_count >= self.request_budget" in content
    assert 'elif e.code == 402:' in content
    assert 'getattr(e, "status_code", None) in {401, 402}' in content
    assert "diff --git a/scripts/crawl_douyin.py" in content
    assert "if not economy:" in content


def test_economy_patch_disables_probes_and_uses_only_current_xhs_endpoints():
    content = PATCH.read_text(encoding="utf-8")

    assert "if not self.economy:" in content
    assert "self._router.auto_probe_and_reorder()" in content
    assert 'ep.get("group") == "app_v2"' in content
    assert "self._record_request(path)" in content


def test_image_build_normalizes_dependency_line_endings_before_applying_patch():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    normalize = "find scripts -type f -name '*.py' -exec sed -i 's/\\r$//' {} +"

    assert normalize in dockerfile
    assert dockerfile.index(normalize) < dockerfile.index("git apply --check")
