from fastapi.testclient import TestClient

from app.main import create_app


def test_index_versions_static_assets_from_railway_build_and_disables_html_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "1234567890abcdef1234567890abcdef12345678")
    app = create_app(database_url=f"sqlite:///{tmp_path / 'workspace.db'}", data_dir=tmp_path)

    with TestClient(app) as client:
        index = client.get("/")
        health = client.get("/health")

    assert index.status_code == 200
    assert '/static/styles.css?v=1234567890abcdef1234567890abcdef12345678' in index.text
    assert '/static/app.js?v=1234567890abcdef1234567890abcdef12345678' in index.text
    assert "__STATIC_VERSION__" not in index.text
    assert "no-store" in index.headers["cache-control"]
    assert health.json()["build"] == "12345678"
