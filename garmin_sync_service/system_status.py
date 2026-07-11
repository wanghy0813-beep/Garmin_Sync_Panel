from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Settings
from .version import version_info


STATUS_NODE_DEFINITIONS = [
    {
        "id": "web_service",
        "label": "网页服务",
        "group": "基础服务",
        "direction": "服务",
        "componentCount": 1,
    },
    {
        "id": "scheduler",
        "label": "每日调度",
        "group": "基础服务",
        "direction": "计划",
        "componentCount": 1,
    },
    {
        "id": "garmin_activity_down",
        "label": "Garmin 运动下行",
        "group": "同步链路",
        "direction": "下行",
        "componentCount": 2,
    },
    {
        "id": "garmin_health_down",
        "label": "Garmin 健康下行",
        "group": "同步链路",
        "direction": "下行",
        "componentCount": 1,
    },
    {
        "id": "garmin_export",
        "label": "Garmin 数据刷新",
        "group": "同步链路",
        "direction": "刷新",
        "componentCount": 1,
    },
    {
        "id": "xiaomi_weight_up",
        "label": "小米体脂上行 Garmin",
        "group": "同步链路",
        "direction": "上行",
        "componentCount": 1,
    },
    {
        "id": "mail_delivery",
        "label": "邮件发送",
        "group": "通知分析",
        "direction": "发送",
        "componentCount": 1,
    },
    {
        "id": "ai_analysis",
        "label": "AI 分析",
        "group": "通知分析",
        "direction": "分析",
        "componentCount": 1,
    },
    {
        "id": "data_reports",
        "label": "数据缓存与报告",
        "group": "数据资产",
        "direction": "生成",
        "componentCount": 2,
    },
]

STATUS_NODE_IDS = {item["id"] for item in STATUS_NODE_DEFINITIONS}

STATUS_LEGEND = {
    "ok": {"label": "正常", "tone": "green"},
    "warn": {"label": "注意", "tone": "yellow"},
    "failed": {"label": "异常", "tone": "red"},
    "running": {"label": "运行中", "tone": "blue"},
    "unknown": {"label": "未记录", "tone": "muted"},
}

SYNC_STEP_NODES = {
    "activity_init": ("garmin_activity_down", "初始化运动数据"),
    "activity_sync": ("garmin_activity_down", "同步 Garmin 运动"),
    "health_sync": ("garmin_health_down", "同步 Garmin 健康"),
    "activity_export": ("garmin_export", "刷新网页数据"),
    "weight_sync": ("xiaomi_weight_up", "同步小米体脂到 Garmin"),
}

STATUS_ORDER = {"unknown": 0, "ok": 1, "running": 2, "warn": 3, "failed": 4}
ACCOUNT_STATUS_MAP = {
    "ok": "operational",
    "running": "operational",
    "warn": "degraded",
    "failed": "outage",
    "unknown": "unknown",
}
ACCOUNT_COMPONENTS = [
    {
        "nodeId": "web_service",
        "name": "web",
        "label": "Web 可响应",
    },
    {
        "nodeId": "scheduler",
        "name": "scheduler",
        "label": "每日调度",
    },
    {
        "nodeId": "garmin_activity_down",
        "name": "activity-sync",
        "label": "运动同步",
    },
    {
        "nodeId": "garmin_health_down",
        "name": "health-sync",
        "label": "健康同步",
    },
    {
        "nodeId": "xiaomi_weight_up",
        "name": "weight-sync",
        "label": "体脂同步",
    },
    {
        "nodeId": "mail_delivery",
        "name": "mail",
        "label": "邮件发送",
    },
    {
        "nodeId": "ai_analysis",
        "name": "ai-analysis",
        "label": "AI 分析",
    },
    {
        "nodeId": "data_reports",
        "name": "reports",
        "label": "数据报告",
    },
]
ACCOUNT_STATUS_ORDER = {"operational": 0, "maintenance": 0, "unknown": 0, "degraded": 2, "outage": 3}


def _bytes_from_kb(value: str) -> int:
    try:
        return int(value.split()[0]) * 1024
    except Exception:
        return 0


def _memory_status() -> dict[str, Any]:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, value = line.split(":", 1)
            values[key] = _bytes_from_kb(value)
    except Exception:
        return {}
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", 0)
    used = max(total - available, 0)
    return {
        "totalBytes": total,
        "availableBytes": available,
        "usedBytes": used,
        "usedPct": round(used / total * 100, 1) if total else 0,
    }


def _disk_status(path: Path) -> dict[str, Any]:
    try:
        stat = os.statvfs(str(path))
    except Exception:
        return {"path": str(path)}
    total = stat.f_frsize * stat.f_blocks
    free = stat.f_frsize * stat.f_bavail
    used = max(total - free, 0)
    return {
        "path": str(path),
        "totalBytes": total,
        "freeBytes": free,
        "usedBytes": used,
        "usedPct": round(used / total * 100, 1) if total else 0,
    }


def _process_status() -> dict[str, Any]:
    rss = 0
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                rss = _bytes_from_kb(line.split(":", 1)[1])
                break
    except Exception:
        pass
    return {"pid": os.getpid(), "rssBytes": rss}


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.exists() and path.is_file() else 0
    except Exception:
        return 0


def _dir_size(path: Path) -> int:
    if not path.exists() or not path.is_dir():
        return 0
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                total += item.stat().st_size
    except Exception:
        return total
    return total


def _data_status(settings: Settings) -> dict[str, Any]:
    reports = [
        path
        for path in settings.reports_dir.glob("garmin-daily-*")
        if path.is_dir() or path.suffix == ".zip"
    ] if settings.reports_dir.exists() else []
    reports.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    history_path = _history_path(settings)
    return {
        "activityDbExists": settings.activity_db_path.exists(),
        "activityDbBytes": _file_size(settings.activity_db_path),
        "weightDataExists": settings.weight_data_path.exists(),
        "weightDataBytes": _file_size(settings.weight_data_path),
        "runtimeBytes": _dir_size(settings.runtime_dir),
        "reportsBytes": _dir_size(settings.reports_dir),
        "logsBytes": _dir_size(settings.logs_dir),
        "reportsCount": len(reports),
        "latestReport": reports[0].name if reports else "",
        "aiCacheBytes": _file_size(settings.ai_analysis_path),
        "aiContext": _ai_context_status(settings),
        "serviceHistoryBytes": _file_size(history_path),
    }


def _ai_context_status(settings: Settings) -> dict[str, Any]:
    if not settings.ai_analysis_path.exists():
        return {"available": False}
    try:
        payload = json.loads(settings.ai_analysis_path.read_text(encoding="utf-8"))
    except Exception:
        return {"available": False, "message": "AI 缓存不可读"}
    usage = payload.get("contextUsage") if isinstance(payload.get("contextUsage"), dict) else {}
    advice = payload.get("activityPerformanceAdvice") if isinstance(payload.get("activityPerformanceAdvice"), dict) else {}
    provider_usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return {
        "available": bool(usage),
        "generatedAt": payload.get("generatedAt") or "",
        "scope": usage.get("scope") or "",
        "inputChars": usage.get("inputChars") or 0,
        "estimatedInputTokens": usage.get("estimatedInputTokens") or 0,
        "maxCompletionTokens": usage.get("maxCompletionTokens") or 0,
        "recentActivities": usage.get("recentActivities") or 0,
        "longRangeActivityDays": usage.get("longRangeActivityDays") or 0,
        "longRangeHealthDays": usage.get("longRangeHealthDays") or 0,
        "activityAdviceCount": len(advice),
        "providerPromptTokens": provider_usage.get("prompt_tokens") or provider_usage.get("promptTokens"),
        "providerCompletionTokens": provider_usage.get("completion_tokens") or provider_usage.get("completionTokens"),
    }


def _uptime_seconds() -> float:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except Exception:
        return 0


def _checked_at() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _history_path(settings: Settings) -> Path:
    return settings.runtime_dir / "service_status_history.json"


def _node_history_path(settings: Settings) -> Path:
    return settings.runtime_dir / "status_node_history.json"


def _ui_usage_path(settings: Settings) -> Path:
    return settings.runtime_dir / "ui_usage.json"


def _read_history(settings: Settings) -> list[dict[str, Any]]:
    path = _history_path(settings)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _write_history(settings: Settings, rows: list[dict[str, Any]]) -> None:
    path = _history_path(settings)
    path.write_text(json.dumps(rows[-288:], ensure_ascii=False, indent=2), encoding="utf-8")


def _read_node_history(settings: Settings) -> list[dict[str, Any]]:
    path = _node_history_path(settings)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _write_node_history(settings: Settings, rows: list[dict[str, Any]]) -> None:
    cutoff = date.today() - timedelta(days=90)
    kept = []
    for row in rows:
        occurred = _parse_dt(row.get("occurredAt"))
        if occurred and occurred.date() < cutoff:
            continue
        kept.append(row)
    _node_history_path(settings).write_text(json.dumps(kept[-1600:], ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _duration_seconds(started_at: Any, finished_at: Any) -> int | None:
    started = _parse_dt(started_at)
    finished = _parse_dt(finished_at)
    if not started or not finished:
        return None
    return max(0, int((finished - started).total_seconds()))


def _safe_detail_value(value: Any) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, str):
        return value[:180]
    return str(value)[:180]


def _safe_details(details: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(details, dict):
        return {}
    safe: dict[str, Any] = {}
    for key, value in details.items():
        if key.lower() in {"to", "lastto", "phone", "email", "command", "stdout_tail", "stderr_tail"}:
            continue
        safe[str(key)[:48]] = _safe_detail_value(value)
    return safe


def record_node_event(
    settings: Settings,
    node_id: str,
    status: str,
    message: str = "",
    *,
    occurred_at: str | None = None,
    duration_sec: int | float | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if node_id not in STATUS_NODE_IDS:
        return None
    safe_status = status if status in STATUS_LEGEND else "unknown"
    event = {
        "nodeId": node_id,
        "status": safe_status,
        "message": str(message or STATUS_LEGEND[safe_status]["label"])[:240],
        "occurredAt": occurred_at or datetime.now().isoformat(timespec="seconds"),
        "durationSec": int(duration_sec) if duration_sec is not None else None,
        "details": _safe_details(details),
    }
    rows = _read_node_history(settings)
    rows.append(event)
    _write_node_history(settings, rows)
    return event


def record_sync_result(settings: Settings, payload: dict[str, Any]) -> None:
    results = payload.get("results") if isinstance(payload.get("results"), list) else []
    if not results and payload.get("ok") is False:
        record_node_event(
            settings,
            "garmin_activity_down",
            "failed",
            str(payload.get("error") or "同步任务失败"),
            occurred_at=str(payload.get("finishedAt") or datetime.now().isoformat(timespec="seconds")),
        )
        return
    for item in results:
        if not isinstance(item, dict):
            continue
        node = SYNC_STEP_NODES.get(str(item.get("name") or ""))
        if not node:
            continue
        node_id, label = node
        ok = item.get("returncode") == 0
        record_node_event(
            settings,
            node_id,
            "ok" if ok else "failed",
            f"{label}{'完成' if ok else '失败'}",
            occurred_at=str(item.get("finished_at") or payload.get("finishedAt") or datetime.now().isoformat(timespec="seconds")),
            duration_sec=_duration_seconds(item.get("started_at"), item.get("finished_at")),
            details={"step": item.get("name"), "returncode": item.get("returncode")},
        )


def record_ai_status(settings: Settings, analysis: dict[str, Any] | None) -> None:
    analysis = analysis or {}
    ok = analysis.get("ok") is True
    configured = analysis.get("configured") is not False
    status = "ok" if ok else "warn" if not configured or analysis.get("skipped") else "failed"
    message = (
        "AI 分析完成"
        if ok
        else str(analysis.get("message") or analysis.get("reason") or "AI 分析未完成")
    )
    record_node_event(
        settings,
        "ai_analysis",
        status,
        message,
        occurred_at=str(analysis.get("generatedAt") or datetime.now().isoformat(timespec="seconds")),
        details={
            "provider": analysis.get("provider"),
            "model": analysis.get("model"),
            "skipped": bool(analysis.get("skipped")),
        },
    )


def record_mail_status(settings: Settings, mail: dict[str, Any] | None) -> None:
    mail = mail or {}
    status = "ok" if mail.get("ok") is True else "warn" if mail.get("skipped") else "failed"
    message = (
        "邮件发送完成"
        if mail.get("ok") is True
        else str(mail.get("reason") or mail.get("message") or "邮件发送未完成")
    )
    record_node_event(
        settings,
        "mail_delivery",
        status,
        message,
        occurred_at=str(mail.get("sentAt") or datetime.now().isoformat(timespec="seconds")),
        details={
            "provider": mail.get("provider"),
            "attachmentCount": len(mail.get("attachments") or []),
            "totalBytes": mail.get("totalBytes"),
        },
    )


def record_report_status(settings: Settings, report: dict[str, Any] | None) -> None:
    report = report or {}
    ok = report.get("ok") is True
    record_node_event(
        settings,
        "data_reports",
        "ok" if ok else "failed",
        "报告生成完成" if ok else str(report.get("reason") or "报告生成失败"),
        occurred_at=str(report.get("createdAt") or datetime.now().isoformat(timespec="seconds")),
        details={
            "name": report.get("name"),
            "fileCount": report.get("fileCount"),
            "attachmentCount": report.get("attachmentCount"),
            "size": report.get("size"),
        },
    )


def record_scheduler_status(settings: Settings, state: dict[str, Any] | None) -> None:
    state = state or {}
    if state.get("lastErrorAt"):
        record_node_event(
            settings,
            "scheduler",
            "failed",
            str(state.get("lastError") or "每日调度失败"),
            occurred_at=str(state.get("lastErrorAt")),
        )
        return
    if state.get("lastRunAt"):
        record_node_event(
            settings,
            "scheduler",
            "ok" if state.get("syncOk") is not False else "warn",
            "每日调度完成" if state.get("syncOk") is not False else "每日调度完成，同步有异常",
            occurred_at=str(state.get("lastRunAt")),
            details={"lastRunDate": state.get("lastRunDate")},
        )


def _read_ui_usage(settings: Settings) -> dict[str, Any]:
    path = _ui_usage_path(settings)
    if not path.exists():
        return {"events": {}, "updatedAt": ""}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"events": {}, "updatedAt": ""}
    return data if isinstance(data, dict) else {"events": {}, "updatedAt": ""}


def _write_ui_usage(settings: Settings, data: dict[str, Any]) -> None:
    _ui_usage_path(settings).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def record_ui_event(settings: Settings, name: str, context: str = "") -> dict[str, Any]:
    safe_name = "".join(ch for ch in str(name or "") if ch.isalnum() or ch in "._:-")[:80]
    safe_context = str(context or "")[:120]
    if not safe_name:
        return ui_usage_payload(settings)
    now = datetime.now().isoformat(timespec="seconds")
    data = _read_ui_usage(settings)
    events = data.setdefault("events", {})
    item = events.setdefault(safe_name, {"count": 0, "lastAt": "", "contexts": {}})
    item["count"] = int(item.get("count") or 0) + 1
    item["lastAt"] = now
    if safe_context:
        contexts = item.setdefault("contexts", {})
        contexts[safe_context] = int(contexts.get(safe_context) or 0) + 1
    data["updatedAt"] = now
    _write_ui_usage(settings, data)
    return ui_usage_payload(settings)


def ui_usage_payload(settings: Settings, *, limit: int = 8) -> dict[str, Any]:
    data = _read_ui_usage(settings)
    events = data.get("events") if isinstance(data.get("events"), dict) else {}
    rows = []
    for name, item in events.items():
        if not isinstance(item, dict):
            continue
        contexts = item.get("contexts") if isinstance(item.get("contexts"), dict) else {}
        top_context = ""
        if contexts:
            top_context = max(contexts.items(), key=lambda pair: int(pair[1] or 0))[0]
        rows.append({
            "name": name,
            "count": int(item.get("count") or 0),
            "lastAt": item.get("lastAt") or "",
            "topContext": top_context,
        })
    rows.sort(key=lambda row: (row["count"], row["lastAt"]), reverse=True)
    return {
        "updatedAt": data.get("updatedAt") or "",
        "top": rows[:limit],
        "totalEvents": sum(row["count"] for row in rows),
    }


def record_service_status(settings: Settings, *, ok: bool = True, message: str = "ok") -> None:
    now = datetime.now()
    history = _read_history(settings)
    if history:
        try:
            last = datetime.fromisoformat(str(history[-1].get("checkedAt")))
            if now - last < timedelta(minutes=5) and history[-1].get("ok") == ok:
                return
        except Exception:
            pass
    history.append({
        "checkedAt": now.isoformat(timespec="seconds"),
        "ok": bool(ok),
        "message": message,
    })
    _write_history(settings, history)
    record_node_event(
        settings,
        "web_service",
        "ok" if ok else "failed",
        message,
        occurred_at=now.isoformat(timespec="seconds"),
    )


def _read_json(path: Path, fallback: Any) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def _latest_report_event(settings: Settings) -> dict[str, Any] | None:
    if not settings.reports_dir.exists():
        return None
    reports = [
        path
        for path in settings.reports_dir.glob("garmin-daily-*")
        if path.is_dir() or path.suffix == ".zip"
    ]
    if not reports:
        return None
    reports.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    latest = reports[0]
    try:
        occurred = datetime.fromtimestamp(latest.stat().st_mtime).isoformat(timespec="seconds")
    except Exception:
        occurred = datetime.now().isoformat(timespec="seconds")
    return {
        "nodeId": "data_reports",
        "status": "ok",
        "message": "发现最近报告",
        "occurredAt": occurred,
        "durationSec": None,
        "details": {"name": latest.name},
    }


def _events_from_last_run(settings: Settings) -> list[dict[str, Any]]:
    payload = _read_json(settings.last_run_path, {})
    if not isinstance(payload, dict):
        return []
    events: list[dict[str, Any]] = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        node = SYNC_STEP_NODES.get(str(item.get("name") or ""))
        if not node:
            continue
        node_id, label = node
        ok = item.get("returncode") == 0
        events.append({
            "nodeId": node_id,
            "status": "ok" if ok else "failed",
            "message": f"{label}{'完成' if ok else '失败'}",
            "occurredAt": str(item.get("finished_at") or payload.get("finishedAt") or ""),
            "durationSec": _duration_seconds(item.get("started_at"), item.get("finished_at")),
            "details": {"step": item.get("name"), "returncode": item.get("returncode")},
        })
    return events


def _events_from_runtime(settings: Settings, service_history: list[dict[str, Any]], sync_status: dict[str, Any] | None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in service_history:
        events.append({
            "nodeId": "web_service",
            "status": "ok" if item.get("ok") is True else "failed",
            "message": str(item.get("message") or ""),
            "occurredAt": str(item.get("checkedAt") or ""),
            "durationSec": None,
            "details": {},
        })
    events.extend(_events_from_last_run(settings))
    if sync_status and sync_status.get("running"):
        current_step = str(sync_status.get("currentStep") or "")
        node = SYNC_STEP_NODES.get(current_step)
        if node:
            events.append({
                "nodeId": node[0],
                "status": "running",
                "message": str(sync_status.get("currentStepLabel") or "同步运行中"),
                "occurredAt": str(sync_status.get("updatedAt") or datetime.now().isoformat(timespec="seconds")),
                "durationSec": None,
                "details": {"step": current_step},
            })
    mail = _read_json(settings.mail_status_path, {})
    if isinstance(mail, dict) and mail.get("lastSentAt"):
        events.append({
            "nodeId": "mail_delivery",
            "status": "ok",
            "message": "最近邮件发送完成",
            "occurredAt": str(mail.get("lastSentAt")),
            "durationSec": None,
            "details": {
                "provider": mail.get("lastProvider"),
                "attachmentCount": len(mail.get("lastAttachments") or []),
                "totalBytes": mail.get("lastTotalBytes"),
            },
        })
    ai = _read_json(settings.ai_analysis_path, {})
    if isinstance(ai, dict) and ai.get("generatedAt"):
        events.append({
            "nodeId": "ai_analysis",
            "status": "ok" if ai.get("ok") is True else "failed",
            "message": "最近 AI 分析完成" if ai.get("ok") is True else str(ai.get("message") or "最近 AI 分析失败"),
            "occurredAt": str(ai.get("generatedAt")),
            "durationSec": None,
            "details": {"provider": ai.get("provider"), "model": ai.get("model")},
        })
    scheduler = _read_json(settings.runtime_dir / "scheduler_state.json", {})
    if isinstance(scheduler, dict):
        if scheduler.get("lastRunAt"):
            events.append({
                "nodeId": "scheduler",
                "status": "ok" if scheduler.get("syncOk") is not False else "warn",
                "message": "每日调度完成" if scheduler.get("syncOk") is not False else "每日调度完成，同步有异常",
                "occurredAt": str(scheduler.get("lastRunAt")),
                "durationSec": None,
                "details": {"lastRunDate": scheduler.get("lastRunDate")},
            })
        if scheduler.get("lastErrorAt"):
            events.append({
                "nodeId": "scheduler",
                "status": "failed",
                "message": str(scheduler.get("lastError") or "每日调度失败"),
                "occurredAt": str(scheduler.get("lastErrorAt")),
                "durationSec": None,
                "details": {},
            })
        if isinstance(scheduler.get("ai"), dict) and scheduler["ai"].get("generatedAt"):
            item = scheduler["ai"]
            events.append({
                "nodeId": "ai_analysis",
                "status": "ok" if item.get("ok") is True else "failed",
                "message": "调度 AI 分析完成" if item.get("ok") is True else str(item.get("message") or "调度 AI 分析失败"),
                "occurredAt": str(item.get("generatedAt")),
                "durationSec": None,
                "details": {"model": item.get("model")},
            })
        if isinstance(scheduler.get("mail"), dict) and scheduler["mail"]:
            item = scheduler["mail"]
            events.append({
                "nodeId": "mail_delivery",
                "status": "ok" if item.get("ok") is True else "warn" if item.get("skipped") else "failed",
                "message": "调度邮件发送完成" if item.get("ok") is True else str(item.get("reason") or "调度邮件未完成"),
                "occurredAt": str(item.get("sentAt") or scheduler.get("lastRunAt") or ""),
                "durationSec": None,
                "details": {"attachmentCount": len(item.get("attachments") or []), "totalBytes": item.get("totalBytes")},
            })
    latest_report = _latest_report_event(settings)
    if latest_report:
        events.append(latest_report)
    return events


def _event_day(event: dict[str, Any]) -> str:
    occurred = _parse_dt(event.get("occurredAt"))
    return occurred.date().isoformat() if occurred else ""


def _aggregate_cell(day: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    if not events:
        return {
            "date": day,
            "status": "unknown",
            "message": "未记录",
            "durationSec": None,
            "details": {},
        }
    events = sorted(events, key=lambda item: str(item.get("occurredAt") or ""))
    worst = max(events, key=lambda item: STATUS_ORDER.get(str(item.get("status") or "unknown"), 0))
    duration_values = [int(item.get("durationSec") or 0) for item in events if item.get("durationSec") is not None]
    failed_count = len([item for item in events if item.get("status") == "failed"])
    warn_count = len([item for item in events if item.get("status") == "warn"])
    ok_count = len([item for item in events if item.get("status") == "ok"])
    worst_message = str(worst.get("message") or "")
    failed_events = [item for item in events if item.get("status") == "failed"]
    last_ok = next((item for item in reversed(events) if item.get("status") == "ok"), None)
    recovered = bool(failed_events and last_ok and str(last_ok.get("occurredAt") or "") > str(failed_events[-1].get("occurredAt") or ""))
    cell_status = "warn" if recovered else str(worst.get("status") or "unknown")
    cell_message = (
        "当日重试后成功"
        if recovered
        else worst_message or STATUS_LEGEND[str(worst.get("status") or "unknown")]["label"]
    )
    return {
        "date": day,
        "status": cell_status,
        "message": cell_message,
        "durationSec": sum(duration_values) if duration_values else None,
        "details": {
            "events": len(events),
            "正常事件": ok_count,
            "注意事件": warn_count,
            "异常事件": failed_count,
            "当天恢复": recovered,
            "latestAt": events[-1].get("occurredAt") or "",
            "最后事件": events[-1].get("message") or "",
            "主要异常": failed_events[-1].get("message") if failed_events else "",
            **_safe_details(worst.get("details") if isinstance(worst.get("details"), dict) else {}),
        },
    }


def status_board_payload(
    settings: Settings,
    *,
    days: int = 60,
    sync_status: dict[str, Any] | None = None,
    service_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    safe_days = max(7, min(90, int(days or 60)))
    end = date.today()
    start = end - timedelta(days=safe_days - 1)
    day_keys = [(start + timedelta(days=i)).isoformat() for i in range(safe_days)]
    service_history = service_history if service_history is not None else _read_history(settings)
    events = _read_node_history(settings) + _events_from_runtime(settings, service_history, sync_status)
    by_node_day: dict[tuple[str, str], list[dict[str, Any]]] = {}
    latest_by_node: dict[str, dict[str, Any]] = {}
    for event in events:
        node_id = str(event.get("nodeId") or "")
        if node_id not in STATUS_NODE_IDS:
            continue
        day = _event_day(event)
        if day:
            if start.isoformat() <= day <= end.isoformat():
                by_node_day.setdefault((node_id, day), []).append(event)
            latest = latest_by_node.get(node_id)
            if not latest or str(event.get("occurredAt") or "") > str(latest.get("occurredAt") or ""):
                latest_by_node[node_id] = event
    nodes = []
    for definition in STATUS_NODE_DEFINITIONS:
        node_id = definition["id"]
        cells = [_aggregate_cell(day, by_node_day.get((node_id, day), [])) for day in day_keys]
        known = [cell for cell in cells if cell["status"] != "unknown"]
        ok_count = len([cell for cell in known if cell["status"] == "ok"])
        uptime = round((ok_count / len(known)) * 100, 2) if known else 0.0
        latest = latest_by_node.get(node_id) or {}
        nodes.append({
            **definition,
            "currentStatus": latest.get("status") or (known[-1]["status"] if known else "unknown"),
            "lastEventAt": latest.get("occurredAt") or (known[-1]["details"].get("latestAt") if known else ""),
            "lastMessage": latest.get("message") or (known[-1]["message"] if known else "未记录"),
            "uptimePct": uptime,
            "knownDays": len(known),
            "cells": cells,
        })
    return {
        "range": {
            "days": safe_days,
            "grain": "day",
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
        },
        "legend": STATUS_LEGEND,
        "nodes": nodes,
    }


def system_status_payload(settings: Settings, *, sync_status: dict[str, Any] | None = None) -> dict[str, Any]:
    history = _read_history(settings)
    recent = history[-24:]
    failures = [row for row in recent if row.get("ok") is not True]
    return {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "memory": _memory_status(),
        "disk": _disk_status(settings.root_dir),
        "runtimeDisk": _disk_status(settings.runtime_dir),
        "process": _process_status(),
        "data": _data_status(settings),
        "uptimeSeconds": _uptime_seconds(),
        "history": recent,
        "recentOk": not failures,
        "recentFailures": len(failures),
        "uiUsage": ui_usage_payload(settings),
        "statusBoard": status_board_payload(settings, sync_status=sync_status, service_history=history),
        "version": version_info(settings),
    }


def _account_status_from_node(status: str) -> str:
    return ACCOUNT_STATUS_MAP.get(str(status or "unknown"), "unknown")


def _worst_account_status(statuses: list[str]) -> str:
    if not statuses:
        return "unknown"
    return max(statuses, key=lambda item: ACCOUNT_STATUS_ORDER.get(item, 1))


def _latest_success_at(node: dict[str, Any]) -> str | None:
    cells = node.get("cells") if isinstance(node.get("cells"), list) else []
    for cell in reversed(cells):
        if cell.get("status") == "ok":
            details = cell.get("details") if isinstance(cell.get("details"), dict) else {}
            return str(details.get("latestAt") or cell.get("date") or "") or None
    return None


def _last_job_success_at(nodes: dict[str, dict[str, Any]]) -> str | None:
    candidates = []
    for node_id in ["scheduler", "garmin_activity_down", "garmin_health_down", "xiaomi_weight_up", "data_reports"]:
        value = _latest_success_at(nodes.get(node_id) or {})
        if value:
            candidates.append(value)
    return max(candidates) if candidates else None


def _component_latency_ms(node: dict[str, Any]) -> int | None:
    if node.get("id") != "web_service":
        return None
    cells = node.get("cells") if isinstance(node.get("cells"), list) else []
    for cell in reversed(cells):
        duration = cell.get("durationSec")
        if duration is not None:
            return int(float(duration) * 1000)
    return None


def account_status_payload(settings: Settings, *, sync_status: dict[str, Any] | None = None) -> dict[str, Any]:
    board = status_board_payload(settings, sync_status=sync_status, service_history=_read_history(settings))
    nodes_by_id = {
        str(node.get("id") or ""): node
        for node in board.get("nodes", [])
        if isinstance(node, dict)
    }
    components = []
    statuses = ["operational"]
    for definition in ACCOUNT_COMPONENTS:
        node = nodes_by_id.get(definition["nodeId"]) or {}
        status = _account_status_from_node(str(node.get("currentStatus") or "unknown"))
        statuses.append(status)
        component = {
            "name": definition["name"],
            "status": status,
            "label": str(node.get("lastMessage") or definition["label"])[:120],
        }
        latency_ms = _component_latency_ms(node)
        if latency_ms is not None:
            component["latencyMs"] = latency_ms
        last_success_at = _latest_success_at(node)
        if last_success_at:
            component["lastSuccessAt"] = last_success_at
        components.append(component)

    if sync_status and sync_status.get("running"):
        statuses.append("degraded")
        components.append({
            "name": "worker",
            "status": "degraded",
            "label": str(sync_status.get("currentStepLabel") or "同步任务运行中")[:120],
        })

    status = _worst_account_status(statuses)
    latest_success_at = _last_job_success_at(nodes_by_id)
    metrics = {
        "uptimeSeconds": int(_uptime_seconds()),
        "queuedJobs": 1 if sync_status and sync_status.get("running") else 0,
    }
    if latest_success_at:
        metrics["lastJobSuccessAt"] = latest_success_at

    return {
        "ok": status in {"operational", "maintenance"},
        "status": status,
        "service": "garmin-sync",
        "version": version_info(settings)["version"],
        "checkedAt": _checked_at(),
        "components": components,
        "metrics": metrics,
    }
