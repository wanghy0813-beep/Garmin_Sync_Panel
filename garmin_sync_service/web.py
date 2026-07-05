from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .ai_analysis import generate_ai_analysis_if_needed
from .auth import AuthError, _b64_decode, _b64_encode, build_auth_client
from .config import settings
from .dashboard import activity_bulk_download_archive, activity_detail_payload, activity_download_archive, activity_page_payload, dashboard_payload, latest_report
from .one_time_prompt import save_one_time_prompt
from .preferences import save_personal_profile, settings_overview
from .reporting import generate_report, send_report_email
from .scheduler import DailyScheduler
from .system_status import record_service_status, record_ui_event
from .sync_runner import SyncRunner


app = FastAPI(title="Garmin Sync", version="0.1.0")
STATIC_DIR = Path(__file__).with_name("static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/garmin-sync/static", StaticFiles(directory=STATIC_DIR), name="prefixed-static")
account = build_auth_client(settings)
runner = SyncRunner(settings)
scheduler = DailyScheduler(settings, runner)
SSO_STATE_COOKIE = "garmin_sync_sso_state"
SSO_STATE_MAX_AGE = 10 * 60
SESSION_META_COOKIE = "garmin_sync_session_meta"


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
    age: str = ""
    heightCm: str = ""
    weightTargetKg: str = ""
    fitnessLevel: str = ""
    trainingGoal: str = ""
    background: str = ""
    healthNotes: str = ""


class OneTimePromptRequest(BaseModel):
    prompt: str = ""


class UiEventRequest(BaseModel):
    name: str = ""
    context: str = ""


def _model_payload(model: BaseModel) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    return model.dict()


def _auth_error(exc: AuthError) -> JSONResponse:
    return JSONResponse({"ok": False, "message": str(exc), "account": exc.payload}, status_code=exc.status_code)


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
            return account.enforce_allowed_user(await account.introspect(access))
        except AuthError:
            pass
    if refresh:
        try:
            refreshed = await account.refresh(refresh)
            tokens = account.session_tokens(refreshed)
            user = account.enforce_allowed_user(await account.introspect(tokens.access_token))
            _set_cookies(response, tokens)
            return user
        except AuthError:
            _clear_cookies(response)
    raise HTTPException(status_code=401, detail="not logged in")


async def _validated_login(payload: dict[str, Any]):
    tokens = account.session_tokens(payload)
    try:
        user = account.enforce_allowed_user(await account.introspect(tokens.access_token))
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
async def health() -> dict[str, Any]:
    record_service_status(settings)
    return {
        "ok": True,
        "service": "garmin-sync",
        "scheduler": settings.enable_scheduler,
        "authProvider": settings.auth_provider,
        "accountClientId": settings.account_web_client_id,
    }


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


@app.get("/system", response_class=HTMLResponse)
async def system_page_view() -> str:
    return render_html("login", initial_view="system")


@app.get("/settings", response_class=HTMLResponse)
async def settings_page_view() -> str:
    return render_html("login", initial_view="settings")


@app.get("/report", response_class=HTMLResponse)
async def report_page_view() -> str:
    return render_html("login", initial_view="report")


CLIENT_ROUTE_VIEWS = {
    "login": "overview",
    "overview": "overview",
    "wellness": "health",
    "activities": "activities",
    "system": "system",
    "settings": "settings",
    "report": "report",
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
    try:
        return JSONResponse(await account.captcha())
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/sms/send")
async def send_sms(body: SmsSend) -> JSONResponse:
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
    try:
        payload = await account.login_password(body.phone, body.password)
        return await _finish_login(payload, response)
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/login/sms")
async def login_sms(body: SmsLogin, response: Response) -> JSONResponse:
    try:
        payload = await account.login_sms(body.phone, body.code)
        return await _finish_login(payload, response)
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/register")
async def register(body: RegisterRequest, response: Response) -> JSONResponse:
    try:
        _enforce_allowed_phone(body.phone)
        payload = await account.register(body.phone, body.code, body.password, body.displayName)
        return await _finish_login(payload, response)
    except AuthError as exc:
        return _auth_error(exc)


@app.post("/api/auth/password/reset")
async def reset_password(body: PasswordResetRequest) -> JSONResponse:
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
    )
    data["syncStatus"] = runner.status()
    return {"ok": True, "data": data}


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
    return {"ok": bool(result.get("ok")), "result": result, "ai": ai}


@app.post("/api/reports/generate")
async def report_now(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    report = await asyncio.to_thread(generate_report, settings, runner.last_run())
    mail = await asyncio.to_thread(send_report_email, settings, report)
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
    return {"ok": bool(analysis.get("ok")), "analysis": analysis}


@app.get("/api/settings")
async def get_settings(request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    return {"ok": True, "settings": settings_overview(settings)}


@app.post("/api/settings/profile")
async def update_profile(body: PersonalProfileRequest, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    profile = save_personal_profile(settings, _model_payload(body))
    return {"ok": True, "profile": profile, "settings": settings_overview(settings)}


@app.post("/api/settings/one-time-prompt")
async def update_one_time_prompt(body: OneTimePromptRequest, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    prompt = save_one_time_prompt(settings, body.prompt)
    return {"ok": True, "oneTimePrompt": prompt, "settings": settings_overview(settings)}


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


@app.get("/api/activities/{activity_id}")
async def activity_detail(activity_id: str, request: Request, response: Response) -> dict[str, Any]:
    await _require_user(request, response)
    detail = activity_detail_payload(settings, activity_id)
    if not detail:
        raise HTTPException(status_code=404, detail="not found")
    return {"ok": True, "data": detail}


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
    path = settings.reports_dir / name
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
    path = settings.reports_dir / name / file_name
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    media_type = "application/json" if file_name.endswith(".json") else "text/csv" if file_name.endswith(".csv") else "text/plain"
    return FileResponse(path, media_type=media_type, filename=file_name)


AUTH_FORMS = {
    "login": r"""
    <section id="authPage" class="auth-wrap hidden">
      <div class="panel stack">
        <h2>登录</h2>
        <p class="hint">使用 WXY LAB 统一账号登录。</p>
        <button id="loginBtn" type="button" onclick="startSsoLogin()">统一账号登录</button>
        <div id="loginMsg" class="msg"></div>
      </div>
    </section>
    """,
    "register": r"""
    <section id="authPage" class="auth-wrap hidden">
      <div class="panel stack">
        <h2>注册账号</h2>
        <p class="hint">账号注册由 WXY LAB Account Center 统一处理。</p>
        <button id="loginBtn" type="button" onclick="startSsoLogin()">前往统一账号登录</button>
        <div class="link-row"><a href="login">返回登录</a></div>
        <div id="registerMsg" class="msg"></div>
      </div>
    </section>
    """,
    "reset": r"""
    <section id="authPage" class="auth-wrap hidden">
      <div class="panel stack">
        <h2>重置密码</h2>
        <p class="hint">密码管理由 WXY LAB Account Center 统一处理。</p>
        <button id="loginBtn" type="button" onclick="startSsoLogin()">前往统一账号登录</button>
        <div class="link-row"><a href="login">返回登录</a></div>
        <div id="resetMsg" class="msg"></div>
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
  <header><div class="brand"><img class="brand-icon" src="static/app-icon.png?v=__ASSET_VERSION__" alt="" aria-hidden="true"><span>Garmin Sync</span></div><div id="userLine" class="muted"></div></header>
  <main>
    __AUTH_FORM__

    <section id="app" class="hidden stack">
      <aside id="appChrome" class="app-chrome" aria-label="应用工具与导航">
        <div class="toolbar">
          <button onclick="loadDashboard()">刷新</button>
          <button class="light" onclick="runSync()">立即同步</button>
          <button class="light" onclick="openOneTimePromptDialog()">临时提示词</button>
          <button class="light" onclick="generateReport()">生成并发送邮件</button>
          <button class="light" onclick="openAccountProfile()">账号管理</button>
          <button class="danger" onclick="logout()">退出</button>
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
          <button id="tab-overview" class="active" type="button" onclick="switchView('overview')">概览</button>
          <button id="tab-health" type="button" onclick="switchView('health')">健康</button>
          <button id="tab-activities" type="button" onclick="switchView('activities')">运动</button>
          <button id="tab-system" type="button" onclick="switchView('system')">系统</button>
          <button id="tab-settings" type="button" onclick="switchView('settings')">设置</button>
          <button id="tab-report" type="button" onclick="switchView('report')">报告</button>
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
      <section id="view-system" class="view-section hidden">
        <div class="section-title"><h2>系统状态</h2><span id="systemUpdatedAt" class="muted"></span></div>
        <div id="systemCards" class="system-grid"></div>
        <section class="chart-card"><h3>服务健康历史</h3><div id="serviceHistory" class="history-list"></div></section>
      </section>
      <section id="view-settings" class="view-section hidden">
        <div class="section-title"><h2>设置</h2><span id="settingsMsg" class="muted"></span></div>
        <div id="settingsCards" class="settings-grid"></div>
      </section>
      <section id="view-report" class="view-section hidden">
        <section class="report-card"><div><h3>报告附件</h3><div id="report" class="muted"></div></div></section>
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
        <div><h2>个人状态 & 下次训练计划</h2><div id="promptDialogMeta" class="muted"></div></div>
        <button class="subtle" type="button" onclick="closePromptDialog()">关闭</button>
      </div>
      <div class="dialog-body stack">
        <p class="hint">填写今天疲劳、疼痛、睡眠主观感受、下一次训练目标等。AI 和邮件都使用完之前会保留，你可以随时回来编辑。</p>
        <textarea id="promptDialogText" placeholder="例：昨晚睡眠一般，小腿有轻微酸痛；下次计划 8km 轻松跑，配速控制在 5:50-6:10/km。"></textarea>
        <div class="row"><button type="button" onclick="saveOneTimePrompt('dialog')">保存临时提示词</button><button class="light" type="button" onclick="clearOneTimePrompt('dialog')">清空</button><span id="promptDialogMsg" class="muted"></span></div>
      </div>
    </dialog>
  </main>
  <script>window.GARMIN_SYNC_CONFIG=__APP_CONFIG_JSON__;</script>
  <script src="static/dashboard.js?v=__ASSET_VERSION__" defer></script></body>
</html>"""


def render_html(page: str, initial_view: str = "overview") -> str:
    forms = AUTH_FORMS if settings.auth_provider == "wxylab" else LOCAL_AUTH_FORMS
    resolved_page = page if page in forms else "login"
    resolved_view = initial_view if initial_view in {"overview", "health", "activities", "system", "settings", "report"} else "overview"
    idle_seconds = max(60, int(settings.session_idle_minutes or 30) * 60)
    app_config = {
        "page": resolved_page,
        "initialView": resolved_view,
        "sessionIdleSeconds": idle_seconds,
        "accountProfileUrl": settings.account_profile_url,
    }
    return (
        HTML_SHELL.replace("__AUTH_FORM__", forms[resolved_page])
        .replace("__APP_CONFIG_JSON__", json.dumps(app_config, ensure_ascii=False))
        .replace("__ASSET_VERSION__", "20260705-record-visuals-1")
    )


HTML = render_html("login")
