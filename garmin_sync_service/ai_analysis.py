from __future__ import annotations

import json
import hashlib
import sqlite3
from datetime import datetime, timedelta
from typing import Any

import httpx

from .config import Settings
from .one_time_prompt import load_one_time_prompt, mark_one_time_prompt_used
from .preferences import load_personal_profile
from .location_context import activity_location_hint


def latest_ai_analysis(settings: Settings) -> dict[str, Any]:
    if not settings.ai_analysis_path.exists():
        return {"configured": bool(settings.mimo_api_key), "ok": None, "content": ""}
    try:
        payload = json.loads(settings.ai_analysis_path.read_text(encoding="utf-8"))
    except Exception:
        return {"configured": bool(settings.mimo_api_key), "ok": False, "content": "", "message": "AI 分析缓存不可读"}
    payload["configured"] = bool(settings.mimo_api_key)
    payload["stale"] = _is_stale(settings, payload.get("generatedAt"))
    payload["sections"] = _content_sections(payload.get("content", ""), payload.get("sections"))
    payload["cards"] = _content_cards(payload.get("content", ""), payload.get("cards"))
    payload["calendarCards"] = _content_calendar_cards(payload.get("content", ""), payload.get("calendarCards"))
    payload["heartRateThresholds"] = _content_heart_rate_thresholds(payload.get("content", ""), payload.get("heartRateThresholds"))
    payload["activityPerformanceAdvice"] = _content_activity_performance_advice(
        payload.get("content", ""),
        payload.get("activityPerformanceAdvice"),
    )
    return payload


def activity_performance_advice_if_needed(
    settings: Settings,
    activity: dict[str, Any],
    performance: dict[str, Any],
    *,
    force: bool = False,
) -> dict[str, Any]:
    compact_payload = _activity_advice_input(settings, activity, performance)
    fingerprint = _fingerprint(compact_payload)
    cache_path = _activity_advice_cache_path(settings, str(activity.get("activity_id") or ""), fingerprint)
    if not force and cache_path.exists():
        cached = _read_activity_advice_cache(cache_path)
        if cached:
            return {**cached, "cached": True}
    result = _generate_activity_performance_advice(settings, compact_payload, fingerprint)
    if result.get("ok") is True:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            cache_path.chmod(0o600)
        except OSError:
            pass
    return result


def _activity_advice_cache_path(settings: Settings, activity_id: str, fingerprint: str):
    safe_id = "".join(ch for ch in activity_id if ch.isalnum() or ch in {"-", "_"})[:80] or "activity"
    return settings.runtime_dir / "activity_ai_advice" / f"{safe_id}-{fingerprint[:16]}.json"


def _read_activity_advice_cache(path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) and payload.get("ok") is True else {}


def _activity_advice_input(settings: Settings, activity: dict[str, Any], performance: dict[str, Any]) -> dict[str, Any]:
    derived = activity.get("derived") or {}
    return {
        "schemaVersion": "activity-performance-advice-v1",
        "personalProfile": load_personal_profile(settings),
        "heartRateThresholdContext": _compact_hr_context(_heart_rate_threshold_context(settings)),
        "recentComparableActivities": _recent_comparable_activities(settings, activity),
        "activity": {
            "sportType": activity.get("sport_type") or activity.get("sportType"),
            "name": activity.get("name"),
            "locationContext": activity_location_hint(activity, settings),
            "startTime": activity.get("start_time") or activity.get("startTime"),
            "distanceKm": derived.get("distanceKm"),
            "durationMin": derived.get("durationMin"),
            "paceSecPerKm": derived.get("paceSecPerKm"),
            "avgHr": activity.get("avg_hr") or activity.get("avgHr"),
            "maxHr": activity.get("max_hr") or activity.get("maxHr"),
            "avgCadence": activity.get("avg_cadence") or activity.get("avgCadence"),
            "calories": activity.get("calories"),
            "elevationGainM": derived.get("elevationGainM") or activity.get("elevation_gain_m"),
        },
        "performanceAnalysis": {
            "source": performance.get("source"),
            "summary": performance.get("summary"),
            "metrics": performance.get("metrics"),
            "intensityDistribution": performance.get("intensityDistribution"),
            "splitQuality": performance.get("splitQuality"),
            "chartRows": (performance.get("chartRows") or [])[:40],
            "localNotes": performance.get("notes"),
        },
    }


def _generate_activity_performance_advice(settings: Settings, compact_payload: dict[str, Any], fingerprint: str) -> dict[str, Any]:
    if not settings.mimo_api_key:
        return {
            "configured": False,
            "ok": False,
            "source": "local_fallback",
            "message": "MIMO_API_KEY is not configured",
            "inputFingerprint": fingerprint,
            "generatedAt": datetime.now().isoformat(timespec="seconds"),
        }
    body = {
        "model": settings.mimo_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是严谨的跑步和耐力训练分析助手。只基于用户提供的结构化运动数据分析，"
                    "不要输出医疗诊断，不要编造没有提供的传感器数据。输出中文 JSON。"
                ),
            },
            {
                "role": "user",
                "content": (
                    "请为这一次运动生成更个性化的专业分析提示。只输出 JSON 对象，不要 Markdown，不要代码块。"
                    "JSON schema：{\"title\":\"一句短标题\","
                    "\"focus\":\"本次训练重点，例如配速控制/阈值刺激/恢复跑\","
                    "\"risk\":\"低|中|高\","
                    "\"notes\":[\"3-5 条具体、非重复、可执行建议，每条 10-34 个中文\"],"
                    "\"nextWorkout\":\"一句下一次训练建议\","
                    "\"metricNotes\":{\"训练负荷\":\"最多 22 个中文\","
                    "\"配速稳定性\":\"最多 22 个中文\","
                    "\"心率漂移\":\"最多 22 个中文\","
                    "\"最快/最慢公里\":\"最多 22 个中文\"},"
                    "\"dataConfidence\":\"low|medium|high\"}。"
                    "notes 必须结合配速稳定性、心率漂移、强度分布、前后半程、个人背景判断，"
                    "recentComparableActivities 只用于判断这次相对近期是否偏快、偏累或偏稳；"
                    "heartRateThresholdContext 只用于判断强度区间，不要套用年龄公式；"
                    "metricNotes 是指标卡下方短文案，要解释本次数值含义，不要复述指标名。"
                    "不要复述固定模板，不要每次都说同样的泛泛建议。\n\n"
                    + json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":"))
                ),
            },
        ],
        "max_completion_tokens": 700,
        "temperature": 0.55,
        "top_p": 0.9,
        "stream": False,
        "thinking": {"type": "disabled"},
    }
    try:
        response = httpx.post(
            settings.mimo_api_url,
            headers={"api-key": settings.mimo_api_key, "Content-Type": "application/json"},
            json=body,
            timeout=min(settings.request_timeout_seconds, 12),
        )
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            return {
                "configured": True,
                "ok": False,
                "source": "ai_json",
                "message": data.get("error", {}).get("message") or data.get("message") or "MiMo request failed",
                "generatedAt": datetime.now().isoformat(timespec="seconds"),
                "inputFingerprint": fingerprint,
            }
        content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except Exception as exc:
        return {
            "configured": True,
            "ok": False,
            "source": "ai_json",
            "message": f"单次运动 AI 建议失败：{exc}",
            "generatedAt": datetime.now().isoformat(timespec="seconds"),
            "inputFingerprint": fingerprint,
        }
    advice = _sanitize_activity_advice(content)
    if not advice.get("notes"):
        return {
            "configured": True,
            "ok": False,
            "source": "ai_json",
            "message": "单次运动 AI 建议 JSON 不可用",
            "generatedAt": datetime.now().isoformat(timespec="seconds"),
            "inputFingerprint": fingerprint,
        }
    return {
        "configured": True,
        "ok": True,
        "source": "ai_json",
        "provider": "xiaomi-mimo",
        "model": settings.mimo_model,
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "inputFingerprint": fingerprint,
        "title": advice.get("title"),
        "focus": advice.get("focus"),
        "risk": advice.get("risk"),
        "notes": advice.get("notes"),
        "nextWorkout": advice.get("nextWorkout"),
        "metricNotes": advice.get("metricNotes"),
        "dataConfidence": advice.get("dataConfidence"),
        "usage": data.get("usage"),
    }


def _compact_hr_context(context: dict[str, Any]) -> dict[str, Any]:
    if not context:
        return {}
    return {
        "recordScope": context.get("recordScope"),
        "activityCount": context.get("activityCount"),
        "avgHrPercentiles": context.get("avgHrPercentiles"),
        "maxHrPercentiles": context.get("maxHrPercentiles"),
        "lapHeartRate": context.get("lapHeartRate"),
    }


def _recent_comparable_activities(settings: Settings, activity: dict[str, Any]) -> list[dict[str, Any]]:
    if not settings.activity_db_path.exists():
        return []
    sport = str(activity.get("sport_type") or activity.get("sportType") or "").lower()
    activity_id = str(activity.get("activity_id") or activity.get("activityId") or "")
    try:
        conn = sqlite3.connect(str(settings.activity_db_path))
        conn.row_factory = sqlite3.Row
    except Exception:
        return []
    try:
        rows = [dict(row) for row in conn.execute(
            """
            SELECT activity_id, start_time, sport_type, distance_m, duration_s, avg_pace_s_per_km, avg_hr, max_hr, elevation_gain_m
            FROM activities
            WHERE activity_id != ?
            ORDER BY start_time DESC
            LIMIT 40
            """,
            (activity_id,),
        ).fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    comparable = []
    for row in rows:
        row_sport = str(row.get("sport_type") or "").lower()
        if sport and row_sport and sport not in row_sport and row_sport not in sport:
            continue
        distance_km = float(row.get("distance_m") or 0) / 1000.0
        duration_s = float(row.get("duration_s") or 0)
        pace = float(row.get("avg_pace_s_per_km") or 0)
        if not pace and distance_km > 0 and duration_s > 0:
            pace = duration_s / distance_km
        comparable.append({
            "date": str(row.get("start_time") or "")[:10],
            "distanceKm": round(distance_km, 2),
            "durationMin": round(duration_s / 60.0, 1) if duration_s else None,
            "paceSecPerKm": round(pace, 1) if pace else None,
            "avgHr": row.get("avg_hr"),
            "maxHr": row.get("max_hr"),
            "elevationGainM": row.get("elevation_gain_m"),
        })
        if len(comparable) >= 12:
            break
    return comparable


def _is_stale(settings: Settings, generated_at: str | None) -> bool:
    if not generated_at:
        return True
    try:
        dt = datetime.fromisoformat(generated_at)
    except ValueError:
        return True
    return datetime.now() - dt > timedelta(hours=settings.ai_analysis_cache_hours)


def _analysis_input(settings: Settings, payload: dict[str, Any]) -> dict[str, Any]:
    from .reporting import activity_analysis_artifacts

    stats = payload.get("activityStats") or {}
    health = payload.get("healthSummary") or {}
    long_range = payload.get("longRangeContext") or {}
    weight = payload.get("weight") or {}
    activities = payload.get("activities") or []
    latest_activity_artifacts = activity_analysis_artifacts(settings, payload)
    one_time = load_one_time_prompt(settings)
    recent_activities = [
        {
            "activityId": item.get("activity_id") or item.get("activityId"),
            "sportType": item.get("sport_type"),
            "startTime": item.get("start_time"),
            "distanceKm": (item.get("derived") or {}).get("distanceKm"),
            "durationMin": (item.get("derived") or {}).get("durationMin"),
            "paceSecPerKm": (item.get("derived") or {}).get("paceSecPerKm"),
            "avgHr": item.get("avg_hr"),
            "maxHr": item.get("max_hr"),
            "calories": item.get("calories"),
        }
        for item in activities[:8]
    ]
    return {
        "analysisSchemaVersion": "cards-thresholds-v1",
        "generatedAt": payload.get("generatedAt"),
        "personalProfile": load_personal_profile(settings),
        "heartRateThresholdContext": _compact_hr_context(_heart_rate_threshold_context(settings)),
        "oneTimeContext": {
            "prompt": one_time.get("prompt") if one_time.get("active") and not one_time.get("aiUsed") else "",
            "usage": "只用于本次 AI 建议和本次邮件发送，使用后从服务器临时状态删除。",
        },
        "activityStats": {
            "total": stats.get("total"),
            "last7Days": stats.get("last7Days"),
            "last30Days": stats.get("last30Days"),
            "bySport": stats.get("bySport"),
            "dailyDistance": stats.get("dailyDistance"),
        },
        "healthSummary": _compact_summary_dict(health),
        "longRangeContext": {
            "days": long_range.get("days"),
            "startDate": long_range.get("startDate"),
            "endDate": long_range.get("endDate"),
            "summary": _compact_long_range_summary(long_range.get("summary") or {}),
            "activityDaily": _compact_activity_daily((long_range.get("activityDaily") or [])[-45:]),
            "activityWeekly": (long_range.get("activityWeekly") or [])[-16:],
            "activityMonthly": (long_range.get("activityMonthly") or [])[-12:],
            "healthDaily": _compact_health_daily((long_range.get("healthDaily") or [])[-45:]),
            "weight": _compact_weight_series((long_range.get("weight") or [])[-60:]),
            "recentActivities": [
                {
                    "sportType": item.get("sportType"),
                    "startTime": item.get("startTime"),
                    "distanceKm": item.get("distanceKm"),
                    "durationMin": item.get("durationMin"),
                    "paceSecPerKm": item.get("paceSecPerKm"),
                    "avgHr": item.get("avgHr"),
                    "maxHr": item.get("maxHr"),
                    "calories": item.get("calories"),
                }
                for item in (long_range.get("recentActivities") or [])[:40]
            ],
        },
        "weight": {
            "records": weight.get("records"),
            "latest": weight.get("latest"),
            "changeKg": weight.get("changeKg"),
            "bodyScale": {
                "latest": (weight.get("bodyScale") or {}).get("latest"),
                "changes": (weight.get("bodyScale") or {}).get("changes"),
                "analysis": (weight.get("bodyScale") or {}).get("analysis"),
                "series": _compact_weight_series(((weight.get("bodyScale") or {}).get("series") or [])[-60:]),
            },
            "recent": (weight.get("recent") or [])[:8],
        },
        "latestActivity": recent_activities[0] if recent_activities else {},
        "latestActivityAggregateFiles": {
            "records": latest_activity_artifacts.get("records"),
            "mailStrategy": latest_activity_artifacts.get("mailStrategy"),
            "files": latest_activity_artifacts.get("aggregateFiles"),
        },
        "recentActivities": recent_activities,
    }


def _fingerprint(compact_payload: dict[str, Any]) -> str:
    raw = json.dumps(compact_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _estimated_tokens(text: str) -> int:
    # Rough mixed Chinese/English estimate for UI observability, not provider billing.
    return max(1, int(len(str(text or "")) / 1.8))


def _pick_compact(row: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    return {key: row.get(key) for key in keys if row.get(key) not in (None, "", [], {})}


def _compact_activity_daily(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ["date", "label", "distanceKm", "durationMin", "activities", "avgPaceSecPerKm", "avgHr", "calories", "elevationGainM"]
    return [_pick_compact(row, keys) for row in rows if isinstance(row, dict)]


def _compact_health_daily(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = [
        "date",
        "steps",
        "distanceKm",
        "restingHr",
        "avgHr",
        "hrvLastNightAvg",
        "sleepHours",
        "spo2Avg",
        "stressAvg",
        "bodyBattery",
    ]
    return [_pick_compact(row, keys) for row in rows if isinstance(row, dict)]


def _compact_weight_series(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ["date", "Weight", "weightKg", "BodyFat", "bodyFatPct", "MuscleMass", "muscleMassKg", "BMI", "Water", "score"]
    return [_pick_compact(row, keys) for row in rows if isinstance(row, dict)]


def _compact_summary_dict(value: Any, *, depth: int = 0) -> Any:
    if not isinstance(value, dict):
        return value
    blocked = {
        "series",
        "daily",
        "records",
        "rows",
        "items",
        "recent",
        "previousRange",
        "currentRange",
        "comparisonLabel",
        "latestRows",
        "raw",
    }
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key in blocked:
            continue
        if isinstance(item, (str, int, float, bool)) or item is None:
            out[key] = item
        elif isinstance(item, list):
            compact_items = [row for row in item[:6] if isinstance(row, (str, int, float, bool))]
            if compact_items:
                out[key] = compact_items
        elif isinstance(item, dict):
            if key == "trend":
                out[key] = _pick_compact(
                    item,
                    ["direction", "label", "change", "changePct", "firstAvg", "lastAvg", "delta", "unit"],
                )
            elif depth < 2:
                compact = _compact_summary_dict(item, depth=depth + 1)
                if compact:
                    out[key] = compact
    return out


def _compact_long_range_summary(summary: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(summary, dict):
        return {}
    return {
        key: compact
        for key, compact in {
            "startDate": summary.get("startDate"),
            "endDate": summary.get("endDate"),
            "days": summary.get("days"),
            "activity": _compact_summary_dict(summary.get("activity") or {}),
            "health": _compact_summary_dict(summary.get("health") or {}),
            "weight": _compact_summary_dict(summary.get("weight") or {}),
        }.items()
        if compact not in (None, "", [], {})
    }


def _percentile(values: list[float], pct: float) -> float | None:
    clean = sorted(value for value in values if value > 0)
    if not clean:
        return None
    idx = min(len(clean) - 1, max(0, round((len(clean) - 1) * pct)))
    return round(clean[idx], 1)


def _heart_rate_threshold_context(settings: Settings) -> dict[str, Any]:
    if not settings.activity_db_path.exists():
        return {}
    try:
        conn = sqlite3.connect(str(settings.activity_db_path))
        conn.row_factory = sqlite3.Row
    except Exception:
        return {}
    try:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "activities" not in tables:
            return {}
        rows = [dict(row) for row in conn.execute(
            """
            SELECT start_time, sport_type, distance_m, duration_s, avg_hr, max_hr, avg_pace_s_per_km
            FROM activities
            WHERE COALESCE(avg_hr, 0) > 0 OR COALESCE(max_hr, 0) > 0
            ORDER BY start_time ASC
            """
        ).fetchall()]
        run_rows = [row for row in rows if "run" in str(row.get("sport_type") or "").lower()]
        target_rows = run_rows or rows
        avg_values = [float(row.get("avg_hr") or 0) for row in target_rows]
        max_values = [float(row.get("max_hr") or 0) for row in target_rows]
        samples = []
        for row in target_rows[-80:]:
            distance_km = float(row.get("distance_m") or 0) / 1000.0
            duration_s = float(row.get("duration_s") or 0)
            pace = float(row.get("avg_pace_s_per_km") or 0)
            if not pace and distance_km > 0 and duration_s > 0:
                pace = duration_s / distance_km
            samples.append({
                "date": str(row.get("start_time") or "")[:10],
                "sportType": row.get("sport_type"),
                "distanceKm": round(distance_km, 2),
                "paceSecPerKm": round(pace, 1) if pace else None,
                "avgHr": row.get("avg_hr"),
                "maxHr": row.get("max_hr"),
            })
        lap_context: dict[str, Any] = {}
        if "laps" in tables:
            lap_rows = [dict(row) for row in conn.execute(
                """
                SELECT distance_m, duration_s, avg_hr, avg_pace_s_per_km
                FROM laps
                WHERE COALESCE(avg_hr, 0) > 0
                ORDER BY activity_id, lap_index
                LIMIT 2000
                """
            ).fetchall()]
            lap_hr = [float(row.get("avg_hr") or 0) for row in lap_rows]
            lap_context = {
                "count": len(lap_rows),
                "avgHrP50": _percentile(lap_hr, 0.5),
                "avgHrP75": _percentile(lap_hr, 0.75),
                "avgHrP90": _percentile(lap_hr, 0.9),
                "avgHrP95": _percentile(lap_hr, 0.95),
            }
        return {
            "recordScope": "all_running_records" if run_rows else "all_activity_records",
            "activityCount": len(target_rows),
            "avgHrPercentiles": {
                "p50": _percentile(avg_values, 0.5),
                "p70": _percentile(avg_values, 0.7),
                "p80": _percentile(avg_values, 0.8),
                "p90": _percentile(avg_values, 0.9),
                "p95": _percentile(avg_values, 0.95),
            },
            "maxHrPercentiles": {
                "p50": _percentile(max_values, 0.5),
                "p80": _percentile(max_values, 0.8),
                "p90": _percentile(max_values, 0.9),
                "p95": _percentile(max_values, 0.95),
            },
            "lapHeartRate": lap_context,
            "recentSamples": samples,
        }
    except Exception:
        return {}
    finally:
        conn.close()


def generate_ai_analysis_if_needed(
    settings: Settings,
    payload: dict[str, Any],
    *,
    source_finished_at: str = "",
    force: bool = False,
) -> dict[str, Any]:
    compact_payload = _analysis_input(settings, payload)
    fingerprint = _fingerprint(compact_payload)
    cached = latest_ai_analysis(settings)
    if (
        not force
        and cached.get("ok") is True
        and cached.get("inputFingerprint") == fingerprint
        and not cached.get("stale")
    ):
        return {**cached, "skipped": True, "reason": "summary unchanged"}
    return generate_ai_analysis(
        settings,
        payload,
        source_finished_at=source_finished_at,
        input_fingerprint=fingerprint,
    )


def generate_ai_analysis(
    settings: Settings,
    payload: dict[str, Any],
    *,
    source_finished_at: str = "",
    input_fingerprint: str = "",
) -> dict[str, Any]:
    if not settings.mimo_api_key:
        return {"configured": False, "ok": False, "message": "MIMO_API_KEY is not configured", "content": ""}

    compact_payload = _analysis_input(settings, payload)
    input_fingerprint = input_fingerprint or _fingerprint(compact_payload)
    compact_json = json.dumps(compact_payload, ensure_ascii=False, separators=(",", ":"))
    context_usage = {
        "scope": "daily_dashboard_calendar_activity_advice",
        "inputChars": len(compact_json),
        "estimatedInputTokens": _estimated_tokens(compact_json),
        "maxCompletionTokens": 3200,
        "recentActivities": len(compact_payload.get("recentActivities") or []),
        "longRangeActivityDays": len((compact_payload.get("longRangeContext") or {}).get("activityDaily") or []),
        "longRangeHealthDays": len((compact_payload.get("longRangeContext") or {}).get("healthDaily") or []),
    }
    body = {
        "model": settings.mimo_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个私人运动健康数据分析助手。只基于用户提供的摘要数据分析，"
                    "结合 personalProfile 中的长期个人背景和 oneTimeContext 中的一次性状态/训练计划，"
                    "但不要臆造医疗诊断。输出中文，简洁、可执行。"
                ),
            },
            {
                "role": "user",
                "content": (
                    "请分析下面近 14/30 天摘要，并重点结合 longRangeContext 中近 120 天长期数据；"
                    "本次运动分析必须优先读取 latestActivityAggregateFiles.files 中的 "
                    "km_summary.csv、segment_summary.csv、hr_zone_summary.csv、drift_summary.json 内容，"
                    "不要依赖原始 records.csv；"
                    "体脂秤分析要重点关注体重、肌肉量、体脂率三条趋势。"
                    "只输出 JSON 对象，不要 Markdown，不要代码块。JSON schema："
                    "{\"summary\":\"一句总体结论\","
                    "\"cards\":[{\"id\":\"training|recovery|body|next\","
                    "\"title\":\"卡片标题\",\"kicker\":\"短分类\",\"value\":\"核心判断\","
                    "\"note\":\"最多 22 个中文的卡片短句\",\"score\":0,"
                    "\"tone\":\"good|warn|neutral\","
                    "\"intensity\":\"recovery|low|aerobic|tempo|threshold|high\"}],"
                    "\"calendarCards\":[{\"dateOffset\":0,"
                    "\"title\":\"今日建议标题\",\"note\":\"最多 28 个中文的日历卡短句\","
                    "\"tone\":\"good|warn|neutral\","
                    "\"intensity\":\"recovery|low|aerobic|tempo|threshold|high\"}],"
                    "\"heartRateThresholds\":{\"source\":\"基于全量运动记录和心率分布的简短说明\","
                    "\"confidence\":\"low|medium|high\","
                    "\"zones\":[{\"key\":\"recovery|low|aerobic|tempo|threshold|high\","
                    "\"label\":\"中文区间名\",\"minHr\":0,\"maxHr\":999,\"purpose\":\"训练用途\"}],"
                    "\"notes\":\"一句使用注意\"},"
                    "\"activityPerformanceAdvice\":[{\"activityId\":\"recentActivities 中的 activityId\","
                    "\"title\":\"一句短标题\",\"focus\":\"本次训练重点\","
                    "\"risk\":\"低|中|高\","
                    "\"notes\":[\"2-3 条具体、非重复、可执行建议，每条 10-34 个中文\"],"
                    "\"nextWorkout\":\"一句下一次训练建议\","
                    "\"metricNotes\":{\"训练负荷\":\"最多 22 个中文\","
                    "\"配速稳定性\":\"最多 22 个中文\","
                    "\"心率漂移\":\"最多 22 个中文\","
                    "\"最快/最慢公里\":\"最多 22 个中文\"},"
                    "\"dataConfidence\":\"low|medium|high\"}],"
                    "\"sections\":[{\"title\":\"总体状态\","
                    "\"items\":[{\"label\":\"要点名\",\"text\":\"一句具体建议或发现\","
                    "\"tone\":\"good|warn|neutral\"}]}]}。"
                    "cards 是顶部仪表卡专用内容，必须单独为卡片场景写短标题、短值和短句，"
                    "不要复用 sections 里的原句，不要把 sections 的 label 直接搬到 card.value；"
                    "card.score 是 0-100 的状态/风险/完成度分数，card.intensity 必须由你根据 "
                    "latestActivityAggregateFiles、心率区间、平均/最高心率、训练负荷和长期趋势判断后输出，"
                    "不要让前端自行推断强度。"
                    "cards 输出 2-4 张，优先保留真正有差异的信息，避免两张卡表达同一件事。"
                    "calendarCards 是日历页未来 0-2 天专用建议卡片，只能输出明确可执行的短建议，"
                    "必须基于 oneTimeContext、恢复状态、近期训练节奏和下一步建议独立生成；"
                    "不要复用 sections 或 cards 的原文。dateOffset=0 表示今天，1 表示明天，2 表示后天；"
                    "如果没有足够依据安排某天训练，就不要输出该天。"
                    "heartRateThresholds 必须根据 heartRateThresholdContext 中的全量运动记录心率分布、"
                    "配速-心率关系、长距离和高心率训练记录动态估计，不要套用通用年龄公式；"
                    "输出 5-6 个连续且不重叠的心率区间，threshold/high 区间要谨慎，不要过低。"
                    "activityPerformanceAdvice 必须为 recentActivities 前 3-4 条生成，优先覆盖最新运动；"
                    "如果 latestActivityAggregateFiles.files 中有 km_summary、segment_summary、hr_zone_summary、drift_summary，"
                    "最新运动的文案必须结合这些聚合文件体现分段、心率漂移、强度分布和节奏质量；"
                    "不要为没有 activityId 的运动生成条目。"
                    "固定 5 个 section：总体状态、运动趋势、恢复与健康趋势、本次训练评估、下一步建议。"
                    "本次训练评估必须针对 latestActivity 和 oneTimeContext 给出，不要泛泛而谈。"
                    "每节 1-3 条，优先指出趋势、风险信号和行动建议。\n\n"
                    + compact_json
                ),
            },
        ],
        "max_completion_tokens": 3200,
        "temperature": 0.3,
        "top_p": 0.9,
        "stream": False,
        "thinking": {"type": "disabled"},
    }
    try:
        response = httpx.post(
            settings.mimo_api_url,
            headers={"api-key": settings.mimo_api_key, "Content-Type": "application/json"},
            json=body,
            timeout=max(settings.request_timeout_seconds, 60),
        )
        data = response.json() if response.content else {}
        if response.status_code >= 400:
            return {
                "configured": True,
                "ok": False,
                "message": data.get("error", {}).get("message") or data.get("message") or "MiMo request failed",
                "content": "",
                "generatedAt": datetime.now().isoformat(timespec="seconds"),
                "sourceFinishedAt": source_finished_at,
                "inputFingerprint": input_fingerprint,
            }
        content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except Exception as exc:
        return {
            "configured": True,
            "ok": False,
            "message": f"AI 分析失败：{exc}",
            "content": "",
            "generatedAt": datetime.now().isoformat(timespec="seconds"),
            "sourceFinishedAt": source_finished_at,
            "inputFingerprint": input_fingerprint,
        }

    sections = _content_sections(content)
    cards = _content_cards(content)
    calendar_cards = _content_calendar_cards(content)
    thresholds = _content_heart_rate_thresholds(content)
    activity_advice = _content_activity_performance_advice(content)
    structured_ok = bool(sections or cards or calendar_cards or activity_advice)
    result = {
        "configured": True,
        "ok": structured_ok,
        "provider": "xiaomi-mimo",
        "model": settings.mimo_model,
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "sourceFinishedAt": source_finished_at,
        "inputFingerprint": input_fingerprint,
        "content": content,
        "sections": sections,
        "cards": cards,
        "calendarCards": calendar_cards,
        "heartRateThresholds": thresholds,
        "activityPerformanceAdvice": activity_advice,
        "contextUsage": context_usage,
        "usage": data.get("usage"),
    }
    if not structured_ok:
        result["message"] = "AI 返回结构化 JSON 不完整，请重新生成"
    settings.ai_analysis_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if (compact_payload.get("oneTimeContext") or {}).get("prompt"):
        mark_one_time_prompt_used(settings, "ai")
    return result


def _clean_json_text(content: str) -> str:
    text = str(content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _strip_markup(value: str) -> str:
    text = str(value or "").strip()
    text = text.lstrip("-*•0123456789.、) ").strip()
    text = text.replace("**", "").replace("__", "").replace("###", "").replace("##", "").replace("#", "")
    return text.strip()


def _sanitize_activity_advice(content: str) -> dict[str, Any]:
    try:
        raw = json.loads(_clean_json_text(content))
    except Exception:
        return {}
    return _sanitize_activity_advice_value(raw)


def _sanitize_activity_advice_value(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    risk = _strip_markup(raw.get("risk") or "")
    if risk not in {"低", "中", "高"}:
        risk = "中" if risk else ""
    confidence = str(raw.get("dataConfidence") or "low").strip().lower()
    if confidence not in {"low", "medium", "high"}:
        confidence = "low"
    notes: list[str] = []
    seen: set[str] = set()
    for item in raw.get("notes") or []:
        text = _strip_markup(item)[:68]
        if not text or text in seen:
            continue
        seen.add(text)
        notes.append(text)
        if len(notes) >= 5:
            break
    metric_notes: dict[str, str] = {}
    if isinstance(raw.get("metricNotes"), dict):
        allowed = {"训练负荷", "配速稳定性", "心率漂移", "最快/最慢公里"}
        for key, value in raw["metricNotes"].items():
            clean_key = _strip_markup(key)
            if clean_key not in allowed:
                continue
            clean_value = _strip_markup(value)[:44]
            if clean_value:
                metric_notes[clean_key] = clean_value
    return {
        "title": _strip_markup(raw.get("title") or "")[:28],
        "focus": _strip_markup(raw.get("focus") or "")[:32],
        "risk": risk,
        "notes": notes,
        "nextWorkout": _strip_markup(raw.get("nextWorkout") or "")[:80],
        "metricNotes": metric_notes,
        "dataConfidence": confidence,
    }


def _sanitize_activity_performance_advice(items: Any) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    if isinstance(items, dict):
        iterable = [{**value, "activityId": key} for key, value in items.items() if isinstance(value, dict)]
    else:
        iterable = items
    if not isinstance(iterable, list):
        return output
    for item in iterable[:8]:
        if not isinstance(item, dict):
            continue
        activity_id = _sanitize_activity_id(item.get("activityId") or item.get("id") or "")[:80]
        if not activity_id or activity_id in output:
            continue
        advice = _sanitize_activity_advice_value(item)
        if not advice.get("notes"):
            continue
        output[activity_id] = {
            "ok": True,
            "source": "daily_ai_json",
            "activityId": activity_id,
            **advice,
        }
    return output


def _sanitize_activity_id(value: Any) -> str:
    text = str(value or "").strip()
    return "".join(ch for ch in text if ch.isalnum() or ch in {"-", "_", ":"})


def _sanitize_cards(cards: Any) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    if not isinstance(cards, list):
        return output
    seen: set[str] = set()
    for card in cards[:6]:
        if not isinstance(card, dict):
            continue
        title = _strip_markup(card.get("title") or "")
        value = _strip_markup(card.get("value") or "")
        note = _strip_markup(card.get("note") or card.get("text") or "")
        if not title or not value:
            continue
        tone = str(card.get("tone") or "neutral").strip().lower()
        if tone not in {"good", "warn", "neutral"}:
            tone = "neutral"
        intensity = str(card.get("intensity") or "aerobic").strip().lower()
        if intensity not in {"recovery", "low", "aerobic", "tempo", "threshold", "high"}:
            intensity = "aerobic"
        try:
            score = int(float(card.get("score")))
        except (TypeError, ValueError):
            score = 50
        score = max(0, min(100, score))
        key = f"{title}|{value}|{note}".lower()
        if key in seen:
            continue
        seen.add(key)
        output.append(
            {
                "id": _strip_markup(card.get("id") or "")[:24],
                "title": title[:18],
                "kicker": _strip_markup(card.get("kicker") or "")[:18],
                "value": value[:18],
                "note": note[:42],
                "score": score,
                "tone": tone,
                "intensity": intensity,
            }
        )
        if len(output) >= 4:
            break
    return output


def _sanitize_calendar_cards(cards: Any) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    if not isinstance(cards, list):
        return output
    seen_offsets: set[int] = set()
    for card in cards[:5]:
        if not isinstance(card, dict):
            continue
        try:
            offset = int(float(card.get("dateOffset")))
        except (TypeError, ValueError):
            continue
        if offset < 0 or offset > 2 or offset in seen_offsets:
            continue
        title = _strip_markup(card.get("title") or "")
        note = _strip_markup(card.get("note") or card.get("text") or "")
        if not title or not note:
            continue
        tone = str(card.get("tone") or "neutral").strip().lower()
        if tone not in {"good", "warn", "neutral"}:
            tone = "neutral"
        intensity = str(card.get("intensity") or "low").strip().lower()
        if intensity not in {"recovery", "low", "aerobic", "tempo", "threshold", "high"}:
            intensity = "low"
        seen_offsets.add(offset)
        output.append(
            {
                "dateOffset": offset,
                "title": title[:18],
                "note": note[:56],
                "tone": tone,
                "intensity": intensity,
            }
        )
    return sorted(output, key=lambda item: int(item["dateOffset"]))


def _sanitize_heart_rate_thresholds(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    zones: list[dict[str, Any]] = []
    allowed = {"recovery", "low", "aerobic", "tempo", "threshold", "high"}
    previous_max = -1
    for zone in value.get("zones") or []:
        if not isinstance(zone, dict):
            continue
        key = str(zone.get("key") or "").strip().lower()
        if key not in allowed:
            continue
        try:
            min_hr = int(float(zone.get("minHr")))
            max_hr = int(float(zone.get("maxHr")))
        except (TypeError, ValueError):
            continue
        min_hr = max(0, min(240, min_hr))
        max_hr = max(min_hr, min(240, max_hr))
        if min_hr <= previous_max:
            min_hr = previous_max + 1
        if min_hr > max_hr:
            continue
        previous_max = max_hr
        zones.append({
            "key": key,
            "label": _strip_markup(zone.get("label") or key)[:16],
            "minHr": min_hr,
            "maxHr": max_hr,
            "purpose": _strip_markup(zone.get("purpose") or "")[:80],
        })
    confidence = str(value.get("confidence") or "low").strip().lower()
    if confidence not in {"low", "medium", "high"}:
        confidence = "low"
    if not zones:
        return {}
    return {
        "source": _strip_markup(value.get("source") or "")[:120],
        "confidence": confidence,
        "zones": zones[:6],
        "notes": _strip_markup(value.get("notes") or "")[:160],
    }


def _sanitize_sections(sections: Any) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    if not isinstance(sections, list):
        return output
    for section in sections[:6]:
        if not isinstance(section, dict):
            continue
        title = _strip_markup(section.get("title") or "分析")
        items: list[dict[str, str]] = []
        for item in section.get("items") or []:
            if isinstance(item, str):
                label = ""
                text = _strip_markup(item)
                tone = "neutral"
            elif isinstance(item, dict):
                label = _strip_markup(item.get("label") or "")
                text = _strip_markup(item.get("text") or item.get("content") or "")
                tone = str(item.get("tone") or "neutral").strip().lower()
            else:
                continue
            if tone not in {"good", "warn", "neutral"}:
                tone = "neutral"
            if text:
                items.append({"label": label[:40], "text": text[:260], "tone": tone})
        if title and items:
            output.append({"title": title[:40], "items": items[:4]})
    return output


def _sections_from_markdown(content: str) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in str(content or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            title = _strip_markup(line)
            current = {"title": title or "分析", "items": []}
            sections.append(current)
            continue
        if line.startswith(("-", "*", "•")):
            if current is None:
                current = {"title": "AI 建议", "items": []}
                sections.append(current)
            text = _strip_markup(line)
            label = ""
            if "：" in text:
                maybe_label, rest = text.split("：", 1)
                if len(maybe_label) <= 20:
                    label = _strip_markup(maybe_label)
                    text = _strip_markup(rest)
            elif ":" in text:
                maybe_label, rest = text.split(":", 1)
                if len(maybe_label) <= 20:
                    label = _strip_markup(maybe_label)
                    text = _strip_markup(rest)
            tone = "warn" if any(word in text for word in ("下降", "不足", "风险", "注意", "中断")) else "good" if any(word in text for word in ("良好", "提升", "改善", "稳定")) else "neutral"
            if text:
                current["items"].append({"label": label, "text": text, "tone": tone})
        elif current is not None:
            text = _strip_markup(line)
            if text:
                current["items"].append({"label": "", "text": text, "tone": "neutral"})
    return _sanitize_sections(sections)


def _sections_from_json_lines(content: str) -> list[dict[str, Any]]:
    """
    Recover useful cards from a JSON response that was truncated before closing.
    MiMo can stop at max tokens while the completed section/item lines are still valid.
    """
    sections: list[dict[str, Any]] = []
    current_section: dict[str, Any] | None = None
    current_item: dict[str, str] | None = None
    in_item = False

    def quoted_value(line: str) -> str:
        if ":" not in line:
            return ""
        value = line.split(":", 1)[1].strip().rstrip(",")
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            return value[1:-1].replace('\\"', '"').replace("\\n", "\n")
        return ""

    def flush_item() -> None:
        nonlocal current_item, in_item
        if current_section is not None and current_item and current_item.get("text"):
            current_section.setdefault("items", []).append(current_item)
        current_item = None
        in_item = False

    for raw_line in str(content or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith('"title"'):
            flush_item()
            title = _strip_markup(quoted_value(line))
            if title:
                current_section = {"title": title, "items": []}
                sections.append(current_section)
            continue
        if line == "{" and current_section is not None:
            in_item = True
            current_item = {"label": "", "text": "", "tone": "neutral"}
            continue
        if line.startswith('"label"') and current_section is not None:
            if current_item is None:
                current_item = {"label": "", "text": "", "tone": "neutral"}
            current_item["label"] = _strip_markup(quoted_value(line))[:40]
            in_item = True
            continue
        if line.startswith('"text"') and current_section is not None:
            if current_item is None:
                current_item = {"label": "", "text": "", "tone": "neutral"}
            current_item["text"] = _strip_markup(quoted_value(line))[:260]
            in_item = True
            continue
        if line.startswith('"tone"') and current_item is not None:
            tone = quoted_value(line).strip().lower()
            current_item["tone"] = tone if tone in {"good", "warn", "neutral"} else "neutral"
            continue
        if line.startswith("}") and in_item:
            flush_item()
    flush_item()
    return _sanitize_sections(sections)


def _content_sections(content: str, existing: Any = None) -> list[dict[str, Any]]:
    sections = _sanitize_sections(existing)
    if sections:
        return sections
    text = _clean_json_text(content)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        sections = _sanitize_sections(data.get("sections"))
        if sections:
            return sections
        summary = _strip_markup(data.get("summary") or "")
        if summary:
            return [{"title": "总体结论", "items": [{"label": "", "text": summary, "tone": "neutral"}]}]
    sections = _sections_from_json_lines(content)
    if sections:
        return sections
    return _sections_from_markdown(content)


def _content_cards(content: str, existing: Any = None) -> list[dict[str, Any]]:
    cards = _sanitize_cards(existing)
    if cards:
        return cards
    text = _clean_json_text(content)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        return _sanitize_cards(data.get("cards"))
    return []


def _content_calendar_cards(content: str, existing: Any = None) -> list[dict[str, Any]]:
    cards = _sanitize_calendar_cards(existing)
    if cards:
        return cards
    text = _clean_json_text(content)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        return _sanitize_calendar_cards(data.get("calendarCards"))
    return []


def _content_heart_rate_thresholds(content: str, existing: Any = None) -> dict[str, Any]:
    thresholds = _sanitize_heart_rate_thresholds(existing)
    if thresholds:
        return thresholds
    text = _clean_json_text(content)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        return _sanitize_heart_rate_thresholds(data.get("heartRateThresholds"))
    return {}


def _content_activity_performance_advice(content: str, existing: Any = None) -> dict[str, dict[str, Any]]:
    advice = _sanitize_activity_performance_advice(existing)
    if advice:
        return advice
    text = _clean_json_text(content)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        return _sanitize_activity_performance_advice(data.get("activityPerformanceAdvice"))
    return {}
