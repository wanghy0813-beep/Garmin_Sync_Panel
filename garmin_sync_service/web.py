from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .ai_analysis import generate_ai_analysis_if_needed
from .auth import AuthError, _b64_decode, _b64_encode, build_auth_client
from .config import settings
from .dashboard import activity_bulk_download_archive, activity_detail_payload, activity_download_archive, activity_page_payload, activity_route_payload, activity_route_thumbnail_file, dashboard_payload, drilldown_payload, latest_activity_location_point, latest_report, sport_profile_payload
from .one_time_prompt import save_one_time_prompt
from .preferences import load_personal_profile, save_personal_profile, settings_overview
from .location_context import client_ip_from_request, infer_activity_location, locate_coordinates, locate_ip
from .reporting import generate_report, send_report_email
from .scheduler import DailyScheduler
from .system_status import (
    account_status_payload,
    record_ai_status,
    record_mail_status,
    record_report_status,
    record_service_status,
    record_ui_event,
    system_status_payload,
)
from .sync_runner import SyncRunner
from .version import APP_VERSION, asset_version, changelog_payload, version_info


ASSET_VERSION = asset_version()
app = FastAPI(title="Garmin Sync", version=APP_VERSION)
STATIC_DIR = Path(__file__).with_name("static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/garmin-sync/static", StaticFiles(directory=STATIC_DIR), name="prefixed-static")
account = build_auth_client(settings)
runner = SyncRunner(settings)
scheduler = DailyScheduler(settings, runner)
SSO_STATE_COOKIE = "garmin_sync_sso_state"
SSO_STATE_MAX_AGE = 10 * 60
SESSION_META_COOKIE = "garmin_sync_session_meta"


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "connect-src 'self'; "
        "base-uri 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'self'",
    )
    _apply_cache_headers(request, response)
    return response


def _apply_cache_headers(request: Request, response: Response) -> None:
    path = request.url.path
    is_static = path.startswith("/static/") or path.startswith("/garmin-sync/static/")
    if is_static:
        query = dict(parse_qsl(request.url.query, keep_blank_values=True))
        file_name = path.rsplit("/", 1)[-1]
        if query.get("v") or file_name in {"app-icon.png"}:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
        return
    if (path.endswith("/api/auth/me") or path in {"/api/auth/me", "/garmin-sync/api/auth/me"}) and response.status_code < 400:
        response.headers["Cache-Control"] = "private, max-age=30"
        return
    if path.startswith("/api/") or path.startswith("/garmin-sync/api/"):
        response.headers["Cache-Control"] = "no-store"
        return
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Cache-Control"] = "no-cache"


class PasswordLogin(BaseModel):
    phone: str
    password: str


class SmsSend(BaseModel):
    phone: str
    purpose: str = "login"
    captchaId: str
    captchaAnswer: str


class SmsLogin(BaseModel):
    phone: str
    code: str


class RegisterRequest(BaseModel):
    phone: str
    code: str
    password: str
    displayName: str = ""


class PasswordResetRequest(BaseModel):
    phone: str
    code: str
    newPassword: str


class PersonalProfileRequest(BaseModel):
    sex: str = ""
    birthDate: str = ""
    age: str = ""
    heightCm: str = ""
    weightTargetKg: str = ""
    fitnessLevel: str = ""
    trainingGoal: str = ""
    trainingHistory: str = ""
    raceHistory: str = ""
    injuryHistory: str = ""
    homeCity: str = ""
    homeDistrict: str = ""
    homeAddress: str = ""
    weatherLocation: str = ""
    locationSource: str = ""
    background: str = ""
    healthNotes: str = ""


class OneTimePromptRequest(BaseModel):
    prompt: str = ""
    context: dict[str, Any] = {}


class UiEventRequest(BaseModel):
    name: str = ""
    context: str = ""


def _model_payload(model: BaseModel) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.dict()


def _location_label(location: dict[str, Any]) -> str:
    return str(location.get("label") or " ".join(str(location.get(key) or "") for key in ["region", "city", "district"]).strip()).strip()


def _profile_with_recent_activity_location(settings_obj=settings, *, force: bool = False) -> dict[str, Any]:
    profile = load_personal_profile(settings_obj)
    today = datetime.now().date().isoformat()
    if not force and str(profile.get("locationSource") or "") == f"activity-route:{today}":
        return {"profile": profile, "updated": False, "location": None}
    point = latest_activity_location_point(settings_obj)
    if not point.get("available"):
        return {"profile": profile, "updated": False, "location": {"ok": False, "message": point.get("reason") or "没有最近运动轨迹"}}
    location = locate_coordinates(point.get("latitude"), point.get("longitude"))
    if not location.get("ok"):
        fallback = infer_activity_location(
            str(point.get("activityName") or ""),
            point.get("latitude"),
            point.get("longitude"),
            message=str(location.get("message") or ""),
        )
        location = {**fallback, "reverseGeocode": location}
    if not location.get("ok"):
        return {"profile": profile, "updated": False, "location": location}
    label = _location_label(location)
    if not label:
        return {"profile": profile, "updated": False, "location": location}
    saved = save_personal_profile(settings_obj, {
        **profile,
        "homeCity": str(location.get("city") or location.get("region") or ""),
        "homeDistrict": str(location.get("district") or ""),
        "homeAddress": "",
        "weatherLocation": label,
        "locationSource": f"activity-route:{today}",
    })
    return {"profile": saved, "updated": True, "location": {**location, "activity": point}}


def _auth_error(exc: AuthError) -> JSONResponse:
    return JSONResponse({"ok": False, "message": str(exc), "account": exc.payload}, status_code=exc.status_code)


def _is_wxylab_auth() -> bool:
    return settings.auth_provider == "wxylab"


def _legacy_login_disabled_response() -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "code": "LEGACY_LOGIN_DISABLED",
            "message": "网页登录只支持 WXY LAB 统一账号 SSO",
        },
        status_code=410,
    )


def _legacy_login_disabled_if_wxylab() -> JSONResponse | None:
    return _legacy_login_disabled_response() if _is_wxylab_auth() else None


def _safe_report_path(*parts: str) -> Path:
    reports_root = settings.reports_dir.resolve()
    candidate = reports_root.joinpath(*parts).resolve()
    try:
        candidate.relative_to(reports_root)
    except ValueError:
        raise HTTPException(status_code=404, detail="not found")
    return candidate


def _enforce_allowed_phone(phone: str) -> None:
    if str(phone or "").strip() != settings.account_allowed_phone:
        raise AuthError(403, "该账号未授权访问 Garmin Sync")


def _sso_cookie_secret() -> bytes:
    secret = settings.account_client_secret or settings.local_auth_session_secret
    if not secret:
        raise AuthError(500, "ACCOUNT_CLIENT_SECRET is not configured")
    return secret.encode("utf-8")


def _sign_sso_payload(payload: dict[str, Any]) -> str:
    body = _b64_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signature = hmac.new(_sso_cookie_secret(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64_encode(signature)}"


def _read_sso_payload(value: str) -> dict[str, Any]:
    try:
        body, signature = value.split(".", 1)
    except ValueError as exc:
        raise AuthError(400, "统一登录请求已失效，请重新登录") from exc
    expected = _b64_encode(hmac.new(_sso_cookie_secret(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        raise AuthError(400, "统一登录请求已失效，请重新登录")
    try:
        payload = json.loads(_b64_decode(body).decode("utf-8"))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthError(400, "统一登录请求已失效，请重新登录") from exc
    if int(payload.get("exp") or 0) <= int(time.time()):
        raise AuthError(400, "统一登录请求已过期，请重新登录")
    return payload


def _sign_session_payload(payload: dict[str, Any]) -> str:
    body = _b64_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signature = hmac.new(_sso_cookie_secret(), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64_encode(signature)}"


def _read_session_payload(value: str) -> dict[str, Any]:
    if not value:
        return {}
    try:
        body, signature = value.split(".", 1)
        expected = _b64_encode(hmac.new(_sso_cookie_secret(), body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return {}
        payload = json.loads(_b64_decode(body).decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _session_limits() -> tuple[int, int]:
    idle_seconds = max(5 * 60, int(settings.session_idle_minutes or 30) * 60)
    max_seconds = max(idle_seconds, int(settings.session_max_hours or 12) * 3600)
    return idle_seconds, max_seconds


def _set_session_meta(response: Response, *, login_at: int | None = None, now: int | None = None) -> None:
    current = int(now or time.time())
    idle_seconds, max_seconds = _session_limits()
    response.set_cookie(
        SESSION_META_COOKIE,
        _sign_session_payload({"loginAt": int(login_at or current), "lastSeenAt": current}),
        max_age=max_seconds,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def _clear_session_meta(response: Response) -> None:
    response.delete_cookie(SESSION_META_COOKIE, path="/")


def _check_session_meta(request: Request, response: Response) -> None:
    now = int(time.time())
    idle_seconds, max_seconds = _session_limits()
    meta = _read_session_payload(request.cookies.get(SESSION_META_COOKIE, ""))
    login_at = int(meta.get("loginAt") or now)
    last_seen = int(meta.get("lastSeenAt") or now)
    if now - login_at > max_seconds or now - last_seen > idle_seconds:
        _clear_cookies(response)
        raise HTTPException(status_code=401, detail="session expired")
    _set_session_meta(response, login_at=login_at, now=now)


def _set_sso_cookie(response: Response, payload: dict[str, Any]) -> None:
    response.set_cookie(
        SSO_STATE_COOKIE,
        _sign_sso_payload(payload),
        max_age=SSO_STATE_MAX_AGE,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def _clear_sso_cookie(response: Response) -> None:
    response.delete_cookie(SSO_STATE_COOKIE, path="/")


def _default_next_path() -> str:
    path = urlparse(settings.public_base_url).path.rstrip("/") if settings.public_base_url else ""
    return f"{path}/" if path else "/"


def _safe_next_path(value: str | None) -> str:
    text = str(value or "").strip()
    if text.startswith("/") and not text.startswith("//"):
        return text
    return _default_next_path()


def _account_url(url: str) -> str:
    if not url or not _is_wxylab_auth():
        return url
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.setdefault("client_id", settings.account_web_client_id)
    if settings.account_sso_theme:
        query.setdefault("theme", settings.account_sso_theme)
    return urlunparse(parsed._replace(query=urlencode(query)))


def _redirect_uri(request: Request) -> str:
    if settings.account_redirect_uri:
        return settings.account_redirect_uri
    return str(request.url_for("auth_callback"))


def _code_challenge(code_verifier: str) -> str:
    return _b64_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())


def _set_cookies(response: Response, tokens) -> None:
    secure = settings.cookie_secure
    response.set_cookie(
        settings.cookie_name_access,
        tokens.access_token,
        max_age=max(tokens.expires_in, 60),
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        settings.cookie_name_refresh,
        tokens.refresh_token,
        max_age=30 * 24 * 60 * 60,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    _set_session_meta(response)


def _clear_cookies(response: Response) -> None:
    response.delete_cookie(settings.cookie_name_access, path="/")
    response.delete_cookie(settings.cookie_name_refresh, path="/")
    _clear_session_meta(response)


async def _require_user(request: Request, response: Response) -> dict[str, Any]:
    _check_session_meta(request, response)
    access = request.cookies.get(settings.cookie_name_access, "")
    refresh = request.cookies.get(settings.cookie_name_refresh, "")
    if access:
        try:
            return await _current_user_from_access_token(access)
        except AuthError:
            pass
    if refresh:
        try:
            refreshed = await account.refresh(refresh)
            tokens = account.session_tokens(refreshed)
            user = await _current_user_from_access_token(tokens.access_token)
            _set_cookies(response, tokens)
            return user
        except AuthError:
            _clear_cookies(response)
    raise HTTPException(status_code=401, detail="not logged in")


async def _current_user_from_access_token(access_token: str) -> dict[str, Any]:
    user = account.enforce_allowed_user(await account.introspect(access_token))
    try:
        profile = await account.me(access_token)
    except (AttributeError, AuthError):
        return user
    profile_user = profile.get("user") or {}
    if not isinstance(profile_user, dict):
        return user
    merged = {**user, **profile_user}
    if settings.auth_provider == "wxylab" and str(merged.get("phone") or "") != settings.account_allowed_phone:
        raise AuthError(403, "该账号未授权访问 Garmin Sync")
    return merged


async def _validated_login(payload: dict[str, Any]):
    tokens = account.session_tokens(payload)
    try:
        user = await _current_user_from_access_token(tokens.access_token)
    except AuthError:
        await account.logout(tokens.access_token)
        raise
    return tokens, user


async def _attach_login_cookies(payload: dict[str, Any], response: Response) -> dict[str, Any]:
    tokens, user = await _validated_login(payload)
    _set_cookies(response, tokens)
    return user


@app.on_event("startup")
async def _startup() -> None:
    if settings.enable_scheduler:
        scheduler.start()


@app.on_event("shutdown")
async def _shutdown() -> None:
    scheduler.stop()


@app.get("/health")
@app.get("/garmin-sync/health")
async def health() -> dict[str, Any]:
    record_service_status(settings)
    return {
        "ok": True,
        "service": "garmin-sync",
        "scheduler": settings.enable_scheduler,
        "authProvider": settings.auth_provider,
        "accountClientId": settings.account_web_client_id,
        "version": version_info(settings),
    }


@app.get("/health/status")
@app.get("/garmin-sync/health/status")
async def health_status() -> dict[str, Any]:
    record_service_status(settings)
    return account_status_payload(settings, sync_status=runner.status())


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return render_html("login")


@app.get("/login", response_class=HTMLResponse)
async def login_page() -> str:
    return render_html("login")


@app.get("/overview", response_class=HTMLResponse)
async def overview_page() -> str:
    return render_html("login", initial_view="overview")


@app.get("/wellness", response_class=HTMLResponse)
async def health_page_view() -> str:
    return render_html("login", initial_view="health")


@app.get("/activities", response_class=HTMLResponse)
async def activities_page_view() -> str:
    return render_html("login", initial_view="activities")


@app.get("/archive", response_class=HTMLResponse)
async def archive_page_view() -> str:
    return render_html("login", initial_view="archive")


@app.get("/system", response_class=HTMLResponse)
async def system_page_view() -> str:
    return render_html("login", initial_view="system")


@app.get("/settings", response_class=HTMLResponse)
async def settings_page_view() -> str:
    return render_html("login", initial_view="settings")


@app.get("/report", response_class=HTMLResponse)
async def report_page_view() -> str:
    return render_html("login", initial_view="report")


@app.get("/version", response_class=HTMLResponse)
async def version_page_view() -> str:
    return render_html("login", initial_view="version")


@app.get("/changelog", response_class=HTMLResponse)
async def changelog_page_view() -> str:
    return render_html("login", initial_view="changelog")


CLIENT_ROUTE_VIEWS = {
    "login": "overview",
    "overview": "overview",
    "wellness": "health",
    "activities": "activities",
    "archive": "archive",
    "system": "system",
    "settings": "settings",
    "report": "report",
    "version": "version",
    "changelog": "changelog",
}


def _client_route_html(route: str) -> str:
    if route not in CLIENT_ROUTE_VIEWS:
        raise HTTPException(status_code=404, detail="Not Found")
    return render_html("login", initial_view=CLIENT_ROUTE_VIEWS[route])


@app.get("/garmin-sync", response_class=HTMLResponse)
@app.get("/garmin-sync/", response_class=HTMLResponse)
async def prefixed_index() -> str:
    return _client_route_html("overview")


@app.get("/garmin-sync/{client_route}", response_class=HTMLResponse)
async def prefixed_client_page(client_route: str) -> str:
    return _client_route_html(client_route)


@app.get("/register", response_class=HTMLResponse)
async def register_page() -> str:
    return render_html("register")


@app.get("/password-reset", response_class=HTMLResponse)
async def password_reset_page() -> str:
    return render_html("reset")


@app.get("/auth/start")
async def auth_start(request: Request) -> Response:
    if settings.auth_provider != "wxylab":
        return RedirectResponse(url=_safe_next_path("/login"), status_code=303)
    try:
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(48)
        redirect_uri = _redirect_uri(request)
        response = RedirectResponse(
            url=account.sso_authorize_url(
                state=state,
                code_challenge=_code_challenge(code_verifier),
                redirect_uri=redirect_uri,
            ),
            status_code=303,
        )
        _set_sso_cookie(
            response,
            {
                "state": state,
                "codeVerifier": code_verifier,
                "redirectUri": redirect_uri,
                "next": _safe_next_path(request.query_params.get("next")),
                "exp": int(time.time()) + SSO_STATE_MAX_AGE,
            },
        )
        return response
    except AuthError as exc:
        return _auth_error(exc)


@app.get("/auth/callback", name="auth_callback")
async def auth_callback(request: Request) -> Response:
    code = str(request.query_params.get("code") or "").strip()
    state = str(request.query_params.get("state") or "").strip()
    response: Response
    try:
        payload = _read_sso_payload(request.cookies.get(SSO_STATE_COOKIE, ""))
        if not code or not state or state != payload.get("state"):
            raise AuthError(400, "统一登录请求已失效，请重新登录")
        session_payload = await account.exchange_sso_code(
            code=code,
            code_verifier=str(payload.get("codeVerifier") or ""),
            redirect_uri=str(payload.get("redirectUri") or _redirect_uri(request)),
        )
        response = RedirectResponse(url=_safe_next_path(str(payload.get("next") or "")), status_code=303)
        await _attach_login_cookies(session_payload, response)
        _clear_sso_cookie(response)
        return response
    except AuthError as exc:
        response = HTMLResponse(
            f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>登录失败</title></head><body><main style="font-family:system-ui,sans-serif;max-width:520px;margin:56px auto;padding:0 20px"><h1>统一登录失败</h1><p>{html.escape(str(exc))}</p><p><a href="{html.escape(_safe_next_path('/login'), quote=True)}">返回登录</a></p></main></body></html>""",
            status_code=exc.status_code,
        )
        _clear_sso_cookie(response)
        return response


@app.get("/api/auth/captcha")
async def captcha() -> JSONResponse:
    if disabled := _legacy_login_disabled_if_wxylab():
        return disabled
    try:
        return JSONResponse(await account.captcha())
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/sms/send")
async def send_sms(body: SmsSend) -> JSONResponse:
    if disabled := _legacy_login_disabled_if_wxylab():
        return disabled
    try:
        _enforce_allowed_phone(body.phone)
        return JSONResponse(await account.send_sms(_model_payload(body)))
    except AuthError as exc:
        return _auth_error(exc)


async def _finish_login(payload: dict[str, Any], response: Response) -> JSONResponse:
    try:
        tokens, user = await _validated_login(payload)
    except AuthError as exc:
        return _auth_error(exc)
    login_response = JSONResponse({"ok": True, "user": user})
    _set_cookies(login_response, tokens)
    return login_response


@app.post("/api/auth/login/password")
async def login_password(body: PasswordLogin, response: Response) -> JSONResponse:
    if disabled := _legacy_login_disabled_if_wxylab():
        return disabled
    try:
        payload = await account.login_password(body.phone, body.password)
        return await _finish_login(payload, response)
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/login/sms")
async def login_sms(body: SmsLogin, response: Response) -> JSONResponse:
    if disabled := _legacy_login_disabled_if_wxylab():
        return disabled
    try:
        payload = await account.login_sms(body.phone, body.code)
        return await _finish_login(payload, response)
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/register")
async def register(body: RegisterRequest, response: Response) -> JSONResponse:
    if disabled := _legacy_login_disabled_if_wxylab():
        return disabled
    try:
        _enforce_allowed_phone(body.phone)
        payload = await account.register(body.phone, body.code, body.password, body.displayName)
        return await _finish_login(payload, response)
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/password/reset")
async def reset_password(body: PasswordResetRequest) -> JSONResponse:
    if disabled := _legacy_login_disabled_if_wxylab():
        return disabled
    try:
        _enforce_allowed_phone(body.phone)
        return JSONResponse(await account.reset_password(body.phone, body.code, body.newPassword))
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/logout")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    token = request.cookies.get(settings.cookie_name_access, "")
    if token:
        try:
            await account.logout(token)
        except AuthError:
            pass
    _clear_cookies(response)
    return {"ok": True}


@app.get("/api/auth/me")
async def me(request: Request, response: Response) -> dict[str, Any]:
    return {"ok": True, "user": await _require_user(request, response)}


@app.get("/api/dashboard")
async def dashboard(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    record_service_status(settings)
    data = dashboard_payload(
        settings,
        range_type=request.query_params.get("rangeType"),
        year=request.query_params.get("year"),
        month=request.query_params.get("month"),
        quarter=request.query_params.get("quarter"),
        week_start=request.query_params.get("weekStart"),
        include_view_data=False,
    )
    data["syncStatus"] = runner.status()
    return {"ok": True, "data": data}


@app.get("/api/system/status")
async def system_status(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    record_service_status(settings)
    return {"ok": True, "status": system_status_payload(settings, sync_status=runner.status())}


@app.get("/api/version")
async def app_version() -> dict[str, Any]:
    return {"ok": True, "version": version_info(settings)}


@app.get("/api/changelog")
async def app_changelog() -> dict[str, Any]:
    return {"ok": True, "changelog": changelog_payload(settings)}


@app.get("/api/drilldown")
async def chart_drilldown(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    key = str(request.query_params.get("key") or "")
    detail = drilldown_payload(
        settings,
        key,
        range_type=request.query_params.get("rangeType"),
        year=request.query_params.get("year"),
        month=request.query_params.get("month"),
        quarter=request.query_params.get("quarter"),
        week_start=request.query_params.get("weekStart"),
    )
    if not detail:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "detail": detail}


@app.get("/api/sync/status")
async def sync_status(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    return {"ok": True, "status": runner.status()}


@app.post("/api/sync/run")
async def run_sync(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    result = await asyncio.to_thread(runner.run_all)
    ai = None
    if result.get("ok") and settings.ai_auto_analyze_after_sync:
        payload = dashboard_payload(settings, include_long_range=True)
        payload["syncStatus"] = runner.status()
        ai = await asyncio.to_thread(
            generate_ai_analysis_if_needed,
            settings,
            payload,
            source_finished_at=str(result.get("finishedAt") or ""),
        )
        record_ai_status(settings, ai)
    return {"ok": bool(result.get("ok")), "result": result, "ai": ai}


@app.post("/api/reports/generate")
async def report_now(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    report = await asyncio.to_thread(generate_report, settings, runner.last_run())
    mail = await asyncio.to_thread(send_report_email, settings, report)
    record_report_status(settings, report)
    record_mail_status(settings, mail)
    return {"ok": True, "report": report, "mail": mail}


@app.post("/api/ai/analyze")
async def ai_analyze(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    payload = dashboard_payload(settings, include_long_range=True)
    payload["syncStatus"] = runner.status()
    source_finished_at = str((payload.get("lastRun") or {}).get("finishedAt") or "")
    analysis = await asyncio.to_thread(
        generate_ai_analysis_if_needed,
        settings,
        payload,
        source_finished_at=source_finished_at,
        force=True,
    )
    record_ai_status(settings, analysis)
    return {"ok": bool(analysis.get("ok")), "analysis": analysis}


@app.get("/api/settings")
async def get_settings(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    await asyncio.to_thread(_profile_with_recent_activity_location, settings)
    return {"ok": True, "settings": settings_overview(settings)}


@app.post("/api/settings/profile")
async def update_profile(body: PersonalProfileRequest, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    current = load_personal_profile(settings)
    payload = {**current, **_model_payload(body)}
    profile = save_personal_profile(settings, payload)
    return {"ok": True, "profile": profile, "settings": settings_overview(settings)}


@app.post("/api/settings/one-time-prompt")
async def update_one_time_prompt(body: OneTimePromptRequest, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    prompt = save_one_time_prompt(settings, body.prompt, body.context)
    return {"ok": True, "oneTimePrompt": prompt, "settings": settings_overview(settings)}


@app.get("/api/location/ip")
async def locate_current_ip(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    return {"ok": True, "location": locate_ip(client_ip_from_request(request))}


@app.get("/api/location/recent-activity")
async def locate_recent_activity(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    point = latest_activity_location_point(settings)
    if point.get("available"):
        location = locate_coordinates(point.get("latitude"), point.get("longitude"))
        if not location.get("ok"):
            fallback = infer_activity_location(
                str(point.get("activityName") or ""),
                point.get("latitude"),
                point.get("longitude"),
                message=str(location.get("message") or ""),
            )
            location = {**fallback, "reverseGeocode": location}
        return {"ok": True, "location": {**location, "activity": point}}
    fallback = locate_ip(client_ip_from_request(request))
    return {"ok": True, "location": {**fallback, "fallback": "ip", "activity": point}}


@app.post("/api/settings/profile/location/recent-activity")
async def update_profile_location_from_recent_activity(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    result = await asyncio.to_thread(_profile_with_recent_activity_location, settings, force=True)
    location = result.get("location") or {}
    if not result.get("updated"):
        return {"ok": bool(location.get("ok")), "location": location, "profile": result.get("profile"), "settings": settings_overview(settings)}
    return {"ok": True, "location": location, "profile": result.get("profile"), "settings": settings_overview(settings)}


@app.post("/api/ui/event")
async def track_ui_event(body: UiEventRequest, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    usage = record_ui_event(settings, body.name, body.context)
    return {"ok": True, "usage": usage}


@app.get("/api/activities")
async def activities_page(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    try:
        limit = int(request.query_params.get("limit", "30"))
    except ValueError:
        limit = 30
    try:
        offset = int(request.query_params.get("offset", "0"))
    except ValueError:
        offset = 0
    data = activity_page_payload(
        settings,
        range_type=request.query_params.get("rangeType"),
        year=request.query_params.get("year"),
        month=request.query_params.get("month"),
        quarter=request.query_params.get("quarter"),
        week_start=request.query_params.get("weekStart"),
        start_date=request.query_params.get("startDate"),
        end_date=request.query_params.get("endDate"),
        limit=limit,
        offset=offset,
    )
    return {"ok": True, "data": data}


@app.get("/api/sport-profile")
async def sport_profile(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    return {"ok": True, "data": sport_profile_payload(settings)}


@app.get("/api/activities/{activity_id}")
async def activity_detail(activity_id: str, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    detail = activity_detail_payload(settings, activity_id)
    if not detail:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "data": detail}


@app.get("/api/activities/{activity_id}/route")
async def activity_route(activity_id: str, request: Request, response: Response, quality: str = "zoom") -> dict[str, Any]:
    await _require_user(request, response)
    route = activity_route_payload(settings, activity_id, quality=quality)
    if not route:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "data": {"route": route}}


@app.get("/api/activities/{activity_id}/route-thumbnail.png")
async def activity_route_thumbnail(activity_id: str, request: Request, response: Response, quality: str = "archive") -> FileResponse:
    await _require_user(request, response)
    path = activity_route_thumbnail_file(settings, activity_id, quality=quality)
    if not path:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, media_type="image/png", filename=path.name)


@app.get("/api/activities/{activity_id}/download")
async def download_activity(activity_id: str, request: Request, response: Response) -> FileResponse:
    await _require_user(request, response)
    archive = activity_download_archive(settings, activity_id)
    if not archive:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(archive["path"], media_type="application/zip", filename=archive["name"])


@app.get("/api/activities/download/bulk")
async def download_activities_bulk(request: Request, response: Response) -> FileResponse:
    await _require_user(request, response)
    try:
        limit = int(request.query_params.get("limit", "200"))
    except ValueError:
        limit = 200
    archive = activity_bulk_download_archive(settings, limit=limit)
    if not archive:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(archive["path"], media_type="application/zip", filename=archive["name"])


@app.get("/api/reports/latest")
async def report_latest(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    return {"ok": True, "report": latest_report(settings)}


@app.get("/reports/{name}")
async def download_report(name: str, request: Request, response: Response) -> FileResponse:
    await _require_user(request, response)
    if "/" in name or "\\" in name or not name.startswith("garmin-daily-"):
        raise HTTPException(status_code=404, detail="not found")
    path = _safe_report_path(name)
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    if path.is_dir():
        readme = path / "README_ATTACHMENTS.md"
        if not readme.exists():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(readme, media_type="text/markdown", filename=readme.name)
    if path.suffix != ".zip":
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, media_type="application/zip", filename=name)


@app.get("/reports/{name}/{file_name}")
async def download_report_file(name: str, file_name: str, request: Request, response: Response) -> FileResponse:
    await _require_user(request, response)
    if "/" in name or "\\" in name or "/" in file_name or "\\" in file_name or not name.startswith("garmin-daily-"):
        raise HTTPException(status_code=404, detail="not found")
    if not file_name.endswith((".json", ".csv", ".md", ".txt")):
        raise HTTPException(status_code=404, detail="not found")
    path = _safe_report_path(name, file_name)
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    media_type = (
        "application/json"
        if file_name.endswith(".json")
        else "text/csv"
        if file_name.endswith(".csv")
        else "text/markdown"
        if file_name.endswith(".md")
        else "text/plain"
    )
    return FileResponse(path, media_type=media_type, filename=file_name)


AUTH_FORMS = {
    "login": r"""
    <section id="authPage" class="auth-wrap auth-ink hidden">
      <div class="auth-card">
        <div class="auth-mark" aria-hidden="true">衡</div>
        <div class="auth-copy">
          <span class="auth-kicker">WXY LAB 统一账号中心</span>
          <h1>Garmin Sync</h1>
          <p>使用统一账号进入训练、健康与报告工作台。网页端采用授权码与防伪校验，登录状态由安全会话保护。</p>
          <div class="auth-actions">
            <button id="loginBtn" type="button" onclick="startSsoLogin()">统一账号登录</button>
            <button class="light" type="button" onclick="openAccountProfile()">账号资料</button>
          </div>
          <div class="auth-meta">
            <span>统一登录</span><span>防伪校验</span><span>安全会话</span>
          </div>
          <div id="loginMsg" class="msg"></div>
        </div>
        <aside class="auth-panel" aria-label="登录说明">
          <b>统一登录</b>
          <span>账号中心负责身份验证、资料管理与安全策略；Garmin Sync 只接收验证后的会话结果。</span>
        </aside>
      </div>
    </section>
    """,
    "register": r"""
    <section id="authPage" class="auth-wrap auth-ink hidden">
      <div class="auth-card">
        <div class="auth-mark" aria-hidden="true">账</div>
        <div class="auth-copy">
          <span class="auth-kicker">统一账号中心</span>
          <h1>账号注册</h1>
          <p>注册、资料与安全验证由 WXY LAB 统一账号中心处理。</p>
          <div class="auth-actions">
            <button id="loginBtn" type="button" onclick="startSsoLogin()">统一账号登录</button>
            <a class="action-link" href="login">返回登录</a>
          </div>
          <div id="registerMsg" class="msg"></div>
        </div>
      </div>
    </section>
    """,
    "reset": r"""
    <section id="authPage" class="auth-wrap auth-ink hidden">
      <div class="auth-card">
        <div class="auth-mark" aria-hidden="true">安</div>
        <div class="auth-copy">
          <span class="auth-kicker">统一账号中心</span>
          <h1>密码与安全</h1>
          <p>密码重置、手机号验证与账号安全由 WXY LAB 统一账号中心处理。</p>
          <div class="auth-actions">
            <button id="loginBtn" type="button" onclick="startSsoLogin()">统一账号登录</button>
            <a class="action-link" href="login">返回登录</a>
          </div>
          <div id="resetMsg" class="msg"></div>
        </div>
      </div>
    </section>
    """,
}

LOCAL_AUTH_FORMS = {
    "login": r"""
    <section id="authPage" class="auth-wrap hidden">
      <div class="panel stack">
        <h2>登录</h2>
        <input id="loginIdentity" autocomplete="username" placeholder="用户名">
        <input id="loginPassword" type="password" autocomplete="current-password" placeholder="密码">
        <button id="loginBtn" type="button" onclick="loginPassword()">登录</button>
        <div id="loginMsg" class="msg"></div>
      </div>
    </section>
    """,
}


HTML_SHELL = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Garmin Sync</title>
  <link rel="icon" type="image/png" href="static/app-icon.png?v=__ASSET_VERSION__">
  <link rel="apple-touch-icon" href="static/app-icon.png?v=__ASSET_VERSION__">
  <link rel="stylesheet" href="static/dashboard.css?v=__ASSET_VERSION__">
</head>
<body>
  <header><div class="brand"><img class="brand-icon" src="static/app-icon.png?v=__ASSET_VERSION__" alt="" aria-hidden="true"><span>Garmin Sync</span></div><div class="header-actions"><button id="quickPromptBtn" class="quick-prompt-btn" type="button" onclick="openOneTimePromptDialog()">今日状态</button><div id="userLine" class="muted"></div></div></header>
  <main>
    __AUTH_FORM__

    <section id="app" class="hidden stack">
      <aside id="appChrome" class="app-chrome" aria-label="应用工具与导航">
        <div class="toolbar">
          <button onclick="loadDashboard()">刷新数据</button>
          <button class="light" onclick="runSync()">同步设备</button>
          <button class="light" onclick="generateReport()">发送日报</button>
          <button class="light" onclick="openOneTimePromptDialog()">今日状态</button>
          <span id="status" class="muted"></span>
        </div>
        <section class="sync-panel">
          <div class="sync-head">
            <div class="sync-title"><span id="syncBadge" class="sync-badge">读取中</span><b id="syncStatusText">同步状态</b></div>
            <span id="syncMessage" class="muted"></span>
          </div>
          <div class="sync-progress"><div id="syncProgressBar"></div></div>
          <div class="sync-meta">
            <div><span>当前步骤</span><b id="syncStep">-</b></div>
            <div><span>上次同步</span><b id="lastSyncAt">-</b></div>
            <div><span>上次成功</span><b id="lastSuccessAt">-</b></div>
            <div><span>上次邮件</span><b id="lastMailSentAt">-</b></div>
            <div><span>每日计划</span><b id="dailyRunTime">-</b></div>
            <div><span>状态更新时间</span><b id="syncUpdatedAt">-</b></div>
          </div>
        </section>
        <nav class="view-tabs" aria-label="数据视图">
          <button id="tab-overview" class="active" type="button" onclick="switchView('overview')" aria-label="总览"><span class="nav-short">总览</span><span class="nav-full">总览</span></button>
          <button id="tab-activities" type="button" onclick="switchView('activities')" aria-label="训练日历"><span class="nav-short">训练</span><span class="nav-full">训练日历</span></button>
          <button id="tab-health" type="button" onclick="switchView('health')" aria-label="健康趋势"><span class="nav-short">健康</span><span class="nav-full">健康趋势</span></button>
          <button id="tab-archive" type="button" onclick="switchView('archive')" aria-label="运动档案"><span class="nav-short">档案</span><span class="nav-full">运动档案</span></button>
          <button id="tab-report" type="button" onclick="switchView('report')" aria-label="日报附件"><span class="nav-short">日报</span><span class="nav-full">日报附件</span></button>
          <button id="tab-system" type="button" onclick="switchView('system')" aria-label="系统状态"><span class="nav-short">状态</span><span class="nav-full">系统状态</span></button>
          <button id="tab-settings" type="button" onclick="switchView('settings')" aria-label="个人设置"><span class="nav-short">设置</span><span class="nav-full">个人设置</span></button>
        </nav>
        <section id="periodFilter" class="period-filter"></section>
      </aside>
	      <section id="view-overview" class="view-section">
        <section id="overviewStatus" class="overview-status" aria-label="同步与运行状态"></section>
        <section id="aiInsightCards" class="insight-grid" aria-label="AI 关键状态"></section>
	        <div id="summaryCards" class="summary-grid"></div>
	        <div id="activityRangeCards" class="summary-grid"></div>
	        <div id="chartCards" class="chart-grid"></div>
        <section class="chart-card ai-card">
          <div class="section-title"><h2>AI 状态分析</h2><button id="aiBtn" class="light" type="button" onclick="refreshAiAnalysis()">刷新 AI 分析</button></div>
          <div id="aiAnalysis" class="ai-content empty"></div>
        </section>
      </section>
	      <section id="view-health" class="view-section hidden">
	        <div class="section-title"><h2 id="healthTitle">健康趋势</h2><span id="healthDate" class="muted"></span></div>
	        <div id="healthCards" class="health-grid"></div>
	      </section>
      <section id="view-activities" class="view-section hidden">
        <div class="section-title calendar-title-row"><h2 id="activityMonthTitle" class="calendar-month-title">训练日历</h2><div class="row"><button class="subtle" type="button" onclick="exportActivityCalendarImage()">导出图片</button><button class="subtle" type="button" onclick="downloadBulkActivities()">批量下载</button><span id="activityCount" class="muted"></span></div></div>
        <div class="activity-page-layout">
          <div class="activity-main">
            <div id="activityMonthSummary" class="summary-grid"></div>
            <div id="activityTimers" class="summary-grid"></div>
            <div id="activities" class="activity-list"></div>
          </div>
          <aside id="activityMonthTimeline" class="month-timeline" aria-label="月份时间轴"></aside>
        </div>
      </section>
      <section id="view-archive" class="view-section view-archive hidden">
        <div class="view-hero compact"><div><span class="page-kicker">运动档案</span><h2>比赛与长距离档案册</h2></div><span id="archiveUpdatedAt" class="muted"></span></div>
        <div id="archiveSummary" class="summary-grid"></div>
        <div id="archiveRecords" class="archive-book"></div>
      </section>
      <section id="view-system" class="view-section view-system hidden">
        <div class="view-hero compact"><div><span class="page-kicker">运行状态</span><h2>系统状态</h2></div><span id="systemUpdatedAt" class="muted"></span></div>
        <div id="systemCards" class="system-grid"></div>
        <div id="serviceHistory" class="system-history-grid"></div>
      </section>
      <section id="view-settings" class="view-section view-settings hidden">
        <div class="view-hero compact"><div><span class="page-kicker">个人设置</span><h2>个人背景与训练备注</h2></div><span id="settingsMsg" class="muted"></span></div>
        <div id="settingsCards" class="settings-grid"></div>
      </section>
      <section id="view-report" class="view-section hidden">
        <div class="view-hero compact"><div><span class="page-kicker">日报附件</span><h2>最近生成的日报文件</h2></div></div>
        <section class="report-card"><div><h3>Markdown、JSON 与 CSV 附件</h3><div id="report" class="muted"></div></div></section>
      </section>
      <section id="view-version" class="view-section view-version hidden">
        <div class="view-hero compact"><div><span class="page-kicker">版本信息</span><h2>当前版本</h2></div><button class="subtle" type="button" onclick="switchView('system')">返回系统</button></div>
        <div id="versionDetails" class="version-layout"></div>
      </section>
      <section id="view-changelog" class="view-section view-changelog hidden">
        <div class="view-hero compact"><div><span class="page-kicker">发布记录</span><h2>更新日志</h2></div><button class="subtle" type="button" onclick="switchView('version')">返回版本</button></div>
        <article id="changelogContent" class="markdown-body"></article>
      </section>
    </section>
    <dialog id="activityDialog">
      <div class="dialog-head">
        <div><h2 id="dialogTitle">运动详情</h2><div id="dialogMeta" class="muted"></div></div>
        <button class="subtle" type="button" onclick="closeActivityDialog()">关闭</button>
      </div>
      <div id="dialogBody" class="dialog-body stack"></div>
    </dialog>
    <dialog id="promptDialog">
      <div class="dialog-head">
        <div><h2>今日状态</h2><div id="promptDialogMeta" class="muted"></div></div>
        <button class="subtle" type="button" onclick="closePromptDialog()">关闭</button>
      </div>
      <div class="dialog-body stack">
        <textarea id="promptDialogText" placeholder="填写一段今日状态"></textarea>
        <div class="row"><button type="button" onclick="saveOneTimePrompt('dialog')">保存今日状态</button><button class="light" type="button" onclick="clearOneTimePrompt('dialog')">清空</button><span id="promptDialogMsg" class="muted"></span></div>
      </div>
    </dialog>
  </main>
  <script>window.GARMIN_SYNC_CONFIG=__APP_CONFIG_JSON__;</script>
  <script src="static/dashboard.js?v=__ASSET_VERSION__" defer></script></body>
</html>"""


def render_html(page: str, initial_view: str = "overview") -> str:
    forms = AUTH_FORMS if settings.auth_provider == "wxylab" else LOCAL_AUTH_FORMS
    resolved_page = page if page in forms else "login"
    resolved_view = initial_view if initial_view in {"overview", "health", "activities", "archive", "system", "settings", "report", "version", "changelog"} else "overview"
    idle_seconds = max(60, int(settings.session_idle_minutes or 30) * 60)
    app_config = {
        "page": resolved_page,
        "initialView": resolved_view,
        "sessionIdleSeconds": idle_seconds,
        "authProvider": settings.auth_provider,
        "accountSsoTheme": settings.account_sso_theme,
        "accountProfileUrl": _account_url(settings.account_profile_url),
        "version": version_info(settings),
    }
    return (
        HTML_SHELL.replace("__AUTH_FORM__", forms[resolved_page])
        .replace("__APP_CONFIG_JSON__", json.dumps(app_config, ensure_ascii=False))
        .replace("__ASSET_VERSION__", ASSET_VERSION)
    )


HTML = render_html("login")
