from pathlib import Path
from types import SimpleNamespace
import asyncio
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import Response

from garmin_sync_service.auth import AccountClient, AuthError, LocalAuthClient, hash_local_password
from garmin_sync_service.config import Settings


ALLOWED_PHONE = "15500000000"


def settings_for(tmp_path: Path) -> Settings:
    return Settings(
        root_dir=tmp_path,
        activity_project_dir=tmp_path / "garmin-activity-sync",
        weight_project_dir=tmp_path / "garmin-weight-sync",
        runtime_dir=tmp_path / "runtime",
        reports_dir=tmp_path / "runtime" / "reports",
        logs_dir=tmp_path / "runtime" / "logs",
        python_bin="python",
        auth_provider="wxylab",
        local_auth_username="admin",
        local_auth_password_hash="",
        local_auth_session_secret="test-session-secret",
        local_auth_session_hours=12,
        session_idle_minutes=30,
        session_max_hours=12,
        account_auth_base_url="https://wxylab.ltd/api/wxylab/account/v1",
        account_web_client_id="garmin-sync-web",
        account_service_client_id="garmin-sync-service",
        account_client_secret="secret",
        account_allowed_phone=ALLOWED_PHONE,
        account_sso_authorize_url="https://wxylab.ltd/sso/authorize",
        account_sso_token_url="https://wxylab.ltd/sso/token",
        account_redirect_uri="https://wxylab.ltd/garmin-sync/auth/callback",
        account_profile_url="https://wxylab.ltd/account/profile",
        cookie_secure=True,
        cookie_name_access="access",
        cookie_name_refresh="refresh",
        public_base_url="",
        sync_activity_days=30,
        sync_health_days=14,
        daily_run_time="06:30",
        enable_scheduler=False,
        smtp_host="",
        smtp_port=465,
        smtp_username="",
        smtp_password="",
        smtp_from="",
        smtp_to="",
        smtp_tls=True,
        smtp_ssl=True,
        mail_attachment_limit_mb=20,
        mail_provider="smtp",
        microsoft_graph_client_id="",
        microsoft_graph_tenant_id="consumers",
        microsoft_graph_scopes="offline_access User.Read Mail.Send",
        request_timeout_seconds=20,
        command_timeout_seconds=1800,
        mimo_api_key="",
        mimo_api_url="https://api.xiaomimimo.com/v1/chat/completions",
        mimo_model="mimo-v2.5-pro",
        ai_analysis_cache_hours=6,
        ai_auto_analyze_after_sync=True,
    )


def local_settings_for(tmp_path: Path) -> Settings:
    settings = settings_for(tmp_path)
    return settings.__class__(**{
        **settings.__dict__,
        "auth_provider": "local",
        "local_auth_username": "admin",
        "local_auth_password_hash": hash_local_password("correct-password"),
        "local_auth_session_secret": "local-test-session-secret",
    })


def test_local_auth_login_refresh_and_introspect(tmp_path):
    client = LocalAuthClient(local_settings_for(tmp_path))
    payload = asyncio.run(client.login_password("admin", "correct-password"))
    tokens = client.session_tokens(payload)

    user = client.enforce_allowed_user(asyncio.run(client.introspect(tokens.access_token)))
    assert user["username"] == "admin"
    assert user["provider"] == "local"

    refreshed = asyncio.run(client.refresh(tokens.refresh_token))
    assert client.session_tokens(refreshed).access_token


def test_local_auth_rejects_bad_password(tmp_path):
    client = LocalAuthClient(local_settings_for(tmp_path))
    with pytest.raises(AuthError):
        asyncio.run(client.login_password("admin", "wrong-password"))


def test_enforce_allowed_user_accepts_only_expected_client_and_phone(tmp_path):
    client = AccountClient(settings_for(tmp_path))
    user = client.enforce_allowed_user({
        "active": True,
        "tokenType": "opaque",
        "clientId": "garmin-sync-web",
        "user": {"phone": ALLOWED_PHONE, "accountId": "acc"},
    })
    assert user["phone"] == ALLOWED_PHONE


@pytest.mark.parametrize(
    "payload",
    [
        {"active": False, "tokenType": "opaque", "clientId": "garmin-sync-web", "user": {"phone": ALLOWED_PHONE}},
        {"active": True, "tokenType": "legacy", "clientId": None, "user": {"phone": ALLOWED_PHONE}},
        {"active": True, "tokenType": "opaque", "clientId": "marathontracker", "user": {"phone": ALLOWED_PHONE}},
        {"active": True, "tokenType": "opaque", "clientId": "garmin-sync-web", "user": {"phone": "13800138000"}},
    ],
)
def test_enforce_allowed_user_rejects_other_tokens(tmp_path, payload):
    client = AccountClient(settings_for(tmp_path))
    with pytest.raises(AuthError):
        client.enforce_allowed_user(payload)


def test_sso_authorize_url_uses_registered_client_and_pkce(tmp_path):
    client = AccountClient(settings_for(tmp_path))
    url = client.sso_authorize_url(
        state="state-value",
        code_challenge="challenge-value",
        redirect_uri="https://wxylab.ltd/garmin-sync/auth/callback",
    )
    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://wxylab.ltd/sso/authorize"
    assert query["client_id"] == ["garmin-sync-web"]
    assert query["redirect_uri"] == ["https://wxylab.ltd/garmin-sync/auth/callback"]
    assert query["state"] == ["state-value"]
    assert query["code_challenge"] == ["challenge-value"]
    assert query["code_challenge_method"] == ["S256"]


def test_finish_login_sets_cookies_on_returned_response(monkeypatch):
    from garmin_sync_service import web

    class FakeAccount:
        def session_tokens(self, payload):
            return SimpleNamespace(access_token="access-token", refresh_token="refresh-token", expires_in=3600)

        async def introspect(self, token):
            return {"active": True, "tokenType": "opaque", "clientId": "garmin-sync-web", "user": {"phone": ALLOWED_PHONE}}

        def enforce_allowed_user(self, payload):
            return payload["user"]

        async def logout(self, token):
            return None

    monkeypatch.setattr(web, "account", FakeAccount())
    response = asyncio.run(web._finish_login({"session": {}}, Response()))
    set_cookie_headers = [
        value.decode("latin1")
        for key, value in response.raw_headers
        if key.decode("latin1").lower() == "set-cookie"
    ]
    assert any("garmin_sync_access_token=access-token" in header for header in set_cookie_headers)
    assert any("garmin_sync_refresh_token=refresh-token" in header for header in set_cookie_headers)


def test_public_html_does_not_expose_allowed_phone():
    from garmin_sync_service.web import HTML

    assert ALLOWED_PHONE not in HTML
    assert "仅允许账号" not in HTML


def test_local_login_html_contains_username_password_only(monkeypatch, tmp_path):
    from garmin_sync_service import web

    monkeypatch.setattr(web, "settings", local_settings_for(tmp_path))
    login_html = web.render_html("login")
    assert "用户名" in login_html
    assert "密码" in login_html
    assert "图片验证码答案" not in login_html
    assert "发送短信验证码" not in login_html
    assert "注册并登录" not in login_html
    assert "onclick=\"resetPassword()\"" not in login_html

    assert "注册并登录" not in web.render_html("register")
    assert "onclick=\"resetPassword()\"" not in web.render_html("reset")


def test_wxylab_login_html_uses_sso_entrypoint(monkeypatch, tmp_path):
    from garmin_sync_service import web

    monkeypatch.setattr(web, "settings", settings_for(tmp_path))
    login_html = web.render_html("login")
    assert "统一账号登录" in login_html
    assert 'id="loginPhone"' not in login_html
    assert 'id="loginPassword"' not in login_html
    assert "图片验证码答案" not in login_html
    assert "发送短信验证码" not in login_html
    assert "注册并登录" not in login_html
    assert "onclick=\"resetPassword()\"" not in login_html

    register_html = web.render_html("register")
    reset_html = web.render_html("reset")
    assert "Account Center" in register_html
    assert "图片验证码答案" not in register_html
    assert "onclick=\"resetPassword()\"" not in reset_html


def test_dashboard_html_does_not_render_raw_health_json():
    from garmin_sync_service.web import render_html

    html = render_html("login")
    css = Path("garmin_sync_service/static/dashboard.css").read_text()
    assert "<pre>" not in html
    assert "JSON.stringify(h" not in html
    assert "healthCards" in html
    assert "activity-card" in css


def test_dashboard_html_uses_lightweight_tabbed_layout():
    from garmin_sync_service.web import render_html

    html = render_html("login")
    js = Path("garmin_sync_service/static/dashboard.js").read_text()
    css = Path("garmin_sync_service/static/dashboard.css").read_text()
    assert "view-tabs" in html
    assert "static/dashboard.css" in html
    assert "static/dashboard.js" in html
    assert "static/app-icon.png" in html
    assert "brand-icon" in html
    assert "apple-touch-icon" in html
    assert "GARMIN_SYNC_CONFIG" in html
    assert "chartCards" in html
    assert "tab-system" in html
    assert "tab-settings" in html
    assert "tab-report" in html
    assert "tab-tools" not in html
    assert "switchToolView" not in js
    assert "exportActivityCalendarImage" in html
    assert "drawActivityCalendarExport" in js
    assert "WXY LAB" in js
    assert "'农历 '+" not in js
    assert "grid-template-rows:repeat(6,72px)" in css
    assert "bottom:10px" in css
    assert "record-visuals" in html
    assert "systemCards" in html
    assert "serviceHistory" in html
    assert "settingsCards" in html
    assert "trackUiEvent" in js
    assert "/api/ui/event" in js
    assert "SESSION_IDLE_SECONDS" in js
    assert "openAccountProfile" in html
    assert "账号管理" in html
    assert "ai-section" in css
    assert "aiInsightCards" in html
    assert "insight-grid" in css
    assert "insight-card" in css
    assert "insight-ring" in css
    assert "renderAiInsightCards" in js
    assert "dailyDistanceTrend" in js
    assert "lastMailSentAt" in html
    assert "oneTimePrompt" in js
    assert "chart-point" in css
    assert "chart-axis" in css
    assert "setChartReadout" in js
    assert "periodFilter" in html
    assert "setPeriodRange" in js
    assert "activityVisibleRange" in js
    assert "startDate" in js
    assert "跑休" in js
    assert "range-more" in css
    assert "filter-eyebrow" in css
    assert "recent60" in js
    assert "recent30" in js
    assert "month" in js
    assert "week" in js
    assert "openChartDrilldown" in js
    assert "loadMoreActivities" in js
    assert "activityMonthSummary" in html
    assert "activityMonthTimeline" in html
    assert "training-calendar" in css
    assert "calendar-day" in css
    assert "calendar-event-pace" in js
    assert "@container (max-width:178px)" in css
    assert "recordVisualsHtml" in js
    assert "400m 圈数累计" in js
    assert "split-visual-grid" in css
    assert "activityCalendar" in js
    assert "openOneTimePromptDialog" in html
    assert "promptDialog" in html
    assert "scatter" in js
    assert "body-scale-health" in css
    assert "healthCategoryCard" in js
    assert "health-nested-grid" in css
    assert "grid-template-columns:1fr" in css
    assert "ai-section:last-child:nth-child(odd)" in css
    assert "ui-emoji" in css
    assert "font-size:1.22em" in css
    assert "stroke-width:2.2px" in css
    assert "transform:scale(1.18)" not in css
    assert "步数、距离、热量" not in html
    assert "静息心率、HRV、血氧" not in html
    assert "overflow-x:hidden" in css
    assert "chart-scroll{min-width:0;max-width:100%" in css
    assert "批量下载" in html
    assert "dailyDistanceBars" not in js
    assert "backdrop-filter" not in css
    assert "blur(" not in css


def test_dashboard_refresh_routes_are_registered():
    from garmin_sync_service import web

    paths = {getattr(route, "path", "") for route in web.app.routes}
    assert "/overview" in paths
    assert "/activities" in paths
    assert "/wellness" in paths
    assert "/garmin-sync/{client_route}" in paths

    html = web._client_route_html("activities")
    assert '"initialView": "activities"' in html
