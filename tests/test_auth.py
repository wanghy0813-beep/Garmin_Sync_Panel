from pathlib import Path
from types import SimpleNamespace
import asyncio
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import Response
from fastapi.testclient import TestClient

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
        account_sso_theme="ink",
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


def test_account_client_normalizes_relative_avatar_url(tmp_path):
    client = AccountClient(settings_for(tmp_path))
    payload = client._normalize_user_payload({
        "ok": True,
        "avatarUrl": "/account/avatar/default/u.svg?v=1",
        "user": {
            "phone": ALLOWED_PHONE,
            "avatarUrl": "/account-assets/assets/default-avatar.svg?v=20260707-color",
        },
    })

    assert payload["avatarUrl"] == "https://wxylab.ltd/account/avatar/default/u.svg?v=1"
    assert payload["user"]["avatarUrl"] == "https://wxylab.ltd/account-assets/assets/default-avatar.svg?v=20260707-color"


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
    assert query["theme"] == ["ink"]


def test_finish_login_sets_cookies_on_returned_response(monkeypatch, tmp_path):
    from garmin_sync_service import web

    class FakeAccount:
        def session_tokens(self, payload):
            return SimpleNamespace(access_token="access-token", refresh_token="refresh-token", expires_in=3600)

        async def introspect(self, token):
            return {"active": True, "tokenType": "opaque", "clientId": "garmin-sync-web", "user": {"phone": ALLOWED_PHONE}}

        async def me(self, token):
            return {"ok": True, "user": {"phone": ALLOWED_PHONE, "displayName": "浩宇", "avatarUrl": "https://wxylab.ltd/account-assets/uploads/avatars/u.webp"}}

        def enforce_allowed_user(self, payload):
            return payload["user"]

        async def logout(self, token):
            return None

    test_settings = settings_for(tmp_path)
    monkeypatch.setattr(web, "settings", test_settings)
    monkeypatch.setattr(web, "account", FakeAccount())
    response = asyncio.run(web._finish_login({"session": {}}, Response()))
    set_cookie_headers = [
        value.decode("latin1")
        for key, value in response.raw_headers
        if key.decode("latin1").lower() == "set-cookie"
    ]
    assert any(f"{test_settings.cookie_name_access}=access-token" in header for header in set_cookie_headers)
    assert any(f"{test_settings.cookie_name_refresh}=refresh-token" in header for header in set_cookie_headers)


def test_current_user_uses_account_me_avatar(monkeypatch, tmp_path):
    from garmin_sync_service import web

    class FakeAccount:
        async def introspect(self, token):
            return {"active": True, "tokenType": "opaque", "clientId": "garmin-sync-web", "user": {"phone": ALLOWED_PHONE}}

        async def me(self, token):
            return {"ok": True, "user": {"phone": ALLOWED_PHONE, "displayName": "浩宇", "avatarUrl": "https://wxylab.ltd/account-assets/uploads/avatars/u.webp"}}

        def enforce_allowed_user(self, payload):
            return payload["user"]

    monkeypatch.setattr(web, "settings", settings_for(tmp_path))
    monkeypatch.setattr(web, "account", FakeAccount())

    user = asyncio.run(web._current_user_from_access_token("access-token"))

    assert user["displayName"] == "浩宇"
    assert user["avatarUrl"] == "https://wxylab.ltd/account-assets/uploads/avatars/u.webp"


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
    assert "Garmin Sync" in login_html
    assert "使用统一账号进入训练、健康与报告工作台" in login_html
    assert "佳明同步" not in login_html
    assert "accountSsoTheme" in login_html
    assert "theme=ink" in login_html
    assert "client_id=garmin-sync-web" in login_html
    assert 'id="loginPhone"' not in login_html
    assert 'id="loginPassword"' not in login_html
    assert "图片验证码答案" not in login_html
    assert "发送短信验证码" not in login_html
    assert "注册并登录" not in login_html
    assert "onclick=\"resetPassword()\"" not in login_html

    register_html = web.render_html("register")
    reset_html = web.render_html("reset")
    assert "统一账号中心" in register_html
    assert "图片验证码答案" not in register_html
    assert "onclick=\"resetPassword()\"" not in reset_html


def test_wxylab_legacy_login_api_is_disabled(monkeypatch, tmp_path):
    from garmin_sync_service import web

    monkeypatch.setattr(web, "settings", settings_for(tmp_path))
    client = TestClient(web.app)
    response = client.post("/api/auth/login/password", json={"phone": ALLOWED_PHONE, "password": "secret"})

    assert response.status_code == 410
    assert response.json()["code"] == "LEGACY_LOGIN_DISABLED"


def test_auth_start_redirect_contains_pkce_and_theme(monkeypatch, tmp_path):
    from garmin_sync_service import web

    wxylab_settings = settings_for(tmp_path)
    monkeypatch.setattr(web, "settings", wxylab_settings)
    monkeypatch.setattr(web, "account", AccountClient(wxylab_settings))
    client = TestClient(web.app)
    response = client.get("/auth/start?next=/activities", follow_redirects=False)
    parsed = urlparse(response.headers["location"])
    query = parse_qs(parsed.query)

    assert response.status_code == 303
    assert query["client_id"] == ["garmin-sync-web"]
    assert query["redirect_uri"] == ["https://wxylab.ltd/garmin-sync/auth/callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["theme"] == ["ink"]


def test_local_login_api_still_works(monkeypatch, tmp_path):
    from garmin_sync_service import web
    from garmin_sync_service.auth import LocalAuthClient

    local_settings = local_settings_for(tmp_path)
    monkeypatch.setattr(web, "settings", local_settings)
    monkeypatch.setattr(web, "account", LocalAuthClient(local_settings))
    client = TestClient(web.app)
    response = client.post("/api/auth/login/password", json={"phone": "admin", "password": "correct-password"})

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert f"{local_settings.cookie_name_access}=" in response.headers.get("set-cookie", "")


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
    assert "tab-archive" in html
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
    assert "v0.3.5" in html
    assert "systemCards" in html
    assert "serviceHistory" in html
    assert "settingsCards" in html
    assert "view-version" in html
    assert "view-changelog" in html
    assert "当前版本" in html
    assert "更新日志" in html
    assert "view-hero compact" in html
    assert "运行状态" in html
    assert "个人设置" in html
    assert "个人背景与训练备注" in html
    assert ">System<" not in html
    assert ">Settings<" not in html
    assert "trackUiEvent" in js
    assert "/api/ui/event" in js
    assert "SESSION_IDLE_SECONDS" in js
    assert "openAccountProfile" in js
    assert "renderUserLine" in js
    assert "account-trigger" in js
    assert "WXY_DEFAULT_AVATAR_URL" in js
    assert "preferredAvatarUrl" in js
    assert "width:40px;height:40px;min-width:40px" in css
    assert "width:48px;height:48px;min-width:48px" in css
    assert "width:36px;height:36px;min-width:36px" in css
    assert "renderVersionView" in js
    assert "renderChangelogView" in js
    assert "/api/version" in js
    assert "/api/changelog" in js
    assert "statusDateAxis" in js
    assert "账号管理" not in html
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
    assert "performanceAnalysisHtml" in js
    assert "专业运动分析" in js
    assert "professional-chart-canvas" in js
    assert "drawProfessionalCanvas" in js
    assert "强度分布" in js
    assert "每日 AI 已生成" in js
    assert "导出海报" in js
    assert "exportActivityPoster" in js
    assert "drawActivityPoster" in js
    assert "drawPosterMapBackdrop" in js
    assert "drawPosterRoute" in js
    assert "drawPosterDistance" in js
    assert "posterMetricPool" in js
    assert "openPosterExportDialog" in js
    assert "poster-dialog" in js
    assert "data-poster-option" in js
    assert "近30天跑量" in js
    assert "气温" in js
    assert "KM" in js
    assert "东方跑者档案" not in js
    assert "跑者档案" not in js
    assert "RUN ARCHIVE" not in js
    assert "档案艺术风" not in js
    assert "运动赛事风" not in js
    assert "fillText('R'" not in js
    assert "fillText('W'" not in js
    assert "▲ 快于均值" not in js
    assert "AI 上下文" in js
    assert "estimatedInputTokens" in js
    assert "pro-ai-brief" in css
    assert "400m 圈数累计" in js
    assert "分段表现图" in js
    assert "detailMetric" in js
    assert "detail-metrics" in css
    assert "split-chart-legend" in css
    assert "配速折线：越靠上越快" in js
    assert "drawSplitCanvas" in js
    assert "split-chart-canvas" in js
    assert "activityRouteHtml" in js
    assert "routePreviewHtml" in js
    assert "thumbnailUrl" in js
    assert "loading=\"lazy\"" in js
    assert "decoding=\"async\"" in js
    assert "detail-overview-grid" in js
    assert "activity-route-card" in css
    assert "routeStatusLabel" in js
    assert "routeProjection" in js
    assert "metersPerLon" in js
    assert "routeSegments" in js
    assert "smoothRoutePath" in js
    assert "midPoint" in js
    assert "routeSpeedColor" in js
    assert "routeRenderSvg" in js
    assert "routeSpeedLegendFromRender" in js
    assert "profileHomeCity" not in js
    assert "profileHomeDistrict" not in js
    assert "profileHomeAddress" not in js
    assert "刷新天气参考定位" in js
    assert "/api/settings/profile/location/recent-activity" in js
    assert "openRouteZoom" in js
    assert "/api/activities/" in js
    assert "/route?quality=zoom" in js
    assert "setRouteZoom" in js
    assert "routeZoomAt" in js
    assert "clampRouteZoom" in js
    assert "routeZoomWheel" in js
    assert "routeZoomPointerMove" in js
    assert "route-zoom-trigger" in css
    assert "route-thumbnail" in css
    assert "vector-effect:non-scaling-stroke" in css
    assert "route-speed-legend" in css
    assert "route-zoom-tools" in css
    assert "route-zoom-canvas" in css
    assert "transform-origin:0 0" in css
    assert "route-zoom-loading" in css
    assert "activity-detail-actions" in css
    assert "poster-export-modal" in css
    assert "poster-options-grid" in css
    assert "poster-field-picker" not in css
    assert "clip-path:none" in css
    assert "暂无有效轨迹" in js
    assert "严格 ≥21.097km" in js
    assert "自动识别 20-22.5km" not in js
    assert "detail-route-map" in css
    assert "loadOnce" in js
    assert "viewPromises" in js
    assert "canvas.getContext" in js
    assert "cadenceLabel" in js
    assert "system-card" in js
    assert "system-panel" in js
    assert "renderStatusBoard" in js
    assert "renderArchiveView" in js
    assert "locateProfileByRecentActivity" in js
    assert "statusBoardDetail" in js
    assert "toggleStatusNode" in js
    assert "selectStatusCell" in js
    assert "status-cell" in css
    assert "status-board-scroll" in css
    assert "--status-cell-count" in js
    assert "grid-template-columns:repeat(var(--status-cell-count" in css
    assert "profile-card" in js
    assert "mail-card" not in js
    assert "ai-card-settings" not in js
    assert "sync-card-settings" not in js

    assert "pro-metric-grid" in css
    assert "pro-visual-grid" in css
    assert "split-track" not in js
    assert "累计距离曲线" not in js
    assert "下载数据查看完整采样" not in js
    assert "split-visual-grid" in css
    assert "split-chart-scroll" in css
    assert "view-settings .settings-grid" in css
    assert "system-history-grid" in css
    assert "activityCalendar" in js
    assert "<em>今日</em>" in js
    assert "<em>today</em>" not in js
    assert "TODAY" not in js
    assert 'content:"月份"' in css
    assert 'content:"MONTH"' not in css
    assert "<span>使用</span>" in js
    assert "<span>个人设置</span>" in js
    assert "今日状态" in js
    assert "quickPromptBtn" in html
    assert "quick-prompt-btn" in css
    assert "填写一段今日状态" in html
    assert 'content:"☰"' in css
    assert "left:14px!important" in css
    assert "width:54px!important" in css
    assert "body.app-ready #tab-overview:before" in css
    assert "promptFatigue" not in js
    assert "promptSleep" not in js
    assert "promptNextWorkout" not in js
    assert "<span>Mail</span>" not in js
    assert "openOneTimePromptDialog" in html
    assert "promptDialog" in html
    assert "scatter" in js
    assert "body-scale-health" in css
    assert "healthCategoryCard" in js
    assert "health-nested-grid" in css
    assert "grid-template-columns:1fr" in css
    assert "ai-section:last-child:nth-child(odd)" in css
    assert "ui-emoji" in css
    assert "body.app-ready main" in css
    assert "body:after" in css
    assert "background-attachment:fixed" in css
    assert "font-size:1.22em" in css
    assert "stroke-width:2.2px" in css
    assert "transform:scale(1.18)" not in css
    assert "步数、距离、热量" not in html
    assert "静息心率、HRV、血氧" not in html
    assert "overflow-x:hidden" in css
    assert "chart-scroll{min-width:0;max-width:100%" in css
    assert "批量下载" in html
    assert "dailyDistanceBars" not in js
    assert "backdrop-filter" in css
    assert "blur(18px)" in css


def test_static_assets_use_versioned_browser_cache():
    from garmin_sync_service import web

    client = TestClient(web.app)
    icon = client.get(f"/static/app-icon.png?v={web.ASSET_VERSION}")
    html = client.get("/login")
    plain_js = client.get("/static/dashboard.js")

    assert icon.status_code == 200
    assert icon.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert plain_js.headers["cache-control"] == "public, max-age=3600"
    assert html.headers["cache-control"] == "no-cache"


def test_version_and_changelog_api_are_publicly_readable():
    from garmin_sync_service import web

    client = TestClient(web.app)
    version = client.get("/api/version")
    changelog = client.get("/api/changelog")

    assert version.status_code == 200
    assert version.json()["version"]["version"] == "0.3.5"
    assert version.json()["version"]["label"] == "v0.3.5"
    assert changelog.status_code == 200
    assert "<h2>v0.3.5 - 2026-07-08</h2>" in changelog.json()["changelog"]["html"]
    assert "版本机制" in changelog.json()["changelog"]["markdown"]


def test_recent_activity_location_falls_back_when_reverse_geocode_fails(monkeypatch, tmp_path):
    from garmin_sync_service import web

    async def allow_user(request, response):
        return {"id": "u1"}

    monkeypatch.setattr(web, "settings", settings_for(tmp_path))
    monkeypatch.setattr(web, "_require_user", allow_user)
    monkeypatch.setattr(
        web,
        "latest_activity_location_point",
        lambda settings: {
            "available": True,
            "activityId": "a1",
            "activityName": "西安市 - 长距离跑",
            "latitude": 34.25,
            "longitude": 108.94,
        },
    )
    monkeypatch.setattr(
        web,
        "locate_coordinates",
        lambda lat, lon: {"ok": False, "message": "经纬度反查失败：[Errno 101] Network is unreachable", "latitude": lat, "longitude": lon},
    )

    payload = asyncio.run(web.locate_recent_activity(SimpleNamespace(headers={}, client=None), Response()))

    assert payload["ok"] is True
    assert payload["location"]["ok"] is True
    assert payload["location"]["city"] == "西安市"
    assert payload["location"]["region"] == "陕西省"
    assert payload["location"]["reverseGeocode"]["ok"] is False


def test_prefixed_health_status_is_public_for_account_center(monkeypatch, tmp_path):
    from garmin_sync_service import web

    test_settings = settings_for(tmp_path)
    test_settings.ensure_dirs()
    monkeypatch.setattr(web, "settings", test_settings)
    client = TestClient(web.app)
    response = client.get("/garmin-sync/health/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["service"] == "garmin-sync"
    assert payload["status"] in {"operational", "degraded", "outage", "maintenance", "unknown"}
    assert payload["version"] == "0.3.5"
    assert isinstance(payload["components"], list)
    assert "metrics" in payload


def test_dashboard_refresh_routes_are_registered():
    from garmin_sync_service import web

    paths = {getattr(route, "path", "") for route in web.app.routes}
    assert "/health/status" in paths
    assert "/garmin-sync/health" in paths
    assert "/garmin-sync/health/status" in paths
    assert "/overview" in paths
    assert "/activities" in paths
    assert "/archive" in paths
    assert "/api/sport-profile" in paths
    assert "/api/activities/{activity_id}/route" in paths
    assert "/api/activities/{activity_id}/route-thumbnail.png" in paths
    assert "/api/settings/profile/location/recent-activity" in paths
    assert "/api/location/recent-activity" in paths
    assert "/wellness" in paths
    assert "/version" in paths
    assert "/changelog" in paths
    assert "/garmin-sync/{client_route}" in paths

    html = web._client_route_html("activities")
    assert '"initialView": "activities"' in html
    assert '"initialView": "version"' in web._client_route_html("version")
    assert '"initialView": "changelog"' in web._client_route_html("changelog")


def test_route_thumbnail_requires_authentication():
    from garmin_sync_service import web

    client = TestClient(web.app)
    response = client.get("/api/activities/a1/route-thumbnail.png?quality=archive")

    assert response.status_code == 401


def test_settings_auto_updates_weather_location_from_recent_activity(monkeypatch, tmp_path):
    from garmin_sync_service import web

    async def allow_user(request, response):
        return {"id": "u1"}

    test_settings = settings_for(tmp_path)
    test_settings.ensure_dirs()
    monkeypatch.setattr(web, "settings", test_settings)
    monkeypatch.setattr(web, "_require_user", allow_user)
    monkeypatch.setattr(
        web,
        "latest_activity_location_point",
        lambda settings: {
            "available": True,
            "activityId": "a1",
            "activityName": "石家庄市 - 基础训练",
            "latitude": 38.04,
            "longitude": 114.46,
        },
    )
    monkeypatch.setattr(
        web,
        "locate_coordinates",
        lambda lat, lon: {"ok": True, "region": "河北省", "city": "石家庄市", "district": "桥西区", "label": "河北省 石家庄市 桥西区", "source": "activity-route"},
    )

    payload = asyncio.run(web.get_settings(SimpleNamespace(headers={}, client=None), Response()))

    profile = payload["settings"]["profile"]
    assert profile["weatherLocation"] == "河北省 石家庄市 桥西区"
    assert profile["homeCity"] == "石家庄市"
    assert profile["homeDistrict"] == "桥西区"
    assert profile["homeAddress"] == ""
    assert profile["locationSource"] == f"activity-route:{date.today().isoformat()}"
