import re
from pathlib import Path

from bs4 import BeautifulSoup


STATIC = Path(__file__).parents[1] / "app" / "static"


def test_workspace_has_four_clickable_pages_and_no_inline_click_handlers():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    assert [button["data-page"] for button in soup.select(".nav-item")] == ["products", "viral", "bloggers", "projects"]
    assert all(soup.select_one(f"#page-{name}") for name in ["products", "viral", "bloggers", "projects"])
    assert not soup.select("[onclick]")


def test_frontend_uses_fetch_and_event_listeners_without_hardcoded_service_url():
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "fetch(" in javascript
    assert "addEventListener" in javascript
    assert "team-workspace.example" not in javascript


def test_workspace_uses_direct_business_labels_and_local_svg_icons():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    assert [button.get_text(" ", strip=True) for button in soup.select(".nav-item")] == [
        "产品库",
        "爆文库",
        "博主库",
        "合作项目",
    ]
    assert len(soup.select(".nav-item svg.nav-icon")) == 4
    assert soup.select_one(".space-backdrop[aria-hidden='true']")
    assert soup.select_one(".system-label")
    assert not any(word in html for word in ["项目航线", "爆文信号", "星际中枢", "产品核心"])


def test_dark_glass_theme_has_no_orange_or_continuous_animation():
    css = (STATIC / "styles.css").read_text(encoding="utf-8")

    assert "--ice:" in css
    assert "--glass:" in css
    assert "backdrop-filter" in css
    assert "prefers-reduced-motion" in css
    assert "--orange" not in css
    assert "#e76f36" not in css.lower()
    assert "letter-spacing: -" not in css
    assert ".sidebar { position: sticky" in css
    assert ".auth-panel h1 { font-size: clamp(2.35rem, 5vw, 3.65rem); }" in css
    assert "@keyframes" not in css
    assert "animation:" not in css


def test_page_motion_is_triggered_by_navigation_and_never_loops():
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")

    assert 'classList.add("is-switching")' in javascript
    assert 'classList.remove("is-switching")' in javascript
    assert "setInterval(" not in javascript


def test_blogger_distillation_has_persistent_submission_and_progress_feedback():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    progress = soup.select_one("#distillProgress")

    assert progress["role"] == "status"
    assert progress["aria-live"] == "polite"
    assert javascript.index("正在提交蒸馏任务") < javascript.index('const job=await api("/api/bloggers/distill-jobs"')
    assert all(label in javascript for label in ["任务已受理，正在排队", "正在蒸馏", "蒸馏完成", "蒸馏失败"])
    assert "暂时无法获取任务进度" in javascript
    assert 'finally{$("distillBloggerButton").disabled=false;}' not in javascript


def test_distillation_task_center_restores_jobs_and_polls_only_while_visible():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    assert soup.select_one("#distillationJobs")
    assert soup.select_one("#distillationTaskCenter")
    assert 'api("/api/bloggers/distill-jobs")' in javascript
    assert 'document.addEventListener("visibilitychange"' in javascript
    assert "document.hidden" in javascript
    assert "3000" in javascript
    assert 'api(`/api/bloggers/distill-jobs/${job.id}/retry`' in javascript
    assert "充值后重试" in javascript


def test_distillation_defaults_to_quota_saving_and_explains_api_request_cost():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    selected = soup.select_one("#bloggerDistillCount option[selected]")
    assert selected
    assert selected.get("value") == "30"
    assert soup.select_one("#distillationCostNote")
    assert "不等于 TikHub 请求次数" in soup.select_one("#distillationCostNote").get_text(" ", strip=True)
    assert '$("bloggerDistillCount").value="30"' in javascript


def test_distillation_ui_estimates_cost_exposes_cache_and_recovers_volume_artifacts():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    assert soup.select_one("#bloggerCollectionMode option[value='economy'][selected]")
    assert soup.select_one("#bloggerRefreshPublicContent")
    assert soup.select_one("#distillationEstimate")
    assert soup.select_one("#distillationArtifacts")
    assert 'api(`/api/bloggers/distill-estimate?' in javascript
    assert "request_budget" in javascript
    assert "request_count" in javascript
    assert "request_stats" in javascript
    assert "cache_hit" in javascript
    assert 'api("/api/admin/distillation-diagnostics")' in javascript
    assert 'api(`/api/admin/distillation-artifacts/${artifact.id}/recover`' in javascript
    assert "confirm_paid_collection=true" in javascript


def test_blogger_editor_keeps_empty_reports_compact_and_never_overflows_actions():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    fields = ["bloggerSamples", "bloggerPersona", "bloggerStyleRules", "bloggerProhibited", "bloggerReport"]
    for field_id in fields:
        field = soup.select_one(f"#{field_id}")
        assert field.get("data-autogrow") is not None
        assert int(field.get("rows", "0")) <= 4

    assert "resizeBloggerTextareas" in javascript
    assert "textarea.scrollHeight" in javascript
    assert "#bloggerForm textarea[data-autogrow]" in css
    assert re.search(r"\.form-heading,\s*\.stage-head\s*\{[^}]*flex-wrap\s*:\s*wrap", css, re.DOTALL)
    assert re.search(r"#bloggerForm \.form-heading \.button-row\s*\{[^}]*margin-left\s*:\s*auto", css, re.DOTALL)


def test_project_uses_clickable_viral_formula_cards_instead_of_ctrl_multiselect():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    assert soup.select_one("#projectFormulaChoices")
    assert not soup.select_one("select#projectFormulas")
    assert "爆文内容公式（可多选）" in html
    assert "renderProjectFormulaChoices" in javascript
    assert "projectFormulaSelection" in javascript


def test_reports_are_rendered_safely_and_offer_feedback_for_both_asset_types():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")

    assert 'id="viralReport"' in html
    assert 'id="bloggerReportReader"' in html
    assert 'id="viralReportSourceDownload"' in html
    assert 'id="bloggerReportSourceDownload"' in html
    assert "renderReportReader" in javascript
    assert "/api/reports/${assetType}/${item.id}/feedback" in javascript
    assert "loadReportHistory" in javascript
    assert "loadReportSourceDownload" in javascript
    assert "const revisions=(await api(`/api/reports/${assetType}/${item.id}/revisions`)).items||[]" in javascript
    assert "下载原始底稿" in javascript
    assert "textContent=" in javascript


def test_every_readable_report_has_a_visible_download_entry_even_without_a_raw_source():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")

    # A missing legacy source snapshot must not make the whole download affordance vanish.
    assert 'id="viralReportDownload"' in html
    assert 'id="bloggerReportDownload"' in html
    assert '下载当前报告' in html
    assert '/api/reports/${assetType}/${item.id}/download' in javascript


def test_report_reader_does_not_shadow_browser_document_or_hide_download_after_rendering():
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    active_reader = javascript.rsplit("function renderReportReader", 1)[-1]

    assert "const reportDocument=item.report_document" in active_reader
    assert "const document=item.report_document" not in active_reader
    assert "document.createElement" in active_reader


def test_business_pages_are_centered_and_capped_on_wide_screens():
    css = (STATIC / "styles.css").read_text(encoding="utf-8")

    page_rule = re.search(r"\.page\s*\{([^}]*)\}", css, re.DOTALL)
    assert page_rule
    declarations = page_rule.group(1)
    assert re.search(r"max-width\s*:\s*1360px", declarations)
    assert re.search(r"margin-inline\s*:\s*auto", declarations)
    assert ".split-view { display: grid; grid-template-columns: minmax(230px, 27%) minmax(0, 1fr);" in css
    assert "@media (max-width: 1080px)" in css
    assert "@media (max-width: 740px)" in css


def test_global_notice_is_a_single_accessible_viewport_centered_overlay():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    notice = soup.select_one("#globalNotice")
    assert notice
    assert notice.get("role") == "status"
    assert notice.get("aria-live") == "polite"

    overlay_rule = re.search(r"#globalNotice\s*\{([^}]*)\}", css, re.DOTALL)
    assert overlay_rule
    declarations = overlay_rule.group(1)
    assert re.search(r"position\s*:\s*fixed", declarations)
    assert re.search(r"left\s*:\s*50%", declarations)
    assert re.search(r"top\s*:\s*50%", declarations)
    assert re.search(r"transform\s*:\s*translate\(-50%,\s*-50%\)", declarations)
    assert re.search(r"width\s*:\s*min\(440px,\s*calc\(100vw\s*-\s*32px\)\)", declarations)
    assert "clearTimeout(notify.timer)" in javascript
    assert "5200" in javascript


def test_approved_viral_intake_resets_before_the_next_item_and_imports_show_busy_state():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    assert soup.select_one("#clearViralButton").get_text(strip=True) == "清空录入"
    assert '$("clearViralButton").addEventListener("click"' in javascript
    assert "知识库内容未删除" in javascript
    assert "function finishViralIntake(" in javascript
    assert 'state.selected.viral=null' in javascript
    assert 'markActive($("viralList"),null)' in javascript
    assert javascript.count('target==="viral"&&approvalMode==="approved"') == 3
    assert "所有候选公式已批准，可以录入下一篇爆文" in javascript
    assert all(label in javascript for label in ["正在上传…", "正在规范入库…", "正在读取飞书…"])
    assert "refreshImportedTarget(target)" in javascript


def test_login_screen_supports_safe_self_registration_and_admin_account_changes():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")

    assert soup.select_one("#authRegisterMode").get_text(strip=True) == "注册账号"
    assert soup.select_one("#authPasswordConfirmation")["type"] == "password"
    assert soup.select_one("#authRegistrationToken")["type"] == "password"
    assert soup.select_one("#newUserPasswordConfirmation")["type"] == "password"
    assert 'api("/api/auth/registration-status")' in javascript
    assert '"/api/auth/register"' in javascript
    assert "两次输入的密码不一致" in javascript
    assert 'api(`/api/users/${item.id}`' in javascript
    assert 'api(`/api/users/${item.id}/reset-password`' in javascript
    assert "重置密码" in javascript


def test_feishu_status_explains_missing_oauth_variables_but_keeps_public_import_available():
    javascript = (STATIC / "app.js").read_text(encoding="utf-8")

    assert "missing_variables" in javascript
    assert "公开链接可导入" in javascript
    assert "私密文档绑定尚缺" in javascript
    assert "公开链接仍可直接导入" in javascript
