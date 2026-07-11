from __future__ import annotations

import json
import logging
import math
import smtplib
import shutil
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .config import Settings
from .dashboard import activities_csv, activity_detail_payload, activity_laps_csv, dashboard_payload
from .fit_fallback import parse_fit_record_rows
from .location_context import activity_location_hint, external_weather_context
from .mail_attachments import report_attachments, total_attachment_size
from .mail_status import load_mail_status, record_mail_sent
from .microsoft_graph_mail import send_report_via_graph
from .one_time_prompt import load_one_time_prompt, mark_one_time_prompt_used

FIT_RECORD_FIELDNAMES = [
    "timestamp",
    "elapsed_s",
    "distance_m",
    "distance_km",
    "heart_rate",
    "pace_sec_per_km",
    "speed_mps",
    "cadence",
    "power_w",
    "altitude_m",
    "latitude",
    "longitude",
    "temperature_c",
]

KM_SUMMARY_FIELDNAMES = [
    "km",
    "distance_km",
    "duration_s",
    "pace_s_per_km",
    "avg_hr",
    "max_hr",
    "avg_power",
    "max_power",
    "avg_cadence",
    "avg_temp",
    "elevation_gain_m",
]

SEGMENT_SUMMARY_FIELDNAMES = [
    "segment",
    "distance_km",
    "duration_s",
    "pace_s_per_km",
    "avg_hr",
    "calories",
    "source",
]

HR_ZONE_FIELDNAMES = ["zone", "hr_min", "hr_max", "time_s", "distance_km", "percent_time"]
HR_ZONES = [
    ("Z1", 0, 145),
    ("Z2", 145, 155),
    ("Z3", 155, 165),
    ("Z4", 165, 175),
    ("Z5", 175, 999),
]

CORE_MAIL_ATTACHMENT_NAMES = {
    "health_summary.json",
    "latest_health_snapshot.json",
    "long_range_activity_daily.csv",
    "long_range_health_daily.csv",
    "long_range_period_summary.json",
    "one_time_context.json",
    "weight.csv",
}

LATEST_ACTIVITY_ATTACHMENT_NAMES = {
    "km_summary.csv",
    "segment_summary.csv",
    "hr_zone_summary.csv",
    "drift_summary.json",
    "records_5s.csv",
    "training_effect.json",
    "weather_summary.json",
}


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_json(path: Path, content: Any) -> None:
    _write_text(path, json.dumps(content, ensure_ascii=False, indent=2))


def _flatten_activity(activity: dict[str, Any]) -> dict[str, Any]:
    derived = activity.get("derived") or {}
    return {
        "activity_id": activity.get("activity_id"),
        "name": activity.get("name"),
        "sport_type": activity.get("sport_type"),
        "start_time": activity.get("start_time"),
        "distance_km": derived.get("distanceKm"),
        "duration_min": derived.get("durationMin"),
        "pace_sec_per_km": derived.get("paceSecPerKm"),
        "avg_hr": activity.get("avg_hr"),
        "max_hr": activity.get("max_hr"),
        "avg_cadence": activity.get("avg_cadence"),
        "calories": activity.get("calories"),
        "elevation_gain_m": activity.get("elevation_gain_m"),
        "lap_count": derived.get("lapCount"),
    }


def _activity_id(activity: dict[str, Any]) -> str:
    return str(activity.get("activity_id") or activity.get("activityId") or "")


def _csv_from_rows(rows: list[dict[str, Any]], fieldnames: list[str]) -> str:
    import csv
    from io import StringIO

    buf = StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow({field: row.get(field) for field in fieldnames})
    return buf.getvalue()


def _latest_activity_detail(settings: Settings, payload: dict[str, Any]) -> dict[str, Any] | None:
    latest = (payload.get("activities") or [None])[0] or {}
    activity_id = latest.get("activity_id")
    if not activity_id:
        return None
    return activity_detail_payload(settings, str(activity_id), include_ai_advice=False)


def _activity_fit_file(settings: Settings, activity: dict[str, Any]) -> Path | None:
    activity_id = str(activity.get("activity_id") or "")
    candidates: list[Path] = []
    source_file = str(activity.get("source_file") or "")
    if source_file:
        source_path = Path(source_file)
        candidates.append(source_path if source_path.is_absolute() else settings.activity_project_dir / source_path)
    if activity_id:
        candidates.append(settings.activity_project_dir / "data" / "fit_files" / f"{activity_id}.fit")
        candidates.append(settings.activity_project_dir / "data" / "fit_files" / f"{activity_id}.FIT")
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def _fit_record_rows(settings: Settings, activity: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fit_file = _activity_fit_file(settings, activity)
    if not fit_file:
        return [], {"available": False, "reason": "FIT file not found"}
    try:
        from fit_tool.fit_file import FitFile
        from fit_tool.profile.messages.record_message import RecordMessage
    except Exception as exc:
        return [], {"available": False, "fitFile": fit_file.name, "reason": f"FIT parser unavailable: {exc}"}

    rows: list[dict[str, Any]] = []
    previous_logging_disable = logging.root.manager.disable
    try:
        logging.disable(logging.ERROR)
        fit = FitFile.from_file(str(fit_file))
        started_at: datetime | None = None
        for item in fit.records:
            message = item.message
            if not isinstance(message, RecordMessage):
                continue
            timestamp = getattr(message, "timestamp", None)
            if isinstance(timestamp, datetime):
                if started_at is None:
                    started_at = timestamp
                elapsed_s = round((timestamp - started_at).total_seconds(), 1)
                timestamp_value = timestamp.isoformat()
            else:
                elapsed_s = ""
                timestamp_value = str(timestamp or "")
            distance_m = _num(getattr(message, "distance", None))
            speed_mps = _num(getattr(message, "enhanced_speed", None) or getattr(message, "speed", None))
            rows.append({
                "timestamp": timestamp_value,
                "elapsed_s": elapsed_s,
                "distance_m": round(distance_m, 2) if distance_m else "",
                "distance_km": round(distance_m / 1000.0, 3) if distance_m else "",
                "heart_rate": _int_or_blank(getattr(message, "heart_rate", None)),
                "pace_sec_per_km": round(1000.0 / speed_mps, 1) if speed_mps else "",
                "speed_mps": round(speed_mps, 3) if speed_mps else "",
                "cadence": _int_or_blank(getattr(message, "cadence", None)),
                "power_w": _int_or_blank(getattr(message, "power", None)),
                "altitude_m": _blankable_float(getattr(message, "enhanced_altitude", None) or getattr(message, "altitude", None)),
                "latitude": _semicircles_to_degrees(getattr(message, "position_lat", None)),
                "longitude": _semicircles_to_degrees(getattr(message, "position_long", None)),
                "temperature_c": _int_or_blank(getattr(message, "temperature", None)),
            })
    except Exception as exc:
        fallback_rows, fallback_meta = parse_fit_record_rows(fit_file)
        if fallback_rows:
            fallback_meta["primaryError"] = str(exc)
            return fallback_rows, fallback_meta
        return [], {"available": False, "fitFile": fit_file.name, "reason": f"FIT parse failed: {exc}; {fallback_meta.get('reason', '')}"}
    finally:
        logging.disable(previous_logging_disable)
    return rows, {"available": True, "fitFile": fit_file.name, "records": len(rows)}


def _fit_records_csv(settings: Settings, activity: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    rows, meta = _fit_record_rows(settings, activity)
    rows = _normalized_record_rows(rows, activity)
    return _csv_from_rows(rows, FIT_RECORD_FIELDNAMES), meta


def _records_5s_csv(records: list[dict[str, Any]]) -> str:
    sampled: list[dict[str, Any]] = []
    last_elapsed: float | None = None
    for row in records:
        elapsed_s = _record_float(row, "elapsed_s")
        if not sampled:
            sampled.append(row)
            last_elapsed = elapsed_s
            continue
        if last_elapsed is None or elapsed_s - last_elapsed >= 5.0:
            sampled.append(row)
            last_elapsed = elapsed_s
    if records and sampled[-1] is not records[-1]:
        sampled.append(records[-1])
    return _csv_from_rows(sampled, FIT_RECORD_FIELDNAMES)


def _timestamp_seconds(value: Any) -> float | None:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, (int, float)):
        parsed = float(value)
    else:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = float(raw)
        except ValueError:
            try:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    if parsed > 10_000_000_000:
        parsed = parsed / 1000.0
    return parsed


def _has_elapsed_progress(records: list[dict[str, Any]]) -> bool:
    elapsed_values = [_record_float(row, "elapsed_s") for row in records]
    return bool(elapsed_values and max(elapsed_values) > min(elapsed_values))


def _normalized_record_rows(records: list[dict[str, Any]], activity: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    normalized = [dict(row) for row in records]
    first_timestamp_s: float | None = None
    for row in normalized:
        timestamp_s = _timestamp_seconds(row.get("timestamp"))
        if timestamp_s is None:
            continue
        if first_timestamp_s is None:
            first_timestamp_s = timestamp_s
        if row.get("elapsed_s") in {None, ""}:
            row["elapsed_s"] = round(timestamp_s - first_timestamp_s, 1)

    if _has_elapsed_progress(normalized):
        return normalized

    activity = activity or {}
    total_distance_m = max((_record_distance_m(row) for row in normalized), default=0.0) or _activity_distance_m(activity)
    duration_s = _activity_duration_s(activity)
    if total_distance_m > 0 and duration_s > 0:
        for row in normalized:
            row["elapsed_s"] = round((_record_distance_m(row) / total_distance_m) * duration_s, 1)
    return normalized


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _blankable_float(value: Any) -> float | str:
    parsed = _num(value)
    return round(parsed, 2) if parsed else ""


def _int_or_blank(value: Any) -> int | str:
    parsed = _num(value)
    return int(parsed) if parsed else ""


def _semicircles_to_degrees(value: Any) -> float | str:
    parsed = _num(value)
    if not parsed:
        return ""
    return round(parsed * (180.0 / 2147483648.0), 7)


def _record_float(row: dict[str, Any], key: str) -> float:
    return _num(row.get(key))


def _record_distance_m(row: dict[str, Any]) -> float:
    return _record_float(row, "distance_m") or _record_float(row, "distance_km") * 1000.0


def _record_intervals(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    for row in rows:
        current = {
            "elapsed_s": _record_float(row, "elapsed_s"),
            "distance_m": _record_distance_m(row),
            "altitude_m": _record_float(row, "altitude_m"),
            "row": row,
        }
        if previous is not None:
            duration_s = max(0.0, current["elapsed_s"] - previous["elapsed_s"])
            distance_m = max(0.0, current["distance_m"] - previous["distance_m"])
            if duration_s > 0 or distance_m > 0:
                intervals.append({
                    "duration_s": duration_s,
                    "distance_m": distance_m,
                    "start_distance_m": previous["distance_m"],
                    "end_distance_m": current["distance_m"],
                    "altitude_gain_m": max(0.0, current["altitude_m"] - previous["altitude_m"]) if current["altitude_m"] and previous["altitude_m"] else 0.0,
                    "row": row,
                })
        previous = current
    return intervals


def _activity_distance_m(activity: dict[str, Any]) -> float:
    derived = activity.get("derived") or {}
    return _num(activity.get("distance_m")) or _num(derived.get("distanceKm")) * 1000.0


def _activity_duration_s(activity: dict[str, Any]) -> float:
    derived = activity.get("derived") or {}
    return _num(activity.get("duration_s")) or _num(derived.get("durationMin")) * 60.0


def _aggregate_source_segments(laps: list[dict[str, Any]], activity: dict[str, Any]) -> list[dict[str, Any]]:
    activity_distance_m = _activity_distance_m(activity)
    lap_distance_m = sum(_num(item.get("distance_m")) for item in laps)
    if laps and (activity_distance_m <= 0 or lap_distance_m >= activity_distance_m * 0.9):
        return laps
    if activity and (activity_distance_m > 0 or _activity_duration_s(activity) > 0):
        return [activity]
    return []


def _weighted_avg(values: list[tuple[float, float]]) -> float | str:
    usable = [(value, weight if weight > 0 else 1.0) for value, weight in values if value > 0]
    total_weight = sum(weight for _, weight in usable)
    if not usable or total_weight <= 0:
        return ""
    return round(sum(value * weight for value, weight in usable) / total_weight, 1)


def _pace_from(distance_km: float, duration_s: float) -> float | str:
    if distance_km <= 0 or duration_s <= 0:
        return ""
    return round(duration_s / distance_km, 1)


def _km_summary_from_segments(laps: list[dict[str, Any]], activity: dict[str, Any]) -> str:
    buckets: dict[int, dict[str, Any]] = {}
    cursor_m = 0.0
    for item in _aggregate_source_segments(laps, activity):
        distance_m = _num(item.get("distance_m")) or _activity_distance_m(item)
        duration_s = _num(item.get("duration_s")) or _activity_duration_s(item)
        if distance_m <= 0 or duration_s <= 0:
            continue
        remaining_m = distance_m
        while remaining_m > 0:
            km = max(1, int(math.floor(cursor_m / 1000.0)) + 1)
            chunk_m = min(remaining_m, (km * 1000.0) - cursor_m)
            if chunk_m <= 0:
                chunk_m = min(remaining_m, 1000.0)
            ratio = chunk_m / distance_m
            chunk_duration_s = duration_s * ratio
            bucket = buckets.setdefault(km, {
                "distance_m": 0.0,
                "duration_s": 0.0,
                "hr": [],
                "max_hr": 0.0,
                "power": [],
                "max_power": 0.0,
                "cadence": [],
                "temperature": [],
                "elevation_gain_m": 0.0,
            })
            weight = chunk_duration_s or chunk_m or 1.0
            avg_hr = _record_float(item, "avg_hr")
            max_hr = _record_float(item, "max_hr")
            avg_power = _record_float(item, "avg_power")
            max_power = _record_float(item, "max_power")
            bucket["distance_m"] += chunk_m
            bucket["duration_s"] += chunk_duration_s
            bucket["hr"].append((avg_hr, weight))
            bucket["power"].append((avg_power, weight))
            bucket["cadence"].append((_record_float(item, "avg_cadence"), weight))
            bucket["temperature"].append((_record_float(item, "avg_temp"), weight))
            bucket["max_hr"] = max(bucket["max_hr"], max_hr or avg_hr)
            bucket["max_power"] = max(bucket["max_power"], max_power or avg_power)
            bucket["elevation_gain_m"] += _record_float(item, "elevation_gain_m") * ratio
            cursor_m += chunk_m
            remaining_m -= chunk_m

    rows = []
    for km, bucket in sorted(buckets.items()):
        distance_km = bucket["distance_m"] / 1000.0
        duration_s = bucket["duration_s"]
        rows.append({
            "km": km,
            "distance_km": round(distance_km, 2),
            "duration_s": round(duration_s, 1),
            "pace_s_per_km": _pace_from(distance_km, duration_s),
            "avg_hr": _weighted_avg(bucket["hr"]),
            "max_hr": int(bucket["max_hr"]) if bucket["max_hr"] else "",
            "avg_power": _weighted_avg(bucket["power"]),
            "max_power": int(bucket["max_power"]) if bucket["max_power"] else "",
            "avg_cadence": _weighted_avg(bucket["cadence"]),
            "avg_temp": _weighted_avg(bucket["temperature"]),
            "elevation_gain_m": round(bucket["elevation_gain_m"], 1),
        })
    return _csv_from_rows(rows, KM_SUMMARY_FIELDNAMES)


def _km_summary_csv(
    records: list[dict[str, Any]],
    laps: list[dict[str, Any]] | None = None,
    activity: dict[str, Any] | None = None,
) -> str:
    buckets: dict[int, dict[str, Any]] = {}
    intervals = _record_intervals(records)
    if not intervals:
        return _km_summary_from_segments(laps or [], activity or {})
    for interval in intervals:
        end_distance = interval["end_distance_m"]
        km = max(1, int(math.ceil(end_distance / 1000.0))) if end_distance > 0 else 1
        bucket = buckets.setdefault(km, {
            "distance_m": 0.0,
            "duration_s": 0.0,
            "hr": [],
            "max_hr": 0.0,
            "power": [],
            "max_power": 0.0,
            "cadence": [],
            "temperature": [],
            "elevation_gain_m": 0.0,
        })
        row = interval["row"]
        weight = interval["duration_s"] or interval["distance_m"] or 1.0
        bucket["distance_m"] += interval["distance_m"]
        bucket["duration_s"] += interval["duration_s"]
        bucket["elevation_gain_m"] += interval["altitude_gain_m"]
        heart_rate = _record_float(row, "heart_rate")
        power = _record_float(row, "power_w")
        cadence = _record_float(row, "cadence")
        temperature = _record_float(row, "temperature_c")
        bucket["hr"].append((heart_rate, weight))
        bucket["power"].append((power, weight))
        bucket["cadence"].append((cadence, weight))
        bucket["temperature"].append((temperature, weight))
        bucket["max_hr"] = max(bucket["max_hr"], heart_rate)
        bucket["max_power"] = max(bucket["max_power"], power)

    rows = []
    for km, bucket in sorted(buckets.items()):
        distance_km = bucket["distance_m"] / 1000.0
        duration_s = bucket["duration_s"]
        rows.append({
            "km": km,
            "distance_km": round(distance_km, 2),
            "duration_s": round(duration_s, 1),
            "pace_s_per_km": _pace_from(distance_km, duration_s),
            "avg_hr": _weighted_avg(bucket["hr"]),
            "max_hr": int(bucket["max_hr"]) if bucket["max_hr"] else "",
            "avg_power": _weighted_avg(bucket["power"]),
            "max_power": int(bucket["max_power"]) if bucket["max_power"] else "",
            "avg_cadence": _weighted_avg(bucket["cadence"]),
            "avg_temp": _weighted_avg(bucket["temperature"]),
            "elevation_gain_m": round(bucket["elevation_gain_m"], 1),
        })
    return _csv_from_rows(rows, KM_SUMMARY_FIELDNAMES)


def _segment_summary_csv(laps: list[dict[str, Any]], activity: dict[str, Any]) -> str:
    source_rows = laps or ([activity] if activity else [])
    rows = []
    for index, item in enumerate(source_rows, start=1):
        derived = item.get("derived") or {}
        distance_m = _num(item.get("distance_m"))
        duration_s = _num(item.get("duration_s"))
        distance_km = distance_m / 1000.0
        rows.append({
            "segment": item.get("lap_index", index - 1) if laps else "activity",
            "distance_km": round(distance_km, 2) if distance_km else "",
            "duration_s": round(duration_s, 1) if duration_s else "",
            "pace_s_per_km": derived.get("paceSecPerKm") or _pace_from(distance_km, duration_s),
            "avg_hr": item.get("avg_hr") or "",
            "calories": item.get("calories") or "",
            "source": "lap" if laps else "activity",
        })
    return _csv_from_rows(rows, SEGMENT_SUMMARY_FIELDNAMES)


def _zone_for_hr(heart_rate: float) -> str:
    for name, hr_min, hr_max in HR_ZONES:
        if hr_min <= heart_rate < hr_max:
            return name
    return ""


def _hr_zone_summary_from_segments(laps: list[dict[str, Any]], activity: dict[str, Any]) -> str:
    buckets = {
        name: {"zone": name, "hr_min": hr_min, "hr_max": hr_max, "time_s": 0.0, "distance_km": 0.0}
        for name, hr_min, hr_max in HR_ZONES
    }
    for item in _aggregate_source_segments(laps, activity):
        heart_rate = _record_float(item, "avg_hr")
        zone = _zone_for_hr(heart_rate)
        if not zone:
            continue
        buckets[zone]["time_s"] += _num(item.get("duration_s")) or _activity_duration_s(item)
        buckets[zone]["distance_km"] += (_num(item.get("distance_m")) or _activity_distance_m(item)) / 1000.0
    return _hr_zone_rows_csv(buckets)


def _hr_zone_rows_csv(buckets: dict[str, dict[str, Any]]) -> str:
    total_time = sum(bucket["time_s"] for bucket in buckets.values())
    rows = []
    for name, _, _ in HR_ZONES:
        bucket = buckets[name]
        rows.append({
            "zone": name,
            "hr_min": bucket["hr_min"],
            "hr_max": bucket["hr_max"],
            "time_s": round(bucket["time_s"], 1),
            "distance_km": round(bucket["distance_km"], 2),
            "percent_time": round((bucket["time_s"] / total_time) * 100.0, 1) if total_time else 0,
        })
    return _csv_from_rows(rows, HR_ZONE_FIELDNAMES)


def _hr_zone_summary_csv(
    records: list[dict[str, Any]],
    laps: list[dict[str, Any]] | None = None,
    activity: dict[str, Any] | None = None,
) -> str:
    buckets = {
        name: {"zone": name, "hr_min": hr_min, "hr_max": hr_max, "time_s": 0.0, "distance_km": 0.0}
        for name, hr_min, hr_max in HR_ZONES
    }
    intervals = _record_intervals(records)
    if not intervals:
        return _hr_zone_summary_from_segments(laps or [], activity or {})
    for interval in intervals:
        heart_rate = _record_float(interval["row"], "heart_rate")
        zone = _zone_for_hr(heart_rate)
        if zone:
            buckets[zone]["time_s"] += interval["duration_s"]
            buckets[zone]["distance_km"] += interval["distance_m"] / 1000.0
    return _hr_zone_rows_csv(buckets)


def _summarize_intervals(intervals: list[dict[str, Any]]) -> dict[str, Any]:
    distance_km = sum(item["distance_m"] for item in intervals) / 1000.0
    duration_s = sum(item["duration_s"] for item in intervals)
    return {
        "distance_km": round(distance_km, 2),
        "duration_s": round(duration_s, 1),
        "pace_s_per_km": _pace_from(distance_km, duration_s),
        "avg_hr": _weighted_avg([(_record_float(item["row"], "heart_rate"), item["duration_s"]) for item in intervals]),
        "avg_power": _weighted_avg([(_record_float(item["row"], "power_w"), item["duration_s"]) for item in intervals]),
    }


def _pct_change(first: Any, second: Any) -> float | None:
    first_num = _num(first)
    second_num = _num(second)
    if first_num <= 0 or second_num <= 0:
        return None
    return round(((second_num - first_num) / first_num) * 100.0, 1)


def _drift_summary(records: list[dict[str, Any]], records_meta: dict[str, Any]) -> dict[str, Any]:
    intervals = _record_intervals(records)
    if not intervals:
        return {"available": False, "reason": "not enough records", "records": records_meta}
    total_distance = max(item["end_distance_m"] for item in intervals)
    total_duration = sum(item["duration_s"] for item in intervals)
    if total_distance > 0:
        midpoint = total_distance / 2.0
        first_half = [item for item in intervals if ((item["start_distance_m"] + item["end_distance_m"]) / 2.0) <= midpoint]
        second_half = [item for item in intervals if ((item["start_distance_m"] + item["end_distance_m"]) / 2.0) > midpoint]
        split_by = "distance"
    else:
        midpoint = total_duration / 2.0
        elapsed = 0.0
        first_half = []
        second_half = []
        for item in intervals:
            elapsed += item["duration_s"]
            (first_half if elapsed <= midpoint else second_half).append(item)
        split_by = "time"
    if not first_half or not second_half:
        return {"available": False, "reason": "not enough split data", "records": records_meta}
    first = _summarize_intervals(first_half)
    second = _summarize_intervals(second_half)
    pace_change = _pct_change(first.get("pace_s_per_km"), second.get("pace_s_per_km"))
    return {
        "available": True,
        "splitBy": split_by,
        "first_half": first,
        "second_half": second,
        "changes": {
            "heart_rate_drift_pct": _pct_change(first.get("avg_hr"), second.get("avg_hr")),
            "pace_change_pct": pace_change,
            "power_change_pct": _pct_change(first.get("avg_power"), second.get("avg_power")),
            "negative_split": bool(pace_change is not None and pace_change < 0),
        },
        "records": records_meta,
    }


def _training_effect_payload(detail: dict[str, Any], activity: dict[str, Any], drift: dict[str, Any]) -> dict[str, Any]:
    performance = detail.get("performanceAnalysis") or {}
    summary = performance.get("summary") or {}
    return {
        "available": bool(performance.get("available") or summary),
        "source": performance.get("source") or "activity_summary",
        "activity": {
            "activityId": _activity_id(activity),
            "name": activity.get("name"),
            "sportType": activity.get("sport_type"),
            "startTime": activity.get("start_time"),
            "distanceKm": round(_activity_distance_m(activity) / 1000.0, 2) if _activity_distance_m(activity) else None,
            "durationS": round(_activity_duration_s(activity), 1) if _activity_duration_s(activity) else None,
            "avgHr": activity.get("avg_hr"),
            "maxHr": activity.get("max_hr"),
        },
        "estimatedTrainingEffect": {
            "trainingLoadAu": summary.get("trainingLoad"),
            "intensity": summary.get("intensity"),
            "paceStabilityScore": summary.get("paceStabilityScore"),
            "paceCvPct": summary.get("paceCvPct"),
            "heartRateDriftPct": summary.get("heartRateDriftPct"),
            "negativeSplit": summary.get("negativeSplit"),
            "splitCount": summary.get("splitCount"),
        },
        "intensityDistribution": performance.get("intensityDistribution") or [],
        "splitQuality": performance.get("splitQuality") or {},
        "metrics": performance.get("metrics") or [],
        "notes": performance.get("notes") or [],
        "driftSummary": drift,
        "garminNativeTrainingEffect": {
            "available": False,
            "reason": "Garmin native aerobic/anaerobic training effect is not currently stored in the local activity database or FIT export parser.",
        },
        "usage": "Use this file for training-load and workout-effect context. Values are estimated from duration, heart rate, pace splits, and drift unless Garmin native training effect becomes available.",
    }


def _weather_summary_payload(settings: Settings, records: list[dict[str, Any]], activity: dict[str, Any]) -> dict[str, Any]:
    temperatures = [_record_float(row, "temperature_c") for row in records if _record_float(row, "temperature_c")]
    temperature_summary = {
        "available": bool(temperatures),
        "avgC": round(sum(temperatures) / len(temperatures), 1) if temperatures else None,
        "minC": round(min(temperatures), 1) if temperatures else None,
        "maxC": round(max(temperatures), 1) if temperatures else None,
        "samples": len(temperatures),
    }
    return {
        "available": bool(temperatures),
        "activityId": _activity_id(activity),
        "activityStartTime": activity.get("start_time"),
        "source": "FIT record temperature_c" if temperatures else "unavailable",
        "locationContext": activity_location_hint(activity, settings),
        "externalWeather": external_weather_context(activity, settings),
        "temperature": temperature_summary,
        "feelsLikeC": {"available": False, "reason": "No feels-like source is collected by the current sync workflow."},
        "humidityPct": {"available": False, "reason": "No humidity source is collected by the current sync workflow."},
        "windSpeedMps": {"available": False, "reason": "No wind source is collected by the current sync workflow."},
        "weather": {"available": False, "reason": "FIT weather-condition text is not collected by the current sync workflow."},
        "usage": "Use FIT temperature when available; use externalWeather for humidity, wind, apparent temperature, and condition context when available.",
    }


def activity_analysis_artifacts(settings: Settings, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        detail = _latest_activity_detail(settings, payload)
    except Exception:
        detail = None
    latest_activity = (detail or {}).get("activity") or ((payload.get("activities") or [None])[0] or {})
    laps = (detail or {}).get("laps") or []
    record_rows, records_meta = _fit_record_rows(settings, latest_activity)
    record_rows = _normalized_record_rows(record_rows, latest_activity)
    drift = _drift_summary(record_rows, records_meta)
    return {
        "activity": latest_activity,
        "detail": detail or {},
        "laps": laps,
        "records": records_meta,
        "recordsCsv": _csv_from_rows(record_rows, FIT_RECORD_FIELDNAMES),
        "records5sCsv": _records_5s_csv(record_rows),
        "records5sAvailable": bool(record_rows),
        "aggregateFiles": {
            "km_summary.csv": _km_summary_csv(record_rows, laps, latest_activity),
            "segment_summary.csv": _segment_summary_csv(laps, latest_activity),
            "hr_zone_summary.csv": _hr_zone_summary_csv(record_rows, laps, latest_activity),
            "drift_summary.json": json.dumps(drift, ensure_ascii=False, indent=2),
        },
        "drift": drift,
        "trainingEffect": _training_effect_payload(detail or {}, latest_activity, drift),
        "weatherSummary": _weather_summary_payload(settings, record_rows, latest_activity),
        "mailStrategy": "records.csv is kept only in the report directory; GPT/MiMo should use these aggregate files instead of raw records.",
    }


def _health_report_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "generatedAt": payload.get("generatedAt"),
        "healthSummary": payload.get("healthSummary") or {},
        "latestHealth": payload.get("health") or {},
        "weight": payload.get("weight") or {},
        "notes": [
            "healthSummary uses recent 14-day averages and comparison windows where available.",
            "latestHealth is included only as a reference point, not as the primary trend basis.",
        ],
    }


def _latest_health_snapshot_payload(payload: dict[str, Any]) -> dict[str, Any]:
    health = payload.get("health") or {}
    summary = payload.get("healthSummary") or {}
    weight = payload.get("weight") or {}
    body_scale = weight.get("bodyScale") or {}
    return {
        "generatedAt": payload.get("generatedAt"),
        "latest": {
            "steps": health.get("steps") or {},
            "heartRate": health.get("heartRate") or {},
            "hrv": health.get("hrv") or {},
            "sleep": health.get("sleep") or {},
            "spo2": health.get("spo2") or {},
            "garminWeight": health.get("garminWeight") or {},
            "bodyScale": body_scale.get("latest") or weight.get("latest") or {},
        },
        "recent14DayContext": {
            "rangeLabel": summary.get("rangeLabel"),
            "steps": {
                "avgSteps": (summary.get("steps") or {}).get("avgSteps"),
                "avgDistanceKm": (summary.get("steps") or {}).get("avgDistanceKm"),
            },
            "heartRate": {
                "avgRestingHr": (summary.get("heartRate") or {}).get("avgRestingHr"),
                "avgHr": (summary.get("heartRate") or {}).get("avgHr"),
            },
            "hrv": {
                "avgLastNight": (summary.get("hrv") or {}).get("avgLastNight"),
                "avgWeekly": (summary.get("hrv") or {}).get("avgWeekly"),
            },
            "sleep": {
                "avgTotalSleepS": (summary.get("sleep") or {}).get("avgTotalSleepS"),
                "avgSleepScore": (summary.get("sleep") or {}).get("avgSleepScore"),
            },
            "spo2": {
                "avgSpo2": (summary.get("spo2") or {}).get("avgSpo2"),
                "avgMinSpo2": (summary.get("spo2") or {}).get("avgMinSpo2"),
            },
        },
        "usage": "Small email-first health snapshot. Use health_summary.json and long_range_health_daily.csv for trend analysis.",
    }


def _one_time_context_payload(one_time: dict[str, Any]) -> dict[str, Any]:
    prompt = str(one_time.get("prompt") or "")
    return {
        "active": bool(prompt),
        "prompt": prompt,
        "createdAt": one_time.get("createdAt") or "",
        "usage": "Personal fatigue/status and next training plan for this email. active=false means no subjective note was provided before sending.",
    }


def _daily_distance_csv(payload: dict[str, Any]) -> str:
    rows = payload.get("activityStats", {}).get("dailyDistance") or []
    return _csv_from_rows(rows, ["date", "activities", "distanceKm", "durationMin"])


def _long_range_activity_daily_csv(payload: dict[str, Any]) -> str:
    rows = (payload.get("longRangeContext") or {}).get("activityDaily") or []
    return _csv_from_rows(rows, ["date", "label", "activities", "distanceKm", "durationMin", "calories", "avgHr", "avgPaceSecPerKm"])


def _long_range_health_daily_csv(payload: dict[str, Any]) -> str:
    rows = (payload.get("longRangeContext") or {}).get("healthDaily") or []
    return _csv_from_rows(rows, [
        "date",
        "steps",
        "step_distance_m",
        "step_calories",
        "resting_hr",
        "avg_hr",
        "max_hr",
        "hrv_last_night_avg",
        "hrv_weekly_avg",
        "hrv_status",
        "total_sleep_s",
        "deep_sleep_s",
        "rem_sleep_s",
        "sleep_score",
        "avg_spo2",
        "min_spo2",
    ])


def _weight_csv(payload: dict[str, Any]) -> str:
    rows = (payload.get("weight") or {}).get("recent") or []
    if not rows:
        return _csv_from_rows([], ["date", "weight_kg", "body_fat_pct", "bmi", "muscle_kg", "water_pct"])
    normalized = []
    for row in rows:
        normalized.append({
            "date": row.get("Date") or row.get("date"),
            "weight_kg": row.get("Weight") or row.get("weight_kg"),
            "body_fat_pct": row.get("BodyFat") or row.get("body_fat_pct"),
            "bmi": row.get("BMI") or row.get("bmi"),
            "muscle_kg": row.get("MuscleMass") or row.get("Muscle") or row.get("muscle_mass_kg") or row.get("muscle_kg"),
            "water_pct": row.get("BodyWater") or row.get("Water") or row.get("body_water_pct") or row.get("water_pct"),
        })
    return _csv_from_rows(normalized, ["date", "weight_kg", "body_fat_pct", "bmi", "muscle_kg", "water_pct"])


def _attachment_readme(records_meta: dict[str, Any], one_time: dict[str, Any] | None = None, correction: bool = False) -> str:
    one_time = one_time or {}
    return "\n".join([
        "# Garmin Sync 邮件附件说明",
        "",
        f"邮件类型：{'更正/补发。本邮件覆盖今天较早发送的 Garmin Daily 数据。' if correction else '常规日报。'}",
        "",
        "本邮件不再使用 zip 压缩包，所有文件均为 ChatGPT 可直接读取的未压缩附件。",
        "邮件附件会去重精简；报告目录仍保留完整文件供网页下载和排查。",
        "",
        "| 文件 | 作用 | 重要性 |",
        "| --- | --- | --- |",
        "| km_summary.csv | 最新运动尚未邮件发送过时发送；每公里配速、心率、功率、步频、温度 | 单次运动重点 |",
        "| segment_summary.csv | 最新运动尚未邮件发送过时发送；训练分段/lap 聚合结构摘要 | 单次运动重点 |",
        "| hr_zone_summary.csv | 最新运动尚未邮件发送过时发送；心率区间时间、距离、占比 | 单次运动重点 |",
        "| drift_summary.json | 最新运动尚未邮件发送过时发送；前后半程配速、心率、功率漂移 | 单次运动重点 |",
        "| records_5s.csv | 最新运动尚未邮件发送过且 FIT 逐点数据可用时发送；5 秒采样明细 | 可选细粒度 |",
        "| training_effect.json | 最新运动尚未邮件发送过时发送；训练负荷、强度、配速稳定性、心率漂移 | 单次运动重点 |",
        "| weather_summary.json | 最新运动尚未邮件发送过时发送；从 FIT 温度提取天气上下文，未采集字段会标记 unavailable | 单次运动重点 |",
        "| activity_summary.json / laps.csv | 报告目录保留，不随邮件发送 | 与正文和聚合文件重复 |",
        "| records.csv | 最新单次运动从 FIT 解析出的秒级/采样点数据 | 仅保留在报告目录，不随邮件发送 |",
        "| health_summary.json | 近 14 天睡眠、HRV、静息心率、血氧、体重等趋势摘要 | 很重要 |",
        "| latest_health_snapshot.json | 最新健康与体脂称小快照，避免只读 health_summary.json 时上下文过大 | 很重要 |",
        "| long_range_activity_daily.csv | 近 120 天每日运动聚合数据 | 很重要 |",
        "| long_range_health_daily.csv | 近 120 天每日健康聚合数据 | 很重要 |",
        "| long_range_period_summary.json | 近 120 天周/月汇总和总体趋势 | 很重要 |",
        "| weight.csv | 最近体脂称/体重记录 | 可选 |",
        "| recent_activities.csv / daily_distance.csv / sync_result.json | 报告目录保留，不随邮件发送 | 正文和长期聚合已覆盖 |",
        "| one_time_context.json | 本次个人状态与下次训练计划；每封邮件都会发送，未填写时 active=false | 可选 |",
        "",
        f"records.csv 解析状态：{json.dumps(records_meta, ensure_ascii=False)}",
        "邮件发送策略：records.csv 太大且 Gmail/GPT 经常无法完整读取；单次运动发送 km/segment/hr-zone/drift/5s/training/weather 等可读摘要。",
        f"临时提示词状态：{'已随本次邮件提供' if one_time.get('prompt') else '无'}",
        "",
    ])


def _summary_markdown(
    payload: dict,
    sync_result: dict | None,
    one_time: dict[str, Any] | None = None,
    correction: bool = False,
    latest_activity_included: bool = False,
    latest_activity_id: str = "",
) -> str:
    stats = payload.get("activityStats") or {}
    last7 = stats.get("last7Days") or {}
    last30 = stats.get("last30Days") or {}
    latest_activity = (payload.get("activities") or [None])[0] or {}
    weight = (payload.get("weight") or {}).get("latest") or {}
    health = payload.get("health") or {}
    last_run = sync_result or payload.get("lastRun") or {}
    one_time = one_time or {}
    long_range = payload.get("longRangeContext") or {}
    long_summary = (long_range.get("summary") or {}).get("activity") or {}
    lines = [
        f"# {'更正/补发 ' if correction else ''}Garmin Daily {date.today().isoformat()}",
        "",
    ]
    if correction:
        lines.extend([
            "- Correction: this email supersedes the earlier Garmin Daily email sent today.",
            "- 更正说明：今天已发送过一次，本次邮件包含最新同步和重新生成后的完整附件。",
            "",
        ])
    lines.extend([
        f"- Generated at: {payload.get('generatedAt')}",
        f"- Sync status: {'success' if last_run.get('ok') else 'failed or not recorded'}",
        f"- Total activities: {stats.get('total', 0)}",
        f"- Last 7 days: {last7.get('activities', 0)} activities, {last7.get('distanceKm', 0)} km, {last7.get('durationMin', 0)} min",
        f"- Last 30 days: {last30.get('activities', 0)} activities, {last30.get('distanceKm', 0)} km, {last30.get('durationMin', 0)} min",
        f"- Last 120 days: {long_summary.get('activities', 0)} activities, {long_summary.get('distanceKm', 0)} km, {long_summary.get('durationMin', 0)} min",
        "",
        "## Latest Activity",
        f"- Name: {latest_activity.get('name', '')}",
        f"- Type: {latest_activity.get('sport_type', '')}",
        f"- Start: {latest_activity.get('start_time', '')}",
        f"- Activity ID: {latest_activity_id or _activity_id(latest_activity) or ''}",
        f"- Distance: {round(float(latest_activity.get('distance_m') or 0) / 1000, 2)} km",
        f"- Duration: {round(float(latest_activity.get('duration_s') or 0) / 60, 1)} min",
        f"- Average HR: {latest_activity.get('avg_hr', 0)}",
        "- 单次运动聚合附件：本条运动尚未邮件发送过，本次附带 km/segment/hr-zone/drift。" if latest_activity_included else "- 单次运动聚合附件：本条运动已随之前邮件发送过，本次不重复附带；历史趋势文件仍正常发送。",
        "",
    ])
    lines.extend([
        "## Latest Weight",
        f"- Date: {weight.get('Date') or weight.get('date') or ''}",
        f"- Weight: {weight.get('Weight') or weight.get('weight_kg') or ''}",
        f"- Body fat: {weight.get('BodyFat') or weight.get('body_fat_pct') or ''}",
        f"- Muscle mass: {weight.get('MuscleMass') or weight.get('muscle_mass_kg') or ''}",
        "",
        "## Latest Health Keys",
        f"- Steps: {(health.get('steps') or {}).get('steps', '')} on {(health.get('steps') or {}).get('date', '')}",
        f"- Sleep score: {(health.get('sleep') or {}).get('sleep_score', '')}; total sleep seconds: {(health.get('sleep') or {}).get('total_sleep_s', '')}",
        f"- HRV last night: {(health.get('hrv') or {}).get('last_night_avg', '')}; status: {(health.get('hrv') or {}).get('status', '')}",
        f"- Resting HR: {(health.get('heartRate') or {}).get('resting_hr', '')}; SpO2 avg: {(health.get('spo2') or {}).get('avg_spo2', '')}",
        "",
        "## 邮件附件读取建议",
        "- 单次运动优先读 km_summary.csv、segment_summary.csv、hr_zone_summary.csv、drift_summary.json、training_effect.json；如果 records_5s.csv 存在，再用于细节复盘。",
        "- 天气/温度上下文读 weather_summary.json；没有采集来源的湿度、风速、体感温度会标记 unavailable，不要当作缺失附件。",
        "- 健康状态先读 latest_health_snapshot.json，再用 health_summary.json 和 long_range_health_daily.csv 看趋势。",
        "- 主观疲劳/下次训练计划读 one_time_context.json；active=false 表示本次没有填写。",
        "",
    ])
    if one_time.get("prompt"):
        lines.extend([
            "## 本次个人状态与下次训练计划",
            one_time["prompt"],
            "",
        ])
    lines.extend([
        "Use the attached uncompressed JSON/CSV files for detailed analysis. Prefer km_summary.csv, segment_summary.csv, hr_zone_summary.csv, drift_summary.json, training_effect.json, and weather_summary.json over raw records.csv.",
        "If latest activity aggregate files are absent, the latest activity has already been sent before; use long-range trend files for historical analysis.",
        "There is no zip archive in this email.",
        "",
    ])
    return "\n".join(lines)


def _report_subject(report_date: str, correction: bool = False) -> str:
    prefix = "[Garmin Daily 更正]" if correction else "[Garmin Daily]"
    return f"{prefix} {report_date} 运动与健康数据文件"


def _already_sent_today(settings: Settings, report_date: str) -> bool:
    last_sent = str((load_mail_status(settings) or {}).get("lastSentAt") or "")
    return last_sent[:10] == report_date


def generate_report(settings: Settings, sync_result: dict | None = None) -> dict:
    report_date = date.today().isoformat()
    correction = _already_sent_today(settings, report_date)
    build_dir = settings.reports_dir / f"garmin-daily-{report_date}"
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)
    payload = dashboard_payload(settings, include_long_range=True)
    one_time = load_one_time_prompt(settings)
    mail_one_time = one_time if one_time.get("active") and not one_time.get("mailUsed") else {}
    analysis_artifacts = activity_analysis_artifacts(settings, payload)
    latest_activity = analysis_artifacts["activity"]
    latest_activity_id = _activity_id(latest_activity)
    last_sent_activity_id = str((load_mail_status(settings) or {}).get("lastActivityId") or "")
    latest_activity_included = bool(latest_activity_id and (latest_activity_id != last_sent_activity_id or correction))
    summary = _summary_markdown(
        payload,
        sync_result,
        mail_one_time,
        correction=correction,
        latest_activity_included=latest_activity_included,
        latest_activity_id=latest_activity_id,
    )
    laps = analysis_artifacts["laps"]
    records_meta = analysis_artifacts["records"]
    records_csv = analysis_artifacts["recordsCsv"]
    aggregate_names = [
        "km_summary.csv",
        "segment_summary.csv",
        "hr_zone_summary.csv",
        "drift_summary.json",
        "records_5s.csv",
        "training_effect.json",
        "weather_summary.json",
    ]
    activity_summary = {
        "activity": latest_activity,
        "laps": laps,
        "files": {"fitAvailable": bool(records_meta.get("available"))},
    }
    activity_summary["recordsSummary"] = {
        "records": records_meta,
        "mailStrategy": "latest activity aggregate files are attached only once per activity_id; records.csv is kept in the report directory only.",
        "aggregates": aggregate_names,
        "records5sAvailable": bool(analysis_artifacts.get("records5sAvailable")),
        "latestActivityIncludedInMail": latest_activity_included,
        "lastSentActivityId": last_sent_activity_id,
    }

    _write_text(build_dir / "summary.md", summary)
    _write_text(build_dir / "README_ATTACHMENTS.md", _attachment_readme(records_meta, mail_one_time, correction=correction))
    _write_json(build_dir / "activity_summary.json", activity_summary)
    _write_text(build_dir / "laps.csv", activity_laps_csv(laps))
    _write_text(build_dir / "km_summary.csv", analysis_artifacts["aggregateFiles"]["km_summary.csv"])
    _write_text(build_dir / "segment_summary.csv", analysis_artifacts["aggregateFiles"]["segment_summary.csv"])
    _write_text(build_dir / "hr_zone_summary.csv", analysis_artifacts["aggregateFiles"]["hr_zone_summary.csv"])
    _write_text(build_dir / "drift_summary.json", analysis_artifacts["aggregateFiles"]["drift_summary.json"])
    _write_text(build_dir / "records.csv", records_csv)
    if analysis_artifacts.get("records5sAvailable"):
        _write_text(build_dir / "records_5s.csv", str(analysis_artifacts.get("records5sCsv") or ""))
    _write_json(build_dir / "training_effect.json", analysis_artifacts["trainingEffect"])
    _write_json(build_dir / "weather_summary.json", analysis_artifacts["weatherSummary"])
    _write_json(build_dir / "health_summary.json", _health_report_payload(payload))
    _write_json(build_dir / "latest_health_snapshot.json", _latest_health_snapshot_payload(payload))
    _write_text(build_dir / "recent_activities.csv", activities_csv(settings))
    _write_text(build_dir / "daily_distance.csv", _daily_distance_csv(payload))
    _write_text(build_dir / "long_range_activity_daily.csv", _long_range_activity_daily_csv(payload))
    _write_text(build_dir / "long_range_health_daily.csv", _long_range_health_daily_csv(payload))
    _write_json(build_dir / "long_range_period_summary.json", {
        "generatedAt": payload.get("generatedAt"),
        "range": {
            "days": (payload.get("longRangeContext") or {}).get("days"),
            "startDate": (payload.get("longRangeContext") or {}).get("startDate"),
            "endDate": (payload.get("longRangeContext") or {}).get("endDate"),
        },
        "summary": (payload.get("longRangeContext") or {}).get("summary") or {},
        "activityWeekly": (payload.get("longRangeContext") or {}).get("activityWeekly") or [],
        "activityMonthly": (payload.get("longRangeContext") or {}).get("activityMonthly") or [],
        "weight": (payload.get("longRangeContext") or {}).get("weight") or [],
    })
    _write_text(build_dir / "weight.csv", _weight_csv(payload))
    _write_json(build_dir / "sync_result.json", sync_result or payload.get("lastRun") or {})
    _write_json(build_dir / "one_time_context.json", _one_time_context_payload(mail_one_time))

    files = [
        {
            "path": str(path),
            "name": path.name,
            "size": path.stat().st_size,
            "contentType": "application/json" if path.suffix == ".json" else "text/csv" if path.suffix == ".csv" else "text/markdown",
        }
        for path in sorted(build_dir.iterdir())
        if path.is_file()
    ]
    attachment_names = set(CORE_MAIL_ATTACHMENT_NAMES)
    if latest_activity_included:
        attachment_names.update(LATEST_ACTIVITY_ATTACHMENT_NAMES)
    attachments = [item for item in files if item["name"] in attachment_names]
    return {
        "ok": True,
        "path": str(build_dir),
        "name": build_dir.name,
        "size": sum(item["size"] for item in files),
        "files": files,
        "fileCount": len(files),
        "attachments": attachments,
        "attachmentCount": len(attachments),
        "records": records_meta,
        "latestActivityId": latest_activity_id,
        "latestActivityIncluded": latest_activity_included,
        "lastSentActivityId": last_sent_activity_id,
        "sentActivityId": latest_activity_id if latest_activity_included else "",
        "oneTimePromptIncluded": bool(mail_one_time.get("prompt")),
        "correction": correction,
        "subject": _report_subject(report_date, correction),
        "createdAt": datetime.now().isoformat(timespec="seconds"),
        "summary": summary,
    }


def send_report_email(settings: Settings, report: dict) -> dict:
    if settings.mail_provider in {"microsoft_graph", "graph", "oauth2"}:
        return send_report_via_graph(settings, report)

    required = [settings.smtp_host, settings.smtp_from, settings.smtp_to]
    if not all(required):
        return {"ok": False, "skipped": True, "reason": "SMTP_HOST, SMTP_FROM, or SMTP_TO is not configured"}
    limit = settings.mail_attachment_limit_mb * 1024 * 1024
    attachments = report_attachments(report)
    if not attachments:
        return {"ok": False, "skipped": True, "reason": "report has no readable attachments"}
    total_size = total_attachment_size(report)
    if total_size > limit:
        return {"ok": False, "skipped": True, "reason": f"attachments exceed {settings.mail_attachment_limit_mb} MB"}

    msg = EmailMessage()
    msg["Subject"] = report.get("subject") or _report_subject(date.today().isoformat(), bool(report.get("correction")))
    msg["From"] = settings.smtp_from
    msg["To"] = settings.smtp_to
    msg.set_content(report.get("summary") or "Garmin daily report attached.", subtype="plain", charset="utf-8")
    for attachment in attachments:
        maintype, subtype = attachment["contentType"].split("/", 1)
        msg.add_attachment(
            attachment["path"].read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=attachment["name"],
        )

    use_ssl = settings.smtp_ssl or settings.smtp_port == 465
    smtp_cls = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
    with smtp_cls(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
        if settings.smtp_tls and not use_ssl:
            smtp.starttls()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(msg)
    attachment_names = [item["name"] for item in attachments]
    status = record_mail_sent(
        settings,
        provider="smtp",
        to=settings.smtp_to,
        attachments=attachment_names,
        total_bytes=total_size,
        subject=str(msg["Subject"]),
        correction=bool(report.get("correction")),
        activity_id=str(report.get("sentActivityId") or ""),
    )
    if report.get("oneTimePromptIncluded"):
        mark_one_time_prompt_used(settings, "mail")
    return {"ok": True, "to": settings.smtp_to, "attachments": attachment_names, "totalBytes": total_size, "sentAt": status["lastSentAt"]}
