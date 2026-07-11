from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import sqlite3
import zipfile
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

from .ai_analysis import latest_ai_analysis
from .config import Settings
from .fit_fallback import parse_fit_laps, parse_fit_record_rows
from .mail_status import load_mail_status
from .system_status import system_status_payload


_ROUTE_CACHE_VERSION = "route-v5"
_ROUTE_RENDER_VERSION = "route-render-v2"
_HALF_MARATHON_KM = 21.0975
_MARATHON_KM = 42.195
_RACE_DISTANCE_TOLERANCE_KM = 1.5
_ROUTE_SPEED_STOPS = [
    (60, 126, 181),
    (78, 161, 111),
    (232, 169, 66),
    (204, 86, 72),
]
_ROUTE_QUALITY = {
    "archive": {"limit": 360, "raceLimit": 1200, "width": 320, "height": 190, "pad": 18},
    "detail": {"limit": 900, "raceLimit": 1200, "width": 640, "height": 380, "pad": 36},
    "zoom": {"limit": 1800, "raceLimit": 1800, "width": 1440, "height": 860, "pad": 56},
}


def _connect(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return bool(row)


def _rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, args).fetchall()]


def _one(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row else None


def _since(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _safe_file_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "activity")).strip("._") or "activity"


def _to_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _activity_derived(activity: dict[str, Any], laps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    laps = laps or []
    distance_m = _to_float(activity.get("distance_m"))
    duration_s = _to_float(activity.get("duration_s"))
    moving_duration_s = _to_float(activity.get("moving_duration_s"))
    pace_s_per_km = _to_float(activity.get("avg_pace_s_per_km"))
    if distance_m > 0 and duration_s > 0:
        pace_s_per_km = duration_s / (distance_m / 1000.0)
    return {
        "distanceKm": round(distance_m / 1000.0, 2),
        "durationMin": round(duration_s / 60.0, 1),
        "movingDurationMin": round(moving_duration_s / 60.0, 1) if moving_duration_s else None,
        "paceSecPerKm": round(pace_s_per_km, 1) if pace_s_per_km else None,
        "lapCount": len(laps),
        "elevationGainM": round(_to_float(activity.get("elevation_gain_m")), 1),
    }


def _record_number(row: dict[str, Any], key: str) -> float:
    return _to_float(row.get(key))


def _record_distance_m(row: dict[str, Any]) -> float:
    return _record_number(row, "distance_m") or _record_number(row, "distance_km") * 1000.0


_SEMICIRCLE_TO_DEGREES = 180.0 / 2147483648.0


def _normalize_route_coordinate(value: Any, axis: str) -> tuple[float | None, str]:
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return None, "missing"
    if not math.isfinite(raw) or raw == 0:
        return None, "invalid"
    limit = 90.0 if axis == "lat" else 180.0
    if abs(raw) <= limit:
        return raw, "degrees"
    converted = raw * _SEMICIRCLE_TO_DEGREES
    if math.isfinite(converted) and abs(converted) <= limit:
        return converted, "semicircles"
    return None, "invalid"


def _haversine_m(a: dict[str, Any], b: dict[str, Any]) -> float:
    lat1 = math.radians(float(a["lat"]))
    lat2 = math.radians(float(b["lat"]))
    dlat = lat2 - lat1
    dlon = math.radians(float(b["lon"]) - float(a["lon"]))
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371000.0 * 2 * math.atan2(math.sqrt(h), math.sqrt(max(0.0, 1.0 - h)))


def _route_speed_limit_mps(activity: dict[str, Any]) -> float:
    sport_type = str(activity.get("sport_type") or "").lower()
    if "cycling" in sport_type or "bike" in sport_type:
        return 35.0
    if "walking" in sport_type or "hiking" in sport_type:
        return 8.0
    if "running" in sport_type or "run" in sport_type:
        return 12.0
    return 20.0


def _route_bounds(points: list[dict[str, Any]]) -> dict[str, float] | None:
    if not points:
        return None
    lats = [float(point["lat"]) for point in points]
    lons = [float(point["lon"]) for point in points]
    return {
        "minLat": min(lats),
        "maxLat": max(lats),
        "minLon": min(lons),
        "maxLon": max(lons),
    }


def _route_bbox_diagonal_m(bounds: dict[str, float] | None) -> float:
    if not bounds:
        return 0.0
    return _haversine_m(
        {"lat": bounds["minLat"], "lon": bounds["minLon"]},
        {"lat": bounds["maxLat"], "lon": bounds["maxLon"]},
    )


def _project_route_points(points: list[dict[str, Any]]) -> list[tuple[float, float]]:
    if not points:
        return []
    mean_lat = math.radians(sum(float(point["lat"]) for point in points) / len(points))
    origin_lat = float(points[0]["lat"])
    origin_lon = float(points[0]["lon"])
    meters_per_lat = 111320.0
    meters_per_lon = max(1.0, 111320.0 * math.cos(mean_lat))
    return [
        ((float(point["lon"]) - origin_lon) * meters_per_lon, (float(point["lat"]) - origin_lat) * meters_per_lat)
        for point in points
    ]


def _perpendicular_distance_m(point: tuple[float, float], start: tuple[float, float], end: tuple[float, float]) -> float:
    x, y = point
    x1, y1 = start
    x2, y2 = end
    dx = x2 - x1
    dy = y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(x - x1, y - y1)
    return abs(dy * x - dx * y + x2 * y1 - y2 * x1) / math.hypot(dx, dy)


def _rdp_indexes(projected: list[tuple[float, float]], epsilon_m: float) -> set[int]:
    if len(projected) <= 2:
        return set(range(len(projected)))
    keep = {0, len(projected) - 1}
    stack = [(0, len(projected) - 1)]
    while stack:
        start, end = stack.pop()
        if end - start <= 1:
            continue
        start_point = projected[start]
        end_point = projected[end]
        max_distance = -1.0
        max_index = start
        for index in range(start + 1, end):
            distance = _perpendicular_distance_m(projected[index], start_point, end_point)
            if distance > max_distance:
                max_distance = distance
                max_index = index
        if max_distance > epsilon_m:
            keep.add(max_index)
            stack.append((start, max_index))
            stack.append((max_index, end))
    return keep


def _distance_thin_route(points: list[dict[str, Any]], target_limit: int) -> list[dict[str, Any]]:
    if len(points) <= target_limit:
        return points
    path_m = sum(_haversine_m(a, b) for a, b in zip(points, points[1:]))
    interval_m = max(8.0, path_m / max(1, target_limit - 1))
    output = [points[0]]
    last = points[0]
    for point in points[1:-1]:
        if _haversine_m(last, point) >= interval_m:
            output.append(point)
            last = point
    if output[-1] != points[-1]:
        output.append(points[-1])
    return output


def _rdp_simplify_route(points: list[dict[str, Any]], target_limit: int) -> list[dict[str, Any]]:
    if len(points) <= target_limit:
        return points
    projected = _project_route_points(points)
    epsilon_m = 3.0
    keep = _rdp_indexes(projected, epsilon_m)
    while len(keep) > target_limit and epsilon_m < 250.0:
        epsilon_m *= 1.5
        keep = _rdp_indexes(projected, epsilon_m)
    simplified = [points[index] for index in sorted(keep)]
    if len(simplified) > target_limit:
        simplified = _distance_thin_route(simplified, target_limit)
    return simplified


def _route_display_limit(points: list[dict[str, Any]], requested_limit: int, bounds: dict[str, float] | None) -> tuple[int, bool, bool]:
    total_distance_m = max((_to_float(point.get("distance_m")) for point in points), default=0.0)
    diagonal_m = _route_bbox_diagonal_m(bounds)
    small_loop = total_distance_m >= 3000 and 0 < diagonal_m <= 1200
    high_precision = requested_limit >= 1000
    if high_precision:
        interval_m = 10.0 if small_loop else 12.0
        max_points = 5000 if not small_loop else 4200
        return max(requested_limit, min(max_points, int(math.ceil(total_distance_m / interval_m)))), small_loop, True
    if small_loop:
        interval_m = 35.0
        max_points = 900
        return max(requested_limit, min(max_points, int(math.ceil(total_distance_m / interval_m)))), True, False
    return requested_limit, False, False


def _processed_route_points(records: list[dict[str, Any]], activity: dict[str, Any], limit: int) -> dict[str, Any]:
    raw_points: list[dict[str, Any]] = []
    coordinate_sources: set[str] = set()
    invalid_points = 0
    for index, row in enumerate(records):
        lat, lat_source = _normalize_route_coordinate(row.get("latitude"), "lat")
        lon, lon_source = _normalize_route_coordinate(row.get("longitude"), "lon")
        if lat is None or lon is None:
            invalid_points += 1
            continue
        coordinate_sources.update(source for source in [lat_source, lon_source] if source not in {"missing", "invalid"})
        raw_points.append({
            "lat": lat,
            "lon": lon,
            "elapsed_s": _record_number(row, "elapsed_s"),
            "distance_m": _record_distance_m(row),
            "speed_mps": _record_number(row, "speed_mps"),
            "index": index,
        })
    if len(raw_points) > 1:
        elapsed_values = [point["elapsed_s"] for point in raw_points if point["elapsed_s"] > 0]
        distance_values = [point["distance_m"] for point in raw_points if point["distance_m"] > 0]
        elapsed_regressed = any(b < a for a, b in zip(elapsed_values, elapsed_values[1:]))
        distance_regressed = any(b < a for a, b in zip(distance_values, distance_values[1:]))
        if elapsed_regressed:
            raw_points.sort(key=lambda point: (point["elapsed_s"] or float("inf"), point["index"]))
        elif distance_regressed and len(distance_values) >= max(2, len(raw_points) // 2):
            raw_points.sort(key=lambda point: (point["distance_m"] or float("inf"), point["index"]))
    cleaned: list[dict[str, Any]] = []
    dropped_outliers = 0
    max_speed = _route_speed_limit_mps(activity)
    for point in raw_points:
        if cleaned:
            previous = cleaned[-1]
            jump_m = _haversine_m(previous, point)
            elapsed_delta = point["elapsed_s"] - previous["elapsed_s"] if point["elapsed_s"] and previous["elapsed_s"] else 0.0
            distance_delta = point["distance_m"] - previous["distance_m"] if point["distance_m"] and previous["distance_m"] else 0.0
            if distance_delta < -30:
                dropped_outliers += 1
                continue
            if elapsed_delta > 0 and jump_m > 80 and (jump_m / elapsed_delta) > max_speed:
                dropped_outliers += 1
                continue
            if jump_m > 900 and (distance_delta <= 0 or distance_delta < jump_m * 0.35):
                dropped_outliers += 1
                continue
            if elapsed_delta <= 0 and distance_delta <= 0 and jump_m > 1500:
                dropped_outliers += 1
                continue
        cleaned.append(point)
    bounds = _route_bounds(cleaned)
    display_limit, small_loop, high_precision = _route_display_limit(cleaned, limit, bounds)
    simplified = _distance_thin_route(cleaned, display_limit) if small_loop or high_precision else _rdp_simplify_route(cleaned, display_limit)
    output_points = []
    previous_point: dict[str, Any] | None = None
    for point in simplified:
        speed_mps = _to_float(point.get("speed_mps"))
        if not speed_mps and previous_point:
            elapsed_delta = _to_float(point.get("elapsed_s")) - _to_float(previous_point.get("elapsed_s"))
            distance_delta = _to_float(point.get("distance_m")) - _to_float(previous_point.get("distance_m"))
            if elapsed_delta > 0 and distance_delta > 0:
                speed_mps = distance_delta / elapsed_delta
        payload = {"lat": round(point["lat"], 6), "lon": round(point["lon"], 6)}
        if speed_mps > 0:
            payload["speedMps"] = round(speed_mps, 3)
        output_points.append(payload)
        previous_point = point
    return {
        "available": len(output_points) >= 2,
        "points": output_points,
        "bounds": _route_bounds(output_points),
        "rawPoints": len(records),
        "validPoints": len(cleaned),
        "invalidPoints": invalid_points,
        "droppedOutliers": dropped_outliers,
        "simplifiedPoints": len(output_points),
        "requestedLimit": limit,
        "displayLimit": display_limit,
        "smallLoopRoute": small_loop,
        "highPrecisionRoute": high_precision,
        "coordinateSource": "+".join(sorted(coordinate_sources)) or "unknown",
    }


def _route_cache_path(settings: Settings, activity: dict[str, Any], fit_file: Path, limit: int) -> Path:
    try:
        stat = fit_file.stat()
        fingerprint = f"{fit_file.resolve()}:{stat.st_size}:{stat.st_mtime_ns}:{limit}:{_ROUTE_CACHE_VERSION}"
    except OSError:
        fingerprint = f"{fit_file}:{limit}:{_ROUTE_CACHE_VERSION}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:20]
    safe_id = _safe_file_part(str(activity.get("activity_id") or fit_file.stem or "activity"))
    return settings.runtime_dir / "route-cache" / f"{safe_id}-{digest}.json"


def _read_route_cache(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if payload.get("cacheVersion") != _ROUTE_CACHE_VERSION:
        return None
    route = payload.get("route")
    return route if isinstance(route, dict) else None


def _write_route_cache(path: Path, route: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"cacheVersion": _ROUTE_CACHE_VERSION, "route": route}, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
    except Exception:
        return


def _weighted_average(values: list[tuple[float, float]]) -> float | None:
    usable = [(value, weight if weight > 0 else 1.0) for value, weight in values if value > 0]
    total = sum(weight for _, weight in usable)
    if not usable or total <= 0:
        return None
    return round(sum(value * weight for value, weight in usable) / total, 1)


def _activity_record_rows(settings: Settings, activity: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fit_file = _activity_fit_file(settings, activity)
    if not fit_file:
        return [], {"available": False, "reason": "FIT file not found"}
    rows, meta = parse_fit_record_rows(fit_file)
    return rows, meta


def _record_intervals(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    for row in records:
        current = {
            "elapsed_s": _record_number(row, "elapsed_s"),
            "distance_m": _record_distance_m(row),
            "altitude_m": _record_number(row, "altitude_m"),
            "row": row,
        }
        if previous is not None:
            duration_s = max(0.0, current["elapsed_s"] - previous["elapsed_s"])
            distance_m = max(0.0, current["distance_m"] - previous["distance_m"])
            if duration_s > 0 and distance_m > 0:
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


def _empty_split_bucket(index: int, split_m: float) -> dict[str, Any]:
    return {
        "index": index,
        "splitM": split_m,
        "distanceM": 0.0,
        "durationS": 0.0,
        "elevationGainM": 0.0,
        "hr": [],
        "cadence": [],
        "power": [],
        "temperature": [],
    }


def _split_bucket_payload(bucket: dict[str, Any], total_distance_m: float, split_m: float, label_prefix: str) -> dict[str, Any]:
    distance_m = float(bucket["distanceM"])
    duration_s = float(bucket["durationS"])
    pace = duration_s / (distance_m / 1000.0) if distance_m > 0 and duration_s > 0 else None
    cumulative_m = min(total_distance_m, bucket["index"] * split_m)
    if label_prefix.upper() == "KM":
        label = f"{bucket['index']} KM"
    elif label_prefix == "圈":
        label = f"第 {bucket['index']} 圈"
    else:
        label = f"{label_prefix}{bucket['index']}"
    return {
        "index": bucket["index"],
        "label": label,
        "distanceM": round(distance_m, 1),
        "distanceKm": round(distance_m / 1000.0, 3),
        "durationS": round(duration_s, 1),
        "paceSecPerKm": round(pace, 1) if pace else None,
        "avgHr": _weighted_average(bucket["hr"]),
        "avgCadence": _weighted_average(bucket["cadence"]),
        "avgPower": _weighted_average(bucket["power"]),
        "avgTemp": _weighted_average(bucket["temperature"]),
        "elevationGainM": round(float(bucket["elevationGainM"]), 1),
        "cumulativeDistanceKm": round(cumulative_m / 1000.0, 2),
        "progressPct": round(min(100.0, (cumulative_m / total_distance_m) * 100.0), 1) if total_distance_m > 0 else 0,
    }


def _record_splits(records: list[dict[str, Any]], split_m: float, label_prefix: str) -> list[dict[str, Any]]:
    buckets: dict[int, dict[str, Any]] = {}
    total_distance_m = max((_record_distance_m(row) for row in records), default=0.0)
    for interval in _record_intervals(records):
        start = interval["start_distance_m"]
        end = interval["end_distance_m"]
        distance = interval["distance_m"]
        cursor = start
        while cursor < end:
            index = max(1, int(math.floor(cursor / split_m)) + 1)
            boundary = min(end, index * split_m)
            segment_distance = max(0.0, boundary - cursor)
            if segment_distance <= 0:
                break
            ratio = segment_distance / distance if distance > 0 else 0.0
            segment_duration = interval["duration_s"] * ratio
            bucket = buckets.setdefault(index, _empty_split_bucket(index, split_m))
            row = interval["row"]
            weight = segment_duration or segment_distance or 1.0
            bucket["distanceM"] += segment_distance
            bucket["durationS"] += segment_duration
            bucket["elevationGainM"] += interval["altitude_gain_m"] * ratio
            bucket["hr"].append((_record_number(row, "heart_rate"), weight))
            bucket["cadence"].append((_record_number(row, "cadence"), weight))
            bucket["power"].append((_record_number(row, "power_w"), weight))
            bucket["temperature"].append((_record_number(row, "temperature_c"), weight))
            cursor = boundary
    return [
        _split_bucket_payload(bucket, total_distance_m, split_m, label_prefix)
        for _, bucket in sorted(buckets.items())
    ]


def _cumulative_series(records: list[dict[str, Any]], limit: int = 80) -> list[dict[str, Any]]:
    if not records:
        return []
    step = max(1, math.ceil(len(records) / limit))
    series = []
    for row in records[::step]:
        series.append({
            "elapsedS": round(_record_number(row, "elapsed_s"), 1),
            "distanceKm": round(_record_distance_m(row) / 1000.0, 3),
            "heartRate": int(_record_number(row, "heart_rate")) if _record_number(row, "heart_rate") else None,
            "paceSecPerKm": round(_record_number(row, "pace_sec_per_km"), 1) if _record_number(row, "pace_sec_per_km") else None,
        })
    if records and series[-1]["distanceKm"] != round(_record_distance_m(records[-1]) / 1000.0, 3):
        row = records[-1]
        series.append({
            "elapsedS": round(_record_number(row, "elapsed_s"), 1),
            "distanceKm": round(_record_distance_m(row) / 1000.0, 3),
            "heartRate": int(_record_number(row, "heart_rate")) if _record_number(row, "heart_rate") else None,
            "paceSecPerKm": round(_record_number(row, "pace_sec_per_km"), 1) if _record_number(row, "pace_sec_per_km") else None,
        })
    return series


def _record_visual_payload(settings: Settings, activity: dict[str, Any]) -> dict[str, Any]:
    records, meta = _activity_record_rows(settings, activity)
    total_distance_m = max((_record_distance_m(row) for row in records), default=0.0)
    return {
        "meta": {**meta, "distanceM": round(total_distance_m, 1)},
        "trackSummary": {
            "standardLapM": 400,
            "estimatedLaps": round(total_distance_m / 400.0, 2) if total_distance_m else 0,
            "completedLaps": int(total_distance_m // 400) if total_distance_m else 0,
            "partialLapM": round(total_distance_m % 400, 1) if total_distance_m else 0,
        },
        "trackSplits": _record_splits(records, 400.0, "圈"),
        "kmSplits": _record_splits(records, 1000.0, "KM"),
        "cumulativeSeries": _cumulative_series(records),
    }


def _route_points(settings: Settings, activity: dict[str, Any], limit: int = 120) -> dict[str, Any]:
    fit_file = _activity_fit_file(settings, activity)
    if not fit_file:
        return {"available": False, "points": [], "bounds": None, "records": {"available": False, "reason": "FIT file not found"}, "cache": {"hit": False}}
    cache_path = _route_cache_path(settings, activity, fit_file, limit)
    cached = _read_route_cache(cache_path)
    if cached:
        cache = dict(cached.get("cache") or {})
        return {**cached, "cache": {**cache, "hit": True, "path": cache_path.name}}
    records, meta = parse_fit_record_rows(fit_file)
    route = _processed_route_points(records, activity, limit)
    payload = {**route, "records": meta, "cache": {"hit": False, "path": cache_path.name}}
    _write_route_cache(cache_path, payload)
    return payload


def _route_quality_config(quality: str) -> dict[str, int]:
    return _ROUTE_QUALITY.get(quality, _ROUTE_QUALITY["detail"])


def _route_limit_for_quality(activity: dict[str, Any], quality: str) -> int:
    config = _route_quality_config(quality)
    profile = activity.get("profile") or _race_profile(activity)
    return int(config["raceLimit"] if profile.get("isRace") else config["limit"])


def _route_color(ratio: float) -> str:
    ratio = max(0.0, min(1.0, ratio))
    scaled = ratio * (len(_ROUTE_SPEED_STOPS) - 1)
    index = min(len(_ROUTE_SPEED_STOPS) - 2, int(math.floor(scaled)))
    t = scaled - index
    a = _ROUTE_SPEED_STOPS[index]
    b = _ROUTE_SPEED_STOPS[index + 1]
    mixed = tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))
    return f"rgb({mixed[0]},{mixed[1]},{mixed[2]})"


def _route_speed_bucket(speed_mps: float, min_speed: float, max_speed: float, bucket_count: int = 6) -> tuple[int, str]:
    if max_speed <= min_speed or speed_mps <= 0:
        bucket = bucket_count // 2
    else:
        ratio = (speed_mps - min_speed) / (max_speed - min_speed)
        bucket = max(0, min(bucket_count - 1, int(round(ratio * (bucket_count - 1)))))
    ratio = bucket / max(1, bucket_count - 1)
    return bucket, _route_color(ratio)


def _project_route_for_render(points: list[dict[str, Any]], width: int, height: int, pad: int) -> list[dict[str, float]]:
    usable = [
        {"lat": _to_float(point.get("lat")), "lon": _to_float(point.get("lon")), "speedMps": _to_float(point.get("speedMps"))}
        for point in points
    ]
    usable = [point for point in usable if point["lat"] and point["lon"]]
    if len(usable) < 2:
        return []
    mean_lat = sum(point["lat"] for point in usable) / len(usable)
    origin = usable[0]
    meters_per_lon = max(1.0, 111320.0 * math.cos(math.radians(mean_lat)))
    meters = [
        {
            "x": (point["lon"] - origin["lon"]) * meters_per_lon,
            "y": (point["lat"] - origin["lat"]) * 111320.0,
            "speedMps": point["speedMps"],
        }
        for point in usable
    ]
    xs = [point["x"] for point in meters]
    ys = [point["y"] for point in meters]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(1.0, max_x - min_x)
    span_y = max(1.0, max_y - min_y)
    scale = min((width - pad * 2) / span_x, (height - pad * 2) / span_y)
    draw_w = span_x * scale
    draw_h = span_y * scale
    offset_x = (width - draw_w) / 2
    offset_y = (height + draw_h) / 2
    return [
        {
            "x": round(offset_x + (point["x"] - min_x) * scale, 2),
            "y": round(offset_y - (point["y"] - min_y) * scale, 2),
            "speedMps": round(point["speedMps"], 3) if point["speedMps"] else 0.0,
        }
        for point in meters
    ]


def _svg_number(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _svg_smooth_path(points: list[dict[str, float]]) -> str:
    if len(points) < 2:
        return ""
    if len(points) < 3:
        return "".join(("M" if index == 0 else "L") + _svg_number(point["x"]) + " " + _svg_number(point["y"]) for index, point in enumerate(points))
    path = "M" + _svg_number(points[0]["x"]) + " " + _svg_number(points[0]["y"])
    for index in range(1, len(points) - 1):
        current = points[index]
        following = points[index + 1]
        end_x = (current["x"] + following["x"]) / 2
        end_y = (current["y"] + following["y"]) / 2
        path += "Q" + _svg_number(current["x"]) + " " + _svg_number(current["y"]) + " " + _svg_number(end_x) + " " + _svg_number(end_y)
    last = points[-1]
    return path + "L" + _svg_number(last["x"]) + " " + _svg_number(last["y"])


def _route_svg_speed_paths(points: list[dict[str, float]]) -> tuple[list[dict[str, str]], dict[str, float | bool]]:
    speeds = [point["speedMps"] for point in points if point.get("speedMps", 0) > 0]
    min_speed = min(speeds) if speeds else 0.0
    max_speed = max(speeds) if speeds else 0.0
    grouped: dict[int, dict[str, Any]] = {}
    if len(points) < 3:
        segments = []
        for index, point in enumerate(points[1:], start=1):
            previous = points[index - 1]
            speed = point.get("speedMps") or previous.get("speedMps") or 0.0
            bucket, color = _route_speed_bucket(speed, min_speed, max_speed)
            segments.append((bucket, color, "M" + _svg_number(previous["x"]) + " " + _svg_number(previous["y"]) + "L" + _svg_number(point["x"]) + " " + _svg_number(point["y"])))
    else:
        segments = []
        for index in range(1, len(points) - 1):
            previous = points[index - 1]
            point = points[index]
            following = points[index + 1]
            start_x = (previous["x"] + point["x"]) / 2
            start_y = (previous["y"] + point["y"]) / 2
            end_x = (point["x"] + following["x"]) / 2
            end_y = (point["y"] + following["y"]) / 2
            bucket, color = _route_speed_bucket(point.get("speedMps") or 0.0, min_speed, max_speed)
            path = (
                "M" + _svg_number(start_x) + " " + _svg_number(start_y)
                + "Q" + _svg_number(point["x"]) + " " + _svg_number(point["y"]) + " " + _svg_number(end_x) + " " + _svg_number(end_y)
            )
            segments.append((bucket, color, path))
    for bucket, color, path in segments:
        if bucket not in grouped:
            grouped[bucket] = {"color": color, "path": []}
        grouped[bucket]["path"].append(path)
    return [
        {"color": item["color"], "path": "".join(item["path"])}
        for _, item in sorted(grouped.items())
        if item["path"]
    ], {"available": bool(speeds), "minMps": round(min_speed, 3), "maxMps": round(max_speed, 3)}


def _route_grid_path(width: int, height: int) -> str:
    x_lines = [40, 100, 160, 220, 280] if width <= 360 else [90, 180, 270, 360, 450, 540, 630]
    parts = [f"M{x} 0V{height}" for x in x_lines if x < width]
    parts.extend([f"M0 {_svg_number(height * ratio)}H{width}" for ratio in (0.25, 0.5, 0.75)])
    return "".join(parts)


def _route_render_cache_path(settings: Settings, activity: dict[str, Any], fit_file: Path, quality: str, width: int, height: int, limit: int) -> Path:
    try:
        stat = fit_file.stat()
        fingerprint = f"{fit_file.resolve()}:{stat.st_size}:{stat.st_mtime_ns}:{quality}:{width}x{height}:{limit}:{_ROUTE_RENDER_VERSION}:{_ROUTE_CACHE_VERSION}"
    except OSError:
        fingerprint = f"{fit_file}:{quality}:{width}x{height}:{limit}:{_ROUTE_RENDER_VERSION}:{_ROUTE_CACHE_VERSION}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:20]
    safe_id = _safe_file_part(str(activity.get("activity_id") or fit_file.stem or "activity"))
    return settings.runtime_dir / "route-cache" / f"{safe_id}-{quality}-{width}x{height}-{digest}.render.json"


def _read_json_cache(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) and payload.get("renderVersion") == _ROUTE_RENDER_VERSION else None


def _write_json_cache(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
    except Exception:
        return


def _route_render_payload(settings: Settings, activity: dict[str, Any], route: dict[str, Any], quality: str) -> dict[str, Any] | None:
    points = route.get("points") or []
    if not route.get("available") or len(points) < 2:
        return None
    config = _route_quality_config(quality)
    width = int(config["width"])
    height = int(config["height"])
    pad = int(config["pad"])
    limit = int(route.get("requestedLimit") or _route_limit_for_quality(activity, quality))
    fit_file = _activity_fit_file(settings, activity)
    cache_path = _route_render_cache_path(settings, activity, fit_file, quality, width, height, limit) if fit_file else None
    if cache_path:
        cached = _read_json_cache(cache_path)
        if cached and isinstance(cached.get("render"), dict):
            render = cached["render"]
            render["cache"] = {"hit": True, "path": cache_path.name}
            return render
    projected = _project_route_for_render(points, width, height, pad)
    if len(projected) < 2:
        return None
    speed_paths, speed_range = _route_svg_speed_paths(projected)
    render = {
        "type": "svg",
        "quality": quality,
        "width": width,
        "height": height,
        "viewBox": f"0 0 {width} {height}",
        "gridPath": _route_grid_path(width, height),
        "shadowPath": _svg_smooth_path(projected),
        "speedPaths": speed_paths,
        "speedRange": speed_range,
        "start": {"x": projected[0]["x"], "y": projected[0]["y"]},
        "end": {"x": projected[-1]["x"], "y": projected[-1]["y"]},
        "pointCount": len(points),
        "cache": {"hit": False, "path": cache_path.name if cache_path else None},
    }
    if cache_path:
        _write_json_cache(cache_path, {"renderVersion": _ROUTE_RENDER_VERSION, "render": render})
    return render


def _route_public_payload(route: dict[str, Any], *, include_points: bool = False) -> dict[str, Any]:
    payload = {key: value for key, value in route.items() if include_points or key != "points"}
    payload["pointCount"] = len(route.get("points") or [])
    if not include_points:
        payload.pop("records", None)
    return payload


def _activity_by_id(settings: Settings, activity_id: str) -> dict[str, Any] | None:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return None
    try:
        if not _table_exists(conn, "activities"):
            return None
        return _one(conn, "SELECT * FROM activities WHERE activity_id = ?", (activity_id,))
    finally:
        conn.close()


def _activity_route_payload(settings: Settings, activity: dict[str, Any], quality: str = "detail") -> dict[str, Any]:
    quality = quality if quality in _ROUTE_QUALITY else "detail"
    limit = _route_limit_for_quality(activity, quality)
    route = _route_points(settings, activity, limit=limit)
    render = _route_render_payload(settings, activity, route, quality)
    payload = _route_public_payload(route)
    if render:
        payload["render"] = render
    return payload


def activity_route_payload(settings: Settings, activity_id: str, quality: str = "zoom") -> dict[str, Any] | None:
    activity = _activity_by_id(settings, activity_id)
    if not activity:
        return None
    return _activity_route_payload(settings, activity, quality)


def _route_thumbnail_cache_path(settings: Settings, activity: dict[str, Any], fit_file: Path, quality: str, width: int, height: int, limit: int) -> Path:
    try:
        stat = fit_file.stat()
        fingerprint = f"{fit_file.resolve()}:{stat.st_size}:{stat.st_mtime_ns}:{quality}:{width}x{height}:{limit}:png:{_ROUTE_RENDER_VERSION}:{_ROUTE_CACHE_VERSION}"
    except OSError:
        fingerprint = f"{fit_file}:{quality}:{width}x{height}:{limit}:png:{_ROUTE_RENDER_VERSION}:{_ROUTE_CACHE_VERSION}"
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:20]
    safe_id = _safe_file_part(str(activity.get("activity_id") or fit_file.stem or "activity"))
    return settings.runtime_dir / "route-cache" / f"{safe_id}-{quality}-{width}x{height}-{digest}.png"


def _draw_route_thumbnail(path: Path, route: dict[str, Any], width: int, height: int, pad: int) -> bool:
    points = route.get("points") or []
    projected = _project_route_for_render(points, width, height, pad)
    if len(projected) < 2:
        return False
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return False
    scale = 4
    image = Image.new("RGB", (width * scale, height * scale), "#fbf6ec")
    draw = ImageDraw.Draw(image)
    radius = 18 * scale
    draw.rounded_rectangle((0, 0, width * scale - 1, height * scale - 1), radius=radius, fill="#fbf6ec")
    grid = "#eadfc9"
    for x in ([40, 100, 160, 220, 280] if width <= 360 else [90, 180, 270, 360, 450, 540, 630]):
        if x < width:
            draw.line((x * scale, 0, x * scale, height * scale), fill=grid, width=1 * scale)
    for ratio in (0.25, 0.5, 0.75):
        y = height * ratio * scale
        draw.line((0, y, width * scale, y), fill=grid, width=1 * scale)
    xy = [(point["x"] * scale, point["y"] * scale) for point in projected]
    draw.line(xy, fill="#d8d0c3", width=6 * scale, joint="curve")
    speeds = [point["speedMps"] for point in projected if point.get("speedMps", 0) > 0]
    min_speed = min(speeds) if speeds else 0.0
    max_speed = max(speeds) if speeds else 0.0
    for previous, point in zip(projected, projected[1:]):
        speed = point.get("speedMps") or previous.get("speedMps") or 0.0
        _, color = _route_speed_bucket(speed, min_speed, max_speed)
        draw.line((previous["x"] * scale, previous["y"] * scale, point["x"] * scale, point["y"] * scale), fill=color, width=3 * scale)
    start = projected[0]
    end = projected[-1]
    for point, fill, r in [(start, "#5b7f96", 4), (end, "#b87934", 5)]:
        x, y = point["x"] * scale, point["y"] * scale
        draw.ellipse((x - r * scale, y - r * scale, x + r * scale, y + r * scale), fill=fill, outline="#ffffff", width=max(1, scale))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG", optimize=True)
    path.chmod(0o600)
    return True


def activity_route_thumbnail_file(settings: Settings, activity_id: str, quality: str = "archive") -> Path | None:
    activity = _activity_by_id(settings, activity_id)
    if not activity:
        return None
    quality = quality if quality in _ROUTE_QUALITY else "archive"
    config = _route_quality_config(quality)
    width = int(config["width"])
    height = int(config["height"])
    pad = int(config["pad"])
    limit = _route_limit_for_quality(activity, quality)
    fit_file = _activity_fit_file(settings, activity)
    if not fit_file:
        return None
    path = _route_thumbnail_cache_path(settings, activity, fit_file, quality, width, height, limit)
    if path.exists():
        return path
    route = _route_points(settings, activity, limit=limit)
    if not route.get("available"):
        return None
    return path if _draw_route_thumbnail(path, route, width, height, pad) else None


def _route_thumbnail_url(activity: dict[str, Any], quality: str = "archive") -> str | None:
    activity_id = str(activity.get("activity_id") or "")
    if not activity_id:
        return None
    return f"/api/activities/{activity_id}/route-thumbnail.png?quality={quality}&v={_ROUTE_RENDER_VERSION}"


def _race_profile(activity: dict[str, Any]) -> dict[str, Any]:
    name = str(activity.get("name") or "")
    lower = name.lower()
    derived = activity.get("derived") or _activity_derived(activity)
    distance = float(derived.get("distanceKm") or 0)
    race_terms = ["比赛", "赛事", "竞赛", "race", "marathon", "马拉松", "越野赛", "trail race"]
    training_terms = ["备赛", "训练", "LSD", "lsd", "长距离跑", "基础训练"]
    is_race = any(term in lower or term in name for term in race_terms) and not any(term in name or term in lower for term in training_terms)
    is_half_distance = _HALF_MARATHON_KM <= distance <= (_HALF_MARATHON_KM + _RACE_DISTANCE_TOLERANCE_KM)
    is_full_distance = _MARATHON_KM <= distance <= (_MARATHON_KM + _RACE_DISTANCE_TOLERANCE_KM)
    category = "training"
    label = "训练"
    if is_half_distance:
        category = "half-marathon"
        label = "半程马拉松"
        is_race = True
    if is_full_distance:
        category = "marathon"
        label = "马拉松"
        is_race = True
    if is_race and category == "training":
        category = "race"
        label = "比赛"
    if not is_race and distance >= 15:
        category = "long-run"
        label = "长距离训练"
    return {
        "category": category,
        "label": label,
        "isRace": is_race,
        "isHalfMarathonDistance": is_half_distance,
        "isMarathonDistance": is_full_distance,
        "isRecordCandidate": is_race or distance >= 15,
    }


def _metric_values(rows: list[dict[str, Any]], key: str) -> list[float]:
    values = []
    for row in rows:
        value = _to_float(row.get(key))
        if value:
            values.append(value)
    return values


def _mean_values(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _stddev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = _mean_values(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def _pace_cv_pct(rows: list[dict[str, Any]]) -> float:
    paces = _metric_values(rows, "paceSecPerKm")
    mean = _mean_values(paces)
    return round((_stddev(paces) / mean) * 100.0, 2) if mean else 0.0


def _half_avg(rows: list[dict[str, Any]], key: str, start: int, end: int) -> float:
    scoped = rows[start:end]
    return _mean_values(_metric_values(scoped, key))


def _hr_decoupling_pct(rows: list[dict[str, Any]]) -> float | None:
    usable = [row for row in rows if _to_float(row.get("paceSecPerKm")) and _to_float(row.get("avgHr"))]
    if len(usable) < 4:
        return None
    mid = len(usable) // 2
    first_pace = _half_avg(usable, "paceSecPerKm", 0, mid)
    second_pace = _half_avg(usable, "paceSecPerKm", mid, len(usable))
    first_hr = _half_avg(usable, "avgHr", 0, mid)
    second_hr = _half_avg(usable, "avgHr", mid, len(usable))
    if not all([first_pace, second_pace, first_hr, second_hr]):
        return None
    first_speed = 1000.0 / first_pace
    second_speed = 1000.0 / second_pace
    if not first_speed or not second_speed:
        return None
    first_ratio = first_hr / first_speed
    second_ratio = second_hr / second_speed
    return round(((second_ratio / first_ratio) - 1.0) * 100.0, 1) if first_ratio else None


def _intensity_distribution(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    zones = [
        ("recovery", "恢复", 0, 145),
        ("aerobic", "有氧", 145, 155),
        ("tempo", "节奏", 155, 165),
        ("threshold", "阈值", 165, 175),
        ("high", "高强度", 175, 999),
    ]
    total_duration = sum(_to_float(row.get("durationS")) for row in rows)
    output = []
    for key, label, low, high in zones:
        seconds = sum(
            _to_float(row.get("durationS"))
            for row in rows
            if low <= _to_float(row.get("avgHr")) < high
        )
        output.append({
            "key": key,
            "label": label,
            "durationS": round(seconds, 1),
            "percent": round((seconds / total_duration) * 100.0, 1) if total_duration else 0.0,
        })
    return output


def _performance_analysis_payload(activity: dict[str, Any], visuals: dict[str, Any], laps: list[dict[str, Any]]) -> dict[str, Any]:
    km_splits = visuals.get("kmSplits") or []
    track_splits = visuals.get("trackSplits") or []
    derived = _activity_derived(activity, laps)
    split_rows = km_splits if len(km_splits) >= 2 else [
        {**lap, **(lap.get("derived") or {})}
        for lap in laps
    ]
    pace_cv = _pace_cv_pct(split_rows)
    paces = _metric_values(split_rows, "paceSecPerKm")
    fastest = min(paces) if paces else 0.0
    slowest = max(paces) if paces else 0.0
    drift = _hr_decoupling_pct(split_rows)
    first_half_pace = _half_avg(split_rows, "paceSecPerKm", 0, max(1, len(split_rows) // 2)) if split_rows else 0.0
    second_half_pace = _half_avg(split_rows, "paceSecPerKm", len(split_rows) // 2, len(split_rows)) if split_rows else 0.0
    avg_hr = _to_float(activity.get("avg_hr") or activity.get("avgHr"))
    duration_min = _to_float(derived.get("durationMin"))
    training_load = round(duration_min * avg_hr / 100.0, 1) if duration_min and avg_hr else 0.0
    stability_score = max(0.0, min(100.0, 100.0 - pace_cv * 5.0)) if pace_cv else 0.0
    intensity = "恢复"
    if avg_hr >= 175:
        intensity = "高强度"
    elif avg_hr >= 165:
        intensity = "阈值"
    elif avg_hr >= 155:
        intensity = "节奏"
    elif avg_hr >= 145:
        intensity = "有氧"
    elif avg_hr:
        intensity = "低强度"
    notes = []
    if pace_cv:
        notes.append("配速稳定性良好" if pace_cv <= 4 else "配速波动偏大，建议关注分段节奏")
    if drift is not None:
        notes.append("心率漂移可控" if drift <= 5 else "后半程心率漂移偏高，可能存在耐力或补给压力")
    if second_half_pace and first_half_pace:
        notes.append("后半程加速完成" if second_half_pace < first_half_pace else "后半程配速下降，建议控制前半程强度")
    if training_load:
        notes.append("训练负荷偏高，注意恢复" if training_load >= 95 else "训练负荷处于可控区间")
    chart_rows = []
    for idx, row in enumerate(split_rows, start=1):
        chart_rows.append({
            "label": row.get("label") or f"{idx}",
            "index": idx,
            "distanceKm": round(_to_float(row.get("distanceKm") or _to_float(row.get("distanceM")) / 1000.0), 3),
            "paceSecPerKm": round(_to_float(row.get("paceSecPerKm")), 1),
            "avgHr": round(_to_float(row.get("avgHr") or row.get("avg_hr")), 1),
            "avgCadence": round(_to_float(row.get("avgCadence") or row.get("avg_cadence")), 1),
            "elevationGainM": round(_to_float(row.get("elevationGainM") or row.get("elevation_gain_m")), 1),
        })
    return {
        "available": bool(split_rows),
        "source": "fit_records" if km_splits or track_splits else "device_laps",
        "summary": {
            "intensity": intensity,
            "trainingLoad": training_load,
            "paceStabilityScore": round(stability_score, 1),
            "paceCvPct": pace_cv,
            "heartRateDriftPct": drift,
            "negativeSplit": bool(second_half_pace and first_half_pace and second_half_pace < first_half_pace),
            "splitCount": len(split_rows),
            "trackLapCount": len(track_splits),
        },
        "metrics": [
            {"label": "训练负荷", "value": training_load, "unit": "AU", "hint": "时长 × 平均心率估算"},
            {"label": "配速稳定性", "value": round(stability_score, 1), "unit": "分", "hint": f"分段 CV {pace_cv}%"},
            {"label": "心率漂移", "value": drift if drift is not None else "", "unit": "%", "hint": "后半程心率/速度变化"},
            {"label": "最快/最慢公里", "value": round(slowest - fastest, 1) if fastest and slowest else "", "unit": "秒", "hint": "公里配速差"},
        ],
        "intensityDistribution": _intensity_distribution(split_rows),
        "splitQuality": {
            "firstHalfPaceSecPerKm": round(first_half_pace, 1) if first_half_pace else None,
            "secondHalfPaceSecPerKm": round(second_half_pace, 1) if second_half_pace else None,
            "fastestPaceSecPerKm": round(fastest, 1) if fastest else None,
            "slowestPaceSecPerKm": round(slowest, 1) if slowest else None,
        },
        "chartRows": chart_rows[:80],
        "notes": notes[:4],
    }


def dashboard_payload(
    settings: Settings,
    *,
    range_type: str | None = None,
    year: int | str | None = None,
    month: int | str | None = None,
    quarter: int | str | None = None,
    week_start: str | None = None,
    include_long_range: bool = False,
    include_view_data: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "databaseExists": settings.activity_db_path.exists(),
        "lastRun": _read_json(settings.last_run_path, {"ok": None}),
        "export": _read_json(settings.activity_export_path, {}),
        "activities": [],
        "activityStats": {},
        "health": {},
        "healthSummary": {},
        "weight": latest_weight_payload(settings),
        "aiAnalysis": latest_ai_analysis(settings),
        "systemStatus": system_status_payload(settings) if include_view_data else {},
        "latestReport": latest_report(settings) if include_view_data else None,
        "mailStatus": load_mail_status(settings),
        "schedule": {"dailyRunTime": settings.daily_run_time},
        "periodOptions": {},
        "selectedRange": {},
        "activityRange": {},
        "healthRange": {},
        "drilldowns": {},
    }
    conn = _connect(settings.activity_db_path)
    if not conn:
        return payload
    try:
        period_options = _period_options(conn)
        selected_range = _selected_range(conn, range_type, year, month, quarter, week_start, period_options)
        range_start = _parse_date(selected_range.get("startDate")) or datetime.now().date()
        range_end = _parse_date(selected_range.get("endDate")) or range_start
        if include_view_data:
            activities = _rows(
                conn,
                """
                SELECT *
                FROM activities
                ORDER BY start_time DESC
                LIMIT 20
                """,
            ) if _table_exists(conn, "activities") else []
            payload["activities"] = [
                {**activity, "derived": _activity_derived(activity)}
                for activity in activities
            ]
        selected_activities = _activities_between(conn, range_start, range_end) if include_view_data else []
        drilldowns = _drilldowns_for_range(conn, range_start, range_end, selected_range) if include_view_data else {}
        if include_view_data:
            payload["activityStats"] = {
                "total": (_one(conn, "SELECT COUNT(*) AS count FROM activities") or {}).get("count", 0)
                if _table_exists(conn, "activities")
                else 0,
                "last7Days": _activity_window(conn, 7),
                "last30Days": _activity_window(conn, 30),
                "rangeSummaries": _activity_range_summaries(conn),
                "rangeSeries": _activity_range_series(conn),
                "bySport": _rows(
                    conn,
                    """
                    SELECT sport_type, COUNT(*) AS count, ROUND(SUM(distance_m) / 1000.0, 2) AS distance_km
                    FROM activities
                    GROUP BY sport_type
                    ORDER BY count DESC
                    """,
                ) if _table_exists(conn, "activities") else [],
                "dailyDistance": _daily_distance(conn, 14),
            }
        payload["health"] = latest_health_payload(conn)
        payload["healthSummary"] = health_summary_payload(conn, 14)
        if include_view_data:
            payload["healthSummaryRanges"] = {
                "14": payload["healthSummary"],
                "30": health_summary_payload(conn, 30),
                "90": health_summary_payload(conn, 90),
                "150": health_summary_payload(conn, 150),
                "all": health_summary_payload(conn, None),
            }
        payload["periodOptions"] = period_options
        payload["selectedRange"] = selected_range
        payload["activityRange"] = {
            "summary": _activity_summary_between(conn, range_start, range_end),
            "series": _activity_series_between(conn, range_start, range_end, selected_range.get("grain") or "day"),
            "bySport": _activity_sports_between(conn, range_start, range_end),
            "activities": selected_activities,
        }
        payload["healthRange"] = health_summary_for_range(conn, range_start, range_end, selected_range.get("label") or "")
        payload["drilldowns"] = drilldowns
        if include_long_range:
            payload["longRangeContext"] = long_range_context(settings, days=120, conn=conn)
    finally:
        conn.close()
    return payload


def _parse_int(value: int | str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _parse_date(value: Any) -> date | None:
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except (TypeError, ValueError):
        return None


def _month_start_end(year: int, month: int) -> tuple[date, date]:
    month = min(12, max(1, month))
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def _quarter_start_end(year: int, quarter: int) -> tuple[date, date]:
    quarter = min(4, max(1, quarter))
    start_month = (quarter - 1) * 3 + 1
    start = date(year, start_month, 1)
    end_month = start_month + 2
    return start, date(year, end_month, monthrange(year, end_month)[1])


def _week_start(value: date) -> date:
    return value - timedelta(days=(value.weekday() + 1) % 7)


def _date_iter(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def _month_iter(start: date, end: date):
    current = date(start.year, start.month, 1)
    last = date(end.year, end.month, 1)
    while current <= last:
        yield current
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)


def _available_dates(conn: sqlite3.Connection) -> list[date]:
    dates: set[date] = set()
    if _table_exists(conn, "activities"):
        for row in _rows(conn, "SELECT substr(start_time, 1, 10) AS date FROM activities WHERE start_time IS NOT NULL"):
            if parsed := _parse_date(row.get("date")):
                dates.add(parsed)
    for table in ["daily_steps", "heart_rate_data", "hrv_data", "sleep_data", "spo2_data", "weight_data"]:
        if not _table_exists(conn, table):
            continue
        for row in _rows(conn, f"SELECT date FROM {table} WHERE date IS NOT NULL"):
            if parsed := _parse_date(row.get("date")):
                dates.add(parsed)
    return sorted(dates)


def _period_options(conn: sqlite3.Connection) -> dict[str, Any]:
    dates = _available_dates(conn)
    today = datetime.now().date()
    latest = dates[-1] if dates else today
    current_month_has_data = any(item.year == today.year and item.month == today.month for item in dates)
    default_anchor = today if current_month_has_data else latest
    months_by_year: dict[str, list[int]] = defaultdict(list)
    quarters_by_year: dict[str, set[int]] = defaultdict(set)
    weeks: dict[str, dict[str, str]] = {}
    for item in dates:
        year_key = str(item.year)
        if item.month not in months_by_year[year_key]:
            months_by_year[year_key].append(item.month)
        quarters_by_year[year_key].add(((item.month - 1) // 3) + 1)
        start = _week_start(item)
        end = start + timedelta(days=6)
        weeks[start.isoformat()] = {
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "label": f"{start.strftime('%m-%d')} 至 {end.strftime('%m-%d')}",
            "year": str(start.year),
        }
    years = sorted({item.year for item in dates}, reverse=True) or [today.year]
    return {
        "years": years,
        "monthsByYear": {year: sorted(months) for year, months in months_by_year.items()},
        "quartersByYear": {year: sorted(values) for year, values in quarters_by_year.items()},
        "weeks": [weeks[key] for key in sorted(weeks.keys(), reverse=True)],
        "defaultSelection": {
            "rangeType": "recent60",
            "year": default_anchor.year,
            "month": default_anchor.month,
            "label": "近 60 天",
        },
        "minDate": dates[0].isoformat() if dates else today.isoformat(),
        "maxDate": latest.isoformat(),
    }


def _selected_range(
    conn: sqlite3.Connection,
    range_type: str | None,
    year: int | str | None,
    month: int | str | None,
    quarter: int | str | None,
    week_start: str | None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    options = options or _period_options(conn)
    default = options.get("defaultSelection") or {}
    selected = str(range_type or default.get("rangeType") or "month").lower()
    if selected not in {"recent30", "recent60", "week", "month", "quarter", "year", "all"}:
        selected = "recent60"
    default_year = _parse_int(default.get("year"), datetime.now().year)
    selected_year = _parse_int(year, default_year)
    if selected in {"recent30", "recent60"}:
        days = 30 if selected == "recent30" else 60
        end = datetime.now().date()
        start = end - timedelta(days=days - 1)
        return {
            "rangeType": selected,
            "days": days,
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "label": f"近 {days} 天",
            "grain": "day",
        }
    if selected == "all":
        start = _parse_date(options.get("minDate")) or datetime.now().date()
        end = _parse_date(options.get("maxDate")) or start
        return {"rangeType": "all", "startDate": start.isoformat(), "endDate": end.isoformat(), "label": "全部数据", "grain": "month"}
    if selected == "year":
        start, end = date(selected_year, 1, 1), date(selected_year, 12, 31)
        return {"rangeType": "year", "year": selected_year, "startDate": start.isoformat(), "endDate": end.isoformat(), "label": f"{selected_year} 年", "grain": "month"}
    if selected == "quarter":
        selected_quarter = _parse_int(quarter, ((datetime.now().month - 1) // 3) + 1)
        start, end = _quarter_start_end(selected_year, selected_quarter)
        return {"rangeType": "quarter", "year": selected_year, "quarter": selected_quarter, "startDate": start.isoformat(), "endDate": end.isoformat(), "label": f"{selected_year} Q{selected_quarter}", "grain": "month"}
    if selected == "week":
        start = _parse_date(week_start) or _week_start(_parse_date(options.get("maxDate")) or datetime.now().date())
        end = start + timedelta(days=6)
        return {"rangeType": "week", "weekStart": start.isoformat(), "startDate": start.isoformat(), "endDate": end.isoformat(), "label": f"{start.strftime('%m-%d')} 至 {end.strftime('%m-%d')}", "grain": "day"}
    selected_month = _parse_int(month, _parse_int(default.get("month"), datetime.now().month))
    start, end = _month_start_end(selected_year, selected_month)
    return {"rangeType": "month", "year": selected_year, "month": selected_month, "startDate": start.isoformat(), "endDate": end.isoformat(), "label": f"{selected_year}-{selected_month:02d}", "grain": "day"}


def _activity_window(conn: sqlite3.Connection, days: int) -> dict[str, Any]:
    if not _table_exists(conn, "activities"):
        return {"activities": 0, "distanceKm": 0, "durationMin": 0, "calories": 0}
    row = _one(
        conn,
        """
        SELECT COUNT(*) AS activities,
               ROUND(COALESCE(SUM(distance_m), 0) / 1000.0, 2) AS distanceKm,
               ROUND(COALESCE(SUM(duration_s), 0) / 60.0, 1) AS durationMin,
               COALESCE(SUM(calories), 0) AS calories,
               ROUND(COALESCE(SUM(elevation_gain_m), 0), 1) AS elevationGainM,
               ROUND(COALESCE(AVG(NULLIF(avg_hr, 0)), 0), 0) AS avgHr,
               ROUND(
                   CASE WHEN COALESCE(SUM(distance_m), 0) > 0
                        THEN COALESCE(SUM(duration_s), 0) / (COALESCE(SUM(distance_m), 0) / 1000.0)
                        ELSE 0
                   END,
                   1
               ) AS avgPaceSecPerKm
        FROM activities
        WHERE start_time >= ?
        """,
        (_since(days),),
    )
    return row or {"activities": 0, "distanceKm": 0, "durationMin": 0, "calories": 0}


def _period_start(period: str, today: date | None = None) -> date | None:
    today = today or datetime.now().date()
    if period == "week":
        return today - timedelta(days=(today.weekday() + 1) % 7)
    if period == "month":
        return today.replace(day=1)
    if period == "quarter":
        month = ((today.month - 1) // 3) * 3 + 1
        return today.replace(month=month, day=1)
    if period == "year":
        return today.replace(month=1, day=1)
    return None


def _activity_range_summaries(conn: sqlite3.Connection) -> dict[str, Any]:
    if not _table_exists(conn, "activities"):
        return {}
    output: dict[str, Any] = {}
    for period in ["week", "month", "quarter", "year", "all"]:
        start = _period_start(period)
        if start:
            row = _one(
                conn,
                """
                SELECT COUNT(*) AS activities,
                       ROUND(COALESCE(SUM(distance_m), 0) / 1000.0, 2) AS distanceKm,
                       ROUND(COALESCE(SUM(duration_s), 0) / 60.0, 1) AS durationMin,
                       COALESCE(SUM(calories), 0) AS calories,
                       ROUND(COALESCE(SUM(elevation_gain_m), 0), 1) AS elevationGainM,
                       ROUND(COALESCE(AVG(NULLIF(avg_hr, 0)), 0), 0) AS avgHr,
                       ROUND(
                           CASE WHEN COALESCE(SUM(distance_m), 0) > 0
                                THEN COALESCE(SUM(duration_s), 0) / (COALESCE(SUM(distance_m), 0) / 1000.0)
                                ELSE 0
                           END,
                           1
                       ) AS avgPaceSecPerKm,
                       MIN(substr(start_time, 1, 10)) AS startDate,
                       MAX(substr(start_time, 1, 10)) AS endDate
                FROM activities
                WHERE date(substr(start_time, 1, 10)) >= date(?)
                """,
                (start.isoformat(),),
            ) or {}
        else:
            row = _one(
                conn,
                """
                SELECT COUNT(*) AS activities,
                       ROUND(COALESCE(SUM(distance_m), 0) / 1000.0, 2) AS distanceKm,
                       ROUND(COALESCE(SUM(duration_s), 0) / 60.0, 1) AS durationMin,
                       COALESCE(SUM(calories), 0) AS calories,
                       ROUND(COALESCE(SUM(elevation_gain_m), 0), 1) AS elevationGainM,
                       ROUND(COALESCE(AVG(NULLIF(avg_hr, 0)), 0), 0) AS avgHr,
                       ROUND(
                           CASE WHEN COALESCE(SUM(distance_m), 0) > 0
                                THEN COALESCE(SUM(duration_s), 0) / (COALESCE(SUM(distance_m), 0) / 1000.0)
                                ELSE 0
                           END,
                           1
                       ) AS avgPaceSecPerKm,
                       MIN(substr(start_time, 1, 10)) AS startDate,
                       MAX(substr(start_time, 1, 10)) AS endDate
                FROM activities
                """,
            ) or {}
        output[period] = {**row, "period": period, "periodStart": start.isoformat() if start else row.get("startDate"), "periodEnd": datetime.now().date().isoformat()}
    return output


def _activity_range_series(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    if not _table_exists(conn, "activities"):
        return {}
    rows = _rows(
        conn,
        """
        SELECT substr(start_time, 1, 10) AS date,
               distance_m,
               duration_s,
               calories
        FROM activities
        ORDER BY start_time ASC
        """,
    )
    return {
        "week": _activity_period_series(rows, "week", 16),
        "month": _activity_period_series(rows, "month", 12),
        "quarter": _activity_period_series(rows, "quarter", 8),
        "year": _activity_period_series(rows, "year", None),
        "all": _activity_period_series(rows, "month", None),
    }


def _activity_period_series(rows: list[dict[str, Any]], period: str, limit: int | None) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "activities": 0,
        "distanceKm": 0.0,
        "durationMin": 0.0,
        "calories": 0,
    })
    for row in rows:
        try:
            row_date = datetime.fromisoformat(str(row.get("date"))[:10]).date()
        except (TypeError, ValueError):
            continue
        if period == "week":
            start = row_date - timedelta(days=(row_date.weekday() + 1) % 7)
            end = start + timedelta(days=6)
            key = start.isoformat()
            label = f"{start.strftime('%m-%d')} 至 {end.strftime('%m-%d')}"
        elif period == "quarter":
            quarter = ((row_date.month - 1) // 3) + 1
            key = f"{row_date.year}-Q{quarter}"
            label = f"{row_date.year} Q{quarter}"
        elif period == "year":
            key = str(row_date.year)
            label = key
        else:
            key = f"{row_date.year}-{row_date.month:02d}"
            label = key
        bucket = grouped[key]
        bucket.update({"key": key, "label": label})
        bucket["activities"] += 1
        bucket["distanceKm"] += _to_float(row.get("distance_m")) / 1000.0
        bucket["durationMin"] += _to_float(row.get("duration_s")) / 60.0
        bucket["calories"] += int(_to_float(row.get("calories")))
    series = sorted(grouped.values(), key=lambda item: item.get("key") or "")
    if limit:
        series = series[-limit:]
    return [
        {
            **item,
            "distanceKm": round(item["distanceKm"], 2),
            "durationMin": round(item["durationMin"], 1),
        }
        for item in series
    ]


def _activity_where_between(start: date, end: date) -> tuple[str, tuple[str, str]]:
    return "date(substr(start_time, 1, 10)) BETWEEN date(?) AND date(?)", (start.isoformat(), end.isoformat())


def _activity_summary_between(conn: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    if not _table_exists(conn, "activities"):
        return {"activities": 0, "distanceKm": 0, "durationMin": 0, "calories": 0, "periodStart": start.isoformat(), "periodEnd": end.isoformat()}
    where, args = _activity_where_between(start, end)
    row = _one(
        conn,
        f"""
        SELECT COUNT(*) AS activities,
               ROUND(COALESCE(SUM(distance_m), 0) / 1000.0, 2) AS distanceKm,
               ROUND(COALESCE(SUM(duration_s), 0) / 60.0, 1) AS durationMin,
               COALESCE(SUM(calories), 0) AS calories,
               ROUND(COALESCE(SUM(elevation_gain_m), 0), 1) AS elevationGainM,
               ROUND(COALESCE(AVG(NULLIF(avg_hr, 0)), 0), 0) AS avgHr,
               ROUND(
                   CASE WHEN COALESCE(SUM(distance_m), 0) > 0
                        THEN COALESCE(SUM(duration_s), 0) / (COALESCE(SUM(distance_m), 0) / 1000.0)
                        ELSE 0
                   END,
                   1
               ) AS avgPaceSecPerKm
        FROM activities
        WHERE {where}
        """,
        args,
    ) or {}
    return {**row, "periodStart": start.isoformat(), "periodEnd": end.isoformat()}


def _activities_between(conn: sqlite3.Connection, start: date, end: date, limit: int = 120, offset: int = 0) -> list[dict[str, Any]]:
    if not _table_exists(conn, "activities"):
        return []
    where, args = _activity_where_between(start, end)
    rows = _rows(
        conn,
        f"""
        SELECT *
        FROM activities
        WHERE {where}
        ORDER BY start_time DESC
        LIMIT ? OFFSET ?
        """,
        (*args, limit, max(0, offset)),
    )
    return [{**row, "derived": _activity_derived(row)} for row in rows]


def activity_page_payload(
    settings: Settings,
    *,
    range_type: str | None = None,
    year: int | str | None = None,
    month: int | str | None = None,
    quarter: int | str | None = None,
    week_start: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    limit = min(80, max(1, int(limit or 30)))
    offset = max(0, int(offset or 0))
    conn = _connect(settings.activity_db_path)
    if not conn:
        return {"activities": [], "limit": limit, "offset": offset, "total": 0, "hasMore": False, "selectedRange": {}, "trainingTimers": {}}
    try:
        period_options = _period_options(conn)
        selected_range = _selected_range(conn, range_type, year, month, quarter, week_start, period_options)
        range_start = _parse_date(selected_range.get("startDate")) or datetime.now().date()
        range_end = _parse_date(selected_range.get("endDate")) or range_start
        query_start = _parse_date(start_date) or range_start
        query_end = _parse_date(end_date) or range_end
        if query_end < query_start:
            query_start, query_end = range_start, range_end
        total = int((_activity_summary_between(conn, query_start, query_end) or {}).get("activities") or 0)
        activities = _activities_between(conn, query_start, query_end, limit=limit, offset=offset)
        next_offset = offset + len(activities)
        return {
            "activities": activities,
            "limit": limit,
            "offset": offset,
            "nextOffset": next_offset,
            "total": total,
            "hasMore": next_offset < total,
            "selectedRange": selected_range,
            "trainingTimers": _training_timers(conn, latest_ai_analysis(settings).get("heartRateThresholds")),
        }
    finally:
        conn.close()


def _training_timers(conn: sqlite3.Connection, heart_rate_thresholds: dict[str, Any] | None = None) -> dict[str, Any]:
    if not _table_exists(conn, "activities"):
        return {}
    rows = _rows(
        conn,
        """
        SELECT *
        FROM activities
        ORDER BY start_time DESC
        LIMIT 500
        """,
    )
    today = datetime.now().date()
    long_threshold_km = 15.0

    def enriched(row: dict[str, Any]) -> dict[str, Any]:
        derived = _activity_derived(row)
        started = _parse_date(str(row.get("start_time") or "")[:10])
        distance_km = _to_float(derived.get("distanceKm"))
        avg_hr = _to_float(row.get("avg_hr"))
        max_hr = _to_float(row.get("max_hr"))
        return {
            **row,
            "derived": derived,
            "startedDate": started,
            "distanceKm": distance_km,
            "avgHr": avg_hr,
            "maxHr": max_hr,
        }

    items = [enriched(row) for row in rows]

    def is_running(row: dict[str, Any]) -> bool:
        sport = str(row.get("sport_type") or "").lower()
        return "run" in sport or "running" in sport or sport in {"跑步", "running"}

    def is_long(row: dict[str, Any]) -> bool:
        return is_running(row) and _to_float(row.get("distanceKm")) >= long_threshold_km

    def threshold_floor() -> int:
        zones = (heart_rate_thresholds or {}).get("zones") or []
        for zone in zones:
            if zone.get("key") in {"threshold", "high"} and zone.get("minHr"):
                return int(zone.get("minHr"))
        return 168

    intensity_floor = threshold_floor()

    def is_intensity(row: dict[str, Any]) -> bool:
        return is_running(row) and (
            _to_float(row.get("avgHr")) >= intensity_floor
            or _to_float(row.get("maxHr")) >= intensity_floor + 14
        )

    def card(row: dict[str, Any] | None, label: str, threshold: str = "") -> dict[str, Any]:
        if not row or not row.get("startedDate"):
            return {"label": label, "daysSince": None, "date": "", "distanceKm": None, "avgHr": None, "maxHr": None, "threshold": threshold}
        started = row["startedDate"]
        return {
            "label": label,
            "daysSince": max(0, (today - started).days),
            "date": started.isoformat(),
            "distanceKm": round(_to_float(row.get("distanceKm")), 2),
            "avgHr": round(_to_float(row.get("avgHr"))) if row.get("avgHr") else None,
            "maxHr": round(_to_float(row.get("maxHr"))) if row.get("maxHr") else None,
            "threshold": threshold,
        }

    latest_activity = next((row for row in items if is_running(row)), items[0] if items else None)
    latest_long = next((row for row in items if is_long(row)), None)
    latest_intensity = next((row for row in items if is_intensity(row)), None)
    return {
        "longDistanceThresholdKm": long_threshold_km,
        "latestLongDistance": card(latest_long, "上次长距离", f">= {long_threshold_km:g} km"),
        "latestIntensity": card(latest_intensity, "上次强度训练", f"AI 阈值：均心率 >= {intensity_floor} 或最高 >= {intensity_floor + 14}"),
        "latestActivity": card(latest_activity, "上次跑步"),
    }


def _activity_sports_between(conn: sqlite3.Connection, start: date, end: date) -> list[dict[str, Any]]:
    if not _table_exists(conn, "activities"):
        return []
    where, args = _activity_where_between(start, end)
    return _rows(
        conn,
        f"""
        SELECT sport_type, COUNT(*) AS count, ROUND(SUM(distance_m) / 1000.0, 2) AS distance_km
        FROM activities
        WHERE {where}
        GROUP BY sport_type
        ORDER BY distance_km DESC, count DESC
        """,
        args,
    )


def _activity_rows_between(conn: sqlite3.Connection, start: date, end: date) -> list[dict[str, Any]]:
    if not _table_exists(conn, "activities"):
        return []
    where, args = _activity_where_between(start, end)
    return _rows(
        conn,
        f"""
        SELECT substr(start_time, 1, 10) AS date,
               activity_id,
               name,
               sport_type,
               start_time,
               distance_m,
               duration_s,
               calories,
               avg_hr,
               max_hr,
               avg_pace_s_per_km,
               elevation_gain_m
        FROM activities
        WHERE {where}
        ORDER BY start_time ASC
        """,
        args,
    )


def _activity_series_between(conn: sqlite3.Connection, start: date, end: date, grain: str = "day") -> list[dict[str, Any]]:
    rows = _activity_rows_between(conn, start, end)
    grouped: dict[str, dict[str, Any]] = defaultdict(lambda: {"activities": 0, "distanceKm": 0.0, "durationMin": 0.0, "calories": 0, "avgHrValues": []})
    for row in rows:
        row_date = _parse_date(row.get("date"))
        if not row_date:
            continue
        if grain == "month":
            key = f"{row_date.year}-{row_date.month:02d}"
            label = key
            drilldown_key = f"month:{key}"
        else:
            key = row_date.isoformat()
            label = row_date.strftime("%m-%d")
            drilldown_key = f"day:{key}"
        bucket = grouped[key]
        bucket.update({"key": key, "date": key, "label": label, "drilldownKey": drilldown_key})
        bucket["activities"] += 1
        bucket["distanceKm"] += _to_float(row.get("distance_m")) / 1000.0
        bucket["durationMin"] += _to_float(row.get("duration_s")) / 60.0
        bucket["calories"] += int(_to_float(row.get("calories")))
        if _to_float(row.get("avg_hr")):
            bucket["avgHrValues"].append(_to_float(row.get("avg_hr")))
    if grain == "month":
        keys = [f"{item.year}-{item.month:02d}" for item in _month_iter(start, end)]
    else:
        keys = [item.isoformat() for item in _date_iter(start, end)]
    output: list[dict[str, Any]] = []
    for key in keys:
        if key in grouped:
            item = grouped[key]
        else:
            item = {
                "key": key,
                "date": key,
                "label": key if grain == "month" else key[5:],
                "drilldownKey": f"{'month' if grain == 'month' else 'day'}:{key}",
                "activities": 0,
                "distanceKm": 0.0,
                "durationMin": 0.0,
                "calories": 0,
                "avgHrValues": [],
            }
        distance = item["distanceKm"]
        duration = item["durationMin"]
        output.append({
            "key": item["key"],
            "date": item["date"],
            "label": item["label"],
            "drilldownKey": item["drilldownKey"],
            "activities": item["activities"],
            "distanceKm": round(distance, 2),
            "durationMin": round(duration, 1),
            "calories": item["calories"],
            "avgHr": round(sum(item["avgHrValues"]) / len(item["avgHrValues"])) if item["avgHrValues"] else 0,
            "avgPaceSecPerKm": round((duration * 60) / distance, 1) if distance else 0,
        })
    return output


def _daily_distance(conn: sqlite3.Connection, days: int) -> list[dict[str, Any]]:
    if not _table_exists(conn, "activities"):
        return []
    start_date = (datetime.now() - timedelta(days=days - 1)).date().isoformat()
    rows = _rows(
        conn,
        """
        SELECT substr(start_time, 1, 10) AS date,
               COUNT(*) AS activities,
               ROUND(COALESCE(SUM(distance_m), 0) / 1000.0, 2) AS distanceKm,
               ROUND(COALESCE(SUM(duration_s), 0) / 60.0, 1) AS durationMin
        FROM activities
        WHERE substr(start_time, 1, 10) >= ?
        GROUP BY substr(start_time, 1, 10)
        ORDER BY date ASC
        """,
        (start_date,),
    )
    by_date = {row["date"]: row for row in rows}
    output: list[dict[str, Any]] = []
    for index in range(days):
        date_key = (datetime.now() - timedelta(days=days - 1 - index)).date().isoformat()
        output.append(by_date.get(date_key) or {
            "date": date_key,
            "activities": 0,
            "distanceKm": 0,
            "durationMin": 0,
        })
    return output


def latest_health_payload(conn: sqlite3.Connection) -> dict[str, Any]:
    mapping = {
        "steps": ("daily_steps", "date"),
        "heartRate": ("heart_rate_data", "date"),
        "hrv": ("hrv_data", "date"),
        "sleep": ("sleep_data", "date"),
        "garminWeight": ("weight_data", "date"),
        "spo2": ("spo2_data", "date"),
    }
    output: dict[str, Any] = {}
    for key, (table, order_col) in mapping.items():
        if _table_exists(conn, table):
            output[key] = _one(conn, f"SELECT * FROM {table} ORDER BY {order_col} DESC LIMIT 1")
    return output


def _date_floor(days: int) -> str:
    return (datetime.now() - timedelta(days=days - 1)).date().isoformat()


def _date_from_row(row: dict[str, Any]) -> date | None:
    try:
        return datetime.fromisoformat(str(row.get("date"))[:10]).date()
    except (TypeError, ValueError):
        return None


def _trend_from_rows(rows: list[dict[str, Any]], key: str, days: int | None) -> dict[str, Any]:
    today = datetime.now().date()
    if days is None:
        dated_rows = [row for row in rows if _date_from_row(row)]
        start = min((_date_from_row(row) for row in dated_rows), default=today)
        days = max(1, (today - start).days + 1)
    else:
        start = today - timedelta(days=days - 1)
    split_end = start + timedelta(days=max(0, days // 2 - 1))
    current_start = split_end + timedelta(days=1)
    previous_values: list[float] = []
    current_values: list[float] = []
    for row in rows:
        row_date = _date_from_row(row)
        if not row_date:
            continue
        value = _to_float(row.get(key))
        if not value:
            continue
        if start <= row_date <= split_end:
            previous_values.append(value)
        elif current_start <= row_date <= today:
            current_values.append(value)
    if not previous_values or not current_values:
        return {
            "direction": "flat",
            "change": 0,
            "changePct": 0,
            "firstAvg": 0,
            "lastAvg": 0,
            "previousRange": {"start": start.isoformat(), "end": split_end.isoformat(), "days": 0, "avg": 0},
            "currentRange": {"start": current_start.isoformat(), "end": today.isoformat(), "days": 0, "avg": 0},
            "comparisonLabel": f"{start.isoformat()} 至 {split_end.isoformat()} vs {current_start.isoformat()} 至 {today.isoformat()}",
        }
    first = previous_values
    last = current_values
    first_avg = sum(first) / len(first)
    last_avg = sum(last) / len(last)
    change = last_avg - first_avg
    change_pct = (change / first_avg * 100) if first_avg else 0
    if abs(change_pct) < 3:
        direction = "flat"
    else:
        direction = "up" if change > 0 else "down"
    return {
        "direction": direction,
        "change": round(change, 2),
        "changePct": round(change_pct, 1),
        "firstAvg": round(first_avg, 2),
        "lastAvg": round(last_avg, 2),
        "previousRange": {
            "start": start.isoformat(),
            "end": split_end.isoformat(),
            "days": len(previous_values),
            "avg": round(first_avg, 2),
        },
        "currentRange": {
            "start": current_start.isoformat(),
            "end": today.isoformat(),
            "days": len(current_values),
            "avg": round(last_avg, 2),
        },
        "comparisonLabel": f"{start.isoformat()} 至 {split_end.isoformat()} vs {current_start.isoformat()} 至 {today.isoformat()}",
    }


def _trend_from_period_rows(rows: list[dict[str, Any]], key: str, start: date, end: date) -> dict[str, Any]:
    days = max(1, (end - start).days + 1)
    previous_start = start - timedelta(days=days)
    previous_end = start - timedelta(days=1)
    previous_values: list[float] = []
    current_values: list[float] = []
    for row in rows:
        row_date = _date_from_row(row)
        if not row_date:
            continue
        value = _to_float(row.get(key))
        if not value:
            continue
        if previous_start <= row_date <= previous_end:
            previous_values.append(value)
        elif start <= row_date <= end:
            current_values.append(value)
    previous_avg = sum(previous_values) / len(previous_values) if previous_values else 0
    current_avg = sum(current_values) / len(current_values) if current_values else 0
    change = current_avg - previous_avg
    change_pct = (change / previous_avg * 100) if previous_avg else 0
    direction = "flat"
    if previous_values and current_values and abs(change_pct) >= 3:
        direction = "up" if change > 0 else "down"
    return {
        "direction": direction,
        "change": round(change, 2),
        "changePct": round(change_pct, 1),
        "firstAvg": round(previous_avg, 2),
        "lastAvg": round(current_avg, 2),
        "previousRange": {
            "start": previous_start.isoformat(),
            "end": previous_end.isoformat(),
            "days": len(previous_values),
            "avg": round(previous_avg, 2),
        },
        "currentRange": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": len(current_values),
            "avg": round(current_avg, 2),
        },
        "comparisonLabel": f"{previous_start.isoformat()} 至 {previous_end.isoformat()} vs {start.isoformat()} 至 {end.isoformat()}",
    }


def _avg(rows: list[dict[str, Any]], key: str) -> float:
    values = [_to_float(row.get(key)) for row in rows if _to_float(row.get(key))]
    return round(sum(values) / len(values), 2) if values else 0


def _series(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    return [
        {"date": row.get("date"), "value": round(_to_float(row.get(key)), 2)}
        for row in rows
        if row.get("date")
    ]


def _recent_rows(conn: sqlite3.Connection, table: str, days: int | None) -> list[dict[str, Any]]:
    if not _table_exists(conn, table):
        return []
    if days is None:
        return _rows(conn, f"SELECT * FROM {table} ORDER BY date ASC")
    return _rows(conn, f"SELECT * FROM {table} WHERE date >= ? ORDER BY date ASC", (_date_floor(days),))


def _range_rows(conn: sqlite3.Connection, table: str, start: date, end: date) -> list[dict[str, Any]]:
    if not _table_exists(conn, table):
        return []
    return _rows(
        conn,
        f"SELECT * FROM {table} WHERE date BETWEEN ? AND ? ORDER BY date ASC",
        (start.isoformat(), end.isoformat()),
    )


def _period_rows_for_trend(conn: sqlite3.Connection, table: str, start: date, end: date) -> list[dict[str, Any]]:
    days = max(1, (end - start).days + 1)
    previous_start = start - timedelta(days=days)
    return _range_rows(conn, table, previous_start, end)


def _health_range(rows_by_key: list[list[dict[str, Any]]], days: int | None) -> tuple[str, str]:
    if days is not None:
        return _date_floor(days), datetime.now().date().isoformat()
    dates: list[date] = []
    for rows in rows_by_key:
        dates.extend([row_date for row in rows if (row_date := _date_from_row(row))])
    if not dates:
        today = datetime.now().date().isoformat()
        return today, today
    return min(dates).isoformat(), max(dates).isoformat()


def health_summary_for_range(conn: sqlite3.Connection, start: date, end: date, label: str = "") -> dict[str, Any]:
    steps = _range_rows(conn, "daily_steps", start, end)
    heart = _range_rows(conn, "heart_rate_data", start, end)
    hrv = _range_rows(conn, "hrv_data", start, end)
    sleep = _range_rows(conn, "sleep_data", start, end)
    spo2 = _range_rows(conn, "spo2_data", start, end)

    steps_series = _series(steps, "steps")
    resting_series = _series(heart, "resting_hr")
    hrv_series = _series(hrv, "last_night_avg")
    sleep_series = _series(sleep, "total_sleep_s")
    sleep_score_series = _series(sleep, "sleep_score")
    spo2_series = _series(spo2, "avg_spo2")

    range_days = max(1, (end - start).days + 1)

    return {
        "rangeDays": range_days,
        "rangeLabel": label,
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "steps": {
            "days": len(steps),
            "avgSteps": round(_avg(steps, "steps")),
            "avgDistanceKm": round(_avg(steps, "distance_m") / 1000, 2),
            "avgCalories": round(_avg(steps, "calories")),
            "trend": _trend_from_period_rows(_period_rows_for_trend(conn, "daily_steps", start, end), "steps", start, end),
            "series": steps_series,
        },
        "heartRate": {
            "days": len(heart),
            "avgRestingHr": round(_avg(heart, "resting_hr")),
            "avgHr": round(_avg(heart, "avg_hr")),
            "avgMaxHr": round(_avg(heart, "max_hr")),
            "trend": _trend_from_period_rows(_period_rows_for_trend(conn, "heart_rate_data", start, end), "resting_hr", start, end),
            "series": resting_series,
        },
        "hrv": {
            "days": len(hrv),
            "avgLastNight": round(_avg(hrv, "last_night_avg")),
            "avgWeekly": round(_avg(hrv, "weekly_avg")),
            "trend": _trend_from_period_rows(_period_rows_for_trend(conn, "hrv_data", start, end), "last_night_avg", start, end),
            "series": hrv_series,
        },
        "sleep": {
            "days": len(sleep),
            "avgTotalSleepS": round(_avg(sleep, "total_sleep_s")),
            "avgDeepSleepS": round(_avg(sleep, "deep_sleep_s")),
            "avgRemSleepS": round(_avg(sleep, "rem_sleep_s")),
            "avgSleepScore": round(_avg(sleep, "sleep_score")),
            "trend": _trend_from_period_rows(_period_rows_for_trend(conn, "sleep_data", start, end), "sleep_score", start, end),
            "series": sleep_series,
            "scoreSeries": sleep_score_series,
        },
        "spo2": {
            "days": len(spo2),
            "avgSpo2": round(_avg(spo2, "avg_spo2"), 1),
            "avgMinSpo2": round(_avg(spo2, "min_spo2"), 1),
            "trend": _trend_from_period_rows(_period_rows_for_trend(conn, "spo2_data", start, end), "avg_spo2", start, end),
            "series": spo2_series,
        },
    }


def health_summary_payload(conn: sqlite3.Connection, days: int | None = 14) -> dict[str, Any]:
    if days is None:
        steps = _recent_rows(conn, "daily_steps", None)
        heart = _recent_rows(conn, "heart_rate_data", None)
        hrv = _recent_rows(conn, "hrv_data", None)
        sleep = _recent_rows(conn, "sleep_data", None)
        spo2 = _recent_rows(conn, "spo2_data", None)
        start_date, end_date = _health_range([steps, heart, hrv, sleep, spo2], None)
        start = _parse_date(start_date) or datetime.now().date()
        end = _parse_date(end_date) or start
        summary = health_summary_for_range(conn, start, end, "全部数据")
        summary["rangeDays"] = "all"
        return summary
    start = datetime.now().date() - timedelta(days=days - 1)
    end = datetime.now().date()
    summary = health_summary_for_range(conn, start, end, f"近 {days} 天")
    steps = _recent_rows(conn, "daily_steps", days)
    heart = _recent_rows(conn, "heart_rate_data", days)
    hrv = _recent_rows(conn, "hrv_data", days)
    sleep = _recent_rows(conn, "sleep_data", days)
    spo2 = _recent_rows(conn, "spo2_data", days)
    summary["steps"]["trend"] = _trend_from_rows(steps, "steps", days)
    summary["heartRate"]["trend"] = _trend_from_rows(heart, "resting_hr", days)
    summary["hrv"]["trend"] = _trend_from_rows(hrv, "last_night_avg", days)
    summary["sleep"]["trend"] = _trend_from_rows(sleep, "sleep_score", days)
    summary["spo2"]["trend"] = _trend_from_rows(spo2, "avg_spo2", days)
    return summary


def _health_daily_rows(conn: sqlite3.Connection, start: date, end: date) -> list[dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {
        item.isoformat(): {"date": item.isoformat()}
        for item in _date_iter(start, end)
    }
    mappings = {
        "daily_steps": {
            "steps": "steps",
            "step_distance_m": "distance_m",
            "step_calories": "calories",
        },
        "heart_rate_data": {
            "resting_hr": "resting_hr",
            "avg_hr": "avg_hr",
            "max_hr": "max_hr",
        },
        "hrv_data": {
            "hrv_last_night_avg": "last_night_avg",
            "hrv_weekly_avg": "weekly_avg",
            "hrv_status": "status",
        },
        "sleep_data": {
            "total_sleep_s": "total_sleep_s",
            "deep_sleep_s": "deep_sleep_s",
            "rem_sleep_s": "rem_sleep_s",
            "sleep_score": "sleep_score",
        },
        "spo2_data": {
            "avg_spo2": "avg_spo2",
            "min_spo2": "min_spo2",
        },
    }
    for table, fields in mappings.items():
        for row in _range_rows(conn, table, start, end):
            key = str(row.get("date") or "")[:10]
            target = by_date.setdefault(key, {"date": key})
            for output_key, source_key in fields.items():
                target[output_key] = row.get(source_key)
    return [by_date[key] for key in sorted(by_date.keys())]


def _activity_weekly_series(conn: sqlite3.Connection, start: date, end: date) -> list[dict[str, Any]]:
    rows = _activity_rows_between(conn, start, end)
    grouped: dict[str, dict[str, Any]] = defaultdict(lambda: {"activities": 0, "distanceKm": 0.0, "durationMin": 0.0, "calories": 0})
    for row in rows:
        row_date = _parse_date(row.get("date"))
        if not row_date:
            continue
        week = _week_start(row_date)
        key = week.isoformat()
        bucket = grouped[key]
        bucket.update({"weekStart": key, "weekEnd": (week + timedelta(days=6)).isoformat(), "label": f"{week.strftime('%m-%d')} 至 {(week + timedelta(days=6)).strftime('%m-%d')}"})
        bucket["activities"] += 1
        bucket["distanceKm"] += _to_float(row.get("distance_m")) / 1000.0
        bucket["durationMin"] += _to_float(row.get("duration_s")) / 60.0
        bucket["calories"] += int(_to_float(row.get("calories")))
    return [
        {**item, "distanceKm": round(item["distanceKm"], 2), "durationMin": round(item["durationMin"], 1)}
        for item in sorted(grouped.values(), key=lambda value: value.get("weekStart") or "")
    ]


def _drilldown_activity_row(activity: dict[str, Any]) -> dict[str, Any]:
    derived = activity.get("derived") or _activity_derived(activity)
    return {
        "activityId": activity.get("activity_id"),
        "name": activity.get("name"),
        "sportType": activity.get("sport_type"),
        "startTime": activity.get("start_time"),
        "distanceKm": derived.get("distanceKm"),
        "durationMin": derived.get("durationMin"),
        "paceSecPerKm": derived.get("paceSecPerKm"),
        "avgHr": activity.get("avg_hr"),
        "maxHr": activity.get("max_hr"),
        "calories": activity.get("calories"),
    }


def _health_for_day(conn: sqlite3.Connection, day: date) -> dict[str, Any]:
    row = (_health_daily_rows(conn, day, day) or [{}])[0]
    return {key: value for key, value in row.items() if value not in (None, "")}


def _drilldowns_for_range(conn: sqlite3.Connection, start: date, end: date, selected_range: dict[str, Any]) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for row in _activity_series_between(conn, start, end, selected_range.get("grain") or "day"):
        key = str(row.get("drilldownKey") or "")
        if not key:
            continue
        if key.startswith("month:"):
            month_start = _parse_date(key.split(":", 1)[1] + "-01")
            if not month_start:
                continue
            month_end = date(month_start.year, month_start.month, monthrange(month_start.year, month_start.month)[1])
            scoped_start, scoped_end = max(start, month_start), min(end, month_end)
            output[key] = {
                "type": "month",
                "title": f"{month_start.year}-{month_start.month:02d}",
                "summary": _activity_summary_between(conn, scoped_start, scoped_end),
                "daily": _activity_series_between(conn, scoped_start, scoped_end, "day"),
                "activities": [_drilldown_activity_row(item) for item in _activities_between(conn, scoped_start, scoped_end, 60)],
            }
        elif key.startswith("day:"):
            day = _parse_date(key.split(":", 1)[1])
            if not day:
                continue
            output[key] = {
                "type": "day",
                "title": day.isoformat(),
                "summary": _activity_summary_between(conn, day, day),
                "health": _health_for_day(conn, day),
                "activities": [_drilldown_activity_row(item) for item in _activities_between(conn, day, day, 20)],
            }
    return output


def drilldown_payload(
    settings: Settings,
    key: str,
    *,
    range_type: str | None = None,
    year: int | str | None = None,
    month: int | str | None = None,
    quarter: int | str | None = None,
    week_start: str | None = None,
) -> dict[str, Any] | None:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return None
    try:
        period_options = _period_options(conn)
        selected_range = _selected_range(conn, range_type, year, month, quarter, week_start, period_options)
        range_start = _parse_date(selected_range.get("startDate")) or datetime.now().date()
        range_end = _parse_date(selected_range.get("endDate")) or range_start
        return _drilldowns_for_range(conn, range_start, range_end, selected_range).get(key)
    finally:
        conn.close()


def sport_profile_payload(settings: Settings, *, limit: int = 80) -> dict[str, Any]:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return {"generatedAt": datetime.now().isoformat(timespec="seconds"), "summary": {}, "records": []}
    try:
        if not _table_exists(conn, "activities"):
            return {"generatedAt": datetime.now().isoformat(timespec="seconds"), "summary": {}, "records": []}
        rows = _rows(
            conn,
            """
            SELECT *
            FROM activities
            ORDER BY datetime(start_time) DESC
            LIMIT 300
            """,
        )
    finally:
        conn.close()
    records = []
    for row in rows:
        activity = {**row, "derived": _activity_derived(row)}
        profile = _race_profile(activity)
        if not profile["isRecordCandidate"]:
            continue
        route_limit = 1200 if profile["isRace"] else 360
        route = _route_public_payload(_route_points(settings, activity, limit=route_limit))
        if route.get("available"):
            route["thumbnailUrl"] = _route_thumbnail_url(activity, "archive")
        records.append({
            "activityId": activity.get("activity_id"),
            "name": activity.get("name"),
            "sportType": activity.get("sport_type"),
            "startTime": activity.get("start_time"),
            "distanceKm": activity["derived"].get("distanceKm"),
            "durationMin": activity["derived"].get("durationMin"),
            "paceSecPerKm": activity["derived"].get("paceSecPerKm"),
            "avgHr": activity.get("avg_hr"),
            "maxHr": activity.get("max_hr"),
            "elevationGainM": activity["derived"].get("elevationGainM"),
            "profile": profile,
            "route": route,
        })
        if len(records) >= limit:
            break
    by_category: dict[str, int] = defaultdict(int)
    for record in records:
        by_category[record["profile"]["category"]] += 1
    best_half = min(
        [item for item in records if item["profile"]["category"] == "half-marathon" and item.get("durationMin")],
        key=lambda item: item.get("durationMin") or 999999,
        default=None,
    )
    best_full = min(
        [item for item in records if item["profile"]["category"] == "marathon" and item.get("durationMin")],
        key=lambda item: item.get("durationMin") or 999999,
        default=None,
    )
    longest = max(records, key=lambda item: item.get("distanceKm") or 0, default=None)
    return {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "summary": {
            "totalRecords": len(records),
            "byCategory": dict(by_category),
            "bestHalfMarathon": best_half,
            "bestMarathon": best_full,
            "longest": longest,
        },
        "records": records,
    }


def latest_activity_location_point(settings: Settings) -> dict[str, Any]:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return {"available": False, "reason": "activity database not found"}
    try:
        if not _table_exists(conn, "activities"):
            return {"available": False, "reason": "activities table not found"}
        rows = _rows(
            conn,
            """
            SELECT *
            FROM activities
            ORDER BY datetime(start_time) DESC
            LIMIT 20
            """,
        )
    finally:
        conn.close()
    for row in rows:
        route = _route_points(settings, row, limit=80)
        points = route.get("points") or []
        if points:
            point = points[-1]
            return {
                "available": True,
                "activityId": row.get("activity_id"),
                "activityName": row.get("name"),
                "startTime": row.get("start_time"),
                "latitude": point.get("lat"),
                "longitude": point.get("lon"),
                "route": route,
            }
    return {"available": False, "reason": "recent activities have no route coordinates"}


def long_range_context(settings: Settings, days: int = 120, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    owns_conn = conn is None
    conn = conn or _connect(settings.activity_db_path)
    if not conn:
        return {"days": days, "activityDaily": [], "activityWeekly": [], "activityMonthly": [], "healthDaily": [], "summary": {}}
    try:
        end = datetime.now().date()
        start = end - timedelta(days=days - 1)
        activity_daily = _activity_series_between(conn, start, end, "day")
        activity_weekly = _activity_weekly_series(conn, start, end)
        activity_monthly = _activity_series_between(conn, start, end, "month")
        health_daily = _health_daily_rows(conn, start, end)
        summary = {
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "days": days,
            "activity": _activity_summary_between(conn, start, end),
            "health": health_summary_for_range(conn, start, end, f"近 {days} 天"),
            "activityRows": len(activity_daily),
            "healthRows": len(health_daily),
        }
        weight_rows = [
            row
            for row in ((latest_weight_payload(settings).get("bodyScale") or {}).get("series") or [])
            if _parse_date(row.get("date")) and start <= _parse_date(row.get("date")) <= end
        ]
        return {
            "days": days,
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "summary": summary,
            "activityDaily": activity_daily,
            "activityWeekly": activity_weekly,
            "activityMonthly": activity_monthly,
            "healthDaily": health_daily,
            "weight": weight_rows,
            "recentActivities": [_drilldown_activity_row(item) for item in _activities_between(conn, start, end, 80)],
        }
    finally:
        if owns_conn and conn:
            conn.close()


def latest_weight_payload(settings: Settings) -> dict[str, Any]:
    data = _read_json(settings.weight_data_path, [])
    if not isinstance(data, list) or not data:
        return {"records": 0, "latest": None}
    latest = data[0]
    previous = data[1] if len(data) > 1 else None
    change = None
    if isinstance(latest, dict) and isinstance(previous, dict):
        current_weight = _to_float(latest.get("Weight") or latest.get("weight_kg"))
        previous_weight = _to_float(previous.get("Weight") or previous.get("weight_kg"))
        if current_weight and previous_weight:
            change = round(current_weight - previous_weight, 2)
    body_scale = _body_scale_payload(data)
    return {"records": len(data), "latest": latest, "previous": previous, "changeKg": change, "recent": data[:12], "bodyScale": body_scale}


def _pick_number(row: dict[str, Any], *keys: str) -> float:
    for key in keys:
        value = row.get(key)
        parsed = _to_float(value)
        if parsed:
            return parsed
    return 0.0


def _body_scale_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_date = row.get("Date") or row.get("date") or ""
    return {
        "date": str(raw_date),
        "label": str(raw_date)[:10],
        "weightKg": round(_pick_number(row, "Weight", "weight_kg"), 2),
        "bodyFatPct": round(_pick_number(row, "BodyFat", "body_fat_pct"), 2),
        "muscleMassKg": round(_pick_number(row, "MuscleMass", "Muscle", "muscle_mass_kg", "muscle_kg"), 2),
        "bmi": round(_pick_number(row, "BMI", "bmi"), 2),
        "waterPct": round(_pick_number(row, "BodyWater", "Water", "body_water_pct", "water_pct"), 2),
        "bodyScore": round(_pick_number(row, "BodyScore", "body_score"), 1),
    }


def _metric_change(series: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [row for row in series if _to_float(row.get(key))]
    if len(values) < 2:
        return {"latest": values[-1].get(key) if values else 0, "previous": 0, "change": 0, "rangeChange": 0}
    latest = _to_float(values[-1].get(key))
    previous = _to_float(values[-2].get(key))
    first = _to_float(values[0].get(key))
    return {
        "latest": round(latest, 2),
        "previous": round(previous, 2),
        "change": round(latest - previous, 2),
        "rangeChange": round(latest - first, 2),
    }


def _body_scale_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    normalized = [
        _body_scale_row(row)
        for row in rows
        if _parse_date(row.get("Date") or row.get("date"))
    ]
    normalized = sorted(normalized, key=lambda item: str(item.get("date") or ""))
    series = normalized[-120:]
    changes = {
        "weight": _metric_change(series, "weightKg"),
        "bodyFat": _metric_change(series, "bodyFatPct"),
        "muscleMass": _metric_change(series, "muscleMassKg"),
    }
    latest = series[-1] if series else {}
    analysis = [
        {
            "label": "体重",
            "value": latest.get("weightKg"),
            "unit": "kg",
            "change": changes["weight"].get("rangeChange"),
        },
        {
            "label": "体脂率",
            "value": latest.get("bodyFatPct"),
            "unit": "%",
            "change": changes["bodyFat"].get("rangeChange"),
        },
        {
            "label": "肌肉量",
            "value": latest.get("muscleMassKg"),
            "unit": "kg",
            "change": changes["muscleMass"].get("rangeChange"),
        },
    ]
    return {
        "series": series,
        "latest": latest,
        "changes": changes,
        "analysis": analysis,
        "startDate": series[0].get("date") if series else "",
        "endDate": series[-1].get("date") if series else "",
    }


def activity_detail_payload(settings: Settings, activity_id: str, *, include_ai_advice: bool = True) -> dict[str, Any] | None:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return None
    try:
        if not _table_exists(conn, "activities"):
            return None
        activity = _one(conn, "SELECT * FROM activities WHERE activity_id = ?", (activity_id,))
        if not activity:
            return None
        laps = _rows(
            conn,
            "SELECT * FROM laps WHERE activity_id = ? ORDER BY lap_index ASC, id ASC",
            (activity_id,),
        ) if _table_exists(conn, "laps") else []
    finally:
        conn.close()
    fit_file = _activity_fit_file(settings, activity)
    if not laps and fit_file:
        laps = parse_fit_laps(fit_file, str(activity.get("activity_id") or activity_id))
    visuals = _record_visual_payload(settings, activity)
    route = _activity_route_payload(settings, activity, quality="detail")
    detail_laps = [
        {**lap, "derived": _activity_derived(lap)}
        for lap in laps
    ]
    activity_with_derived = {**activity, "derived": _activity_derived(activity, laps)}
    performance = _performance_analysis_payload(activity_with_derived, visuals, detail_laps)
    latest_ai = latest_ai_analysis(settings) if include_ai_advice else {}
    ai_advice = (latest_ai.get("activityPerformanceAdvice") or {}).get(str(activity_with_derived.get("activity_id") or ""))
    if ai_advice:
        performance["aiAdvice"] = ai_advice
        if ai_advice.get("ok") is True and ai_advice.get("metricNotes"):
            metric_notes = ai_advice.get("metricNotes") or {}
            performance["metrics"] = [
                {**metric, "aiNote": metric_notes.get(metric.get("label")) or metric.get("hint")}
                for metric in performance.get("metrics") or []
            ]
    return {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "activity": activity_with_derived,
        "recordVisuals": visuals,
        "route": route,
        "performanceAnalysis": performance,
        "laps": detail_laps,
        "files": {
            "fitAvailable": bool(fit_file),
            "fitFileName": fit_file.name if fit_file else None,
        },
    }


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


def activity_laps_csv(laps: list[dict[str, Any]]) -> str:
    fieldnames = ["lap_index", "distance_m", "duration_s", "pace_sec_per_km", "avg_hr", "calories"]
    buf = StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for lap in laps:
        derived = lap.get("derived") or {}
        writer.writerow({
            "lap_index": lap.get("lap_index"),
            "distance_m": lap.get("distance_m"),
            "duration_s": lap.get("duration_s"),
            "pace_sec_per_km": derived.get("paceSecPerKm"),
            "avg_hr": lap.get("avg_hr"),
            "calories": lap.get("calories"),
        })
    return buf.getvalue()


def activity_download_archive(settings: Settings, activity_id: str) -> dict[str, Any] | None:
    detail = activity_detail_payload(settings, activity_id, include_ai_advice=False)
    if not detail:
        return None
    activity = detail["activity"]
    safe_id = _safe_file_part(str(activity.get("activity_id") or activity_id))
    build_dir = settings.runtime_dir / "activity-downloads" / safe_id
    build_dir.mkdir(parents=True, exist_ok=True)
    json_path = build_dir / f"activity-{safe_id}.json"
    laps_path = build_dir / f"laps-{safe_id}.csv"
    json_path.write_text(json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8")
    laps_path.write_text(activity_laps_csv(detail.get("laps") or []), encoding="utf-8")

    archive = settings.runtime_dir / "activity-downloads" / f"garmin-activity-{safe_id}.zip"
    fit_file = _activity_fit_file(settings, activity)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(json_path, arcname=json_path.name)
        zf.write(laps_path, arcname=laps_path.name)
        if fit_file:
            zf.write(fit_file, arcname=f"fit/{fit_file.name}")
    return {
        "path": str(archive),
        "name": archive.name,
        "size": archive.stat().st_size,
        "activityId": activity.get("activity_id"),
        "fitIncluded": bool(fit_file),
    }


def activity_bulk_download_archive(settings: Settings, limit: int = 200) -> dict[str, Any] | None:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return None
    try:
        if not _table_exists(conn, "activities"):
            return None
        rows = _rows(
            conn,
            """
            SELECT activity_id
            FROM activities
            ORDER BY start_time DESC
            LIMIT ?
            """,
            (max(1, min(int(limit or 200), 500)),),
        )
    finally:
        conn.close()
    activity_ids = [str(row.get("activity_id")) for row in rows if row.get("activity_id")]
    if not activity_ids:
        return None

    build_dir = settings.runtime_dir / "activity-downloads" / "bulk"
    build_dir.mkdir(parents=True, exist_ok=True)
    archive = settings.runtime_dir / "activity-downloads" / f"garmin-activities-{datetime.now().strftime('%Y%m%d%H%M%S')}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        summary_csv = activities_csv(settings, limit=max(1, min(int(limit or 200), 500)))
        zf.writestr("activities.csv", summary_csv)
        zf.writestr("README.txt", "Garmin Sync batch export. Each activity includes JSON and laps CSV; FIT is included when available.\n")
        included = 0
        fit_count = 0
        for activity_id in activity_ids:
            detail = activity_detail_payload(settings, activity_id, include_ai_advice=False)
            if not detail:
                continue
            activity = detail["activity"]
            safe_id = _safe_file_part(str(activity.get("activity_id") or activity_id))
            prefix = f"activities/{safe_id}"
            zf.writestr(f"{prefix}/activity.json", json.dumps(detail, ensure_ascii=False, indent=2))
            zf.writestr(f"{prefix}/laps.csv", activity_laps_csv(detail.get("laps") or []))
            fit_file = _activity_fit_file(settings, activity)
            if fit_file:
                zf.write(fit_file, arcname=f"{prefix}/fit/{fit_file.name}")
                fit_count += 1
            included += 1
    return {
        "path": str(archive),
        "name": archive.name,
        "size": archive.stat().st_size,
        "activityCount": included,
        "fitCount": fit_count,
    }


def activities_csv(settings: Settings, limit: int = 200) -> str:
    conn = _connect(settings.activity_db_path)
    if not conn:
        return ""
    try:
        rows = _rows(
            conn,
            """
            SELECT activity_id, name, sport_type, start_time, distance_m, duration_s,
                   avg_pace_s_per_km, avg_hr, max_hr, calories, elevation_gain_m
            FROM activities
            ORDER BY start_time DESC
            LIMIT ?
            """,
            (limit,),
        )
    finally:
        conn.close()
    buf = StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()) if rows else ["activity_id"])
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def latest_report(settings: Settings) -> dict[str, Any] | None:
    reports = [
        path
        for path in settings.reports_dir.glob("garmin-daily-*")
        if path.is_dir() or path.suffix == ".zip"
    ] if settings.reports_dir.exists() else []
    reports = sorted(reports, key=lambda p: p.stat().st_mtime, reverse=True)
    if not reports:
        return None
    path = reports[0]
    if path.is_dir():
        files = sorted([item for item in path.iterdir() if item.is_file()], key=lambda item: item.name)
        return {
            "name": path.name,
            "type": "directory",
            "size": sum(item.stat().st_size for item in files),
            "fileCount": len(files),
            "files": [{"name": item.name, "size": item.stat().st_size} for item in files],
            "modifiedAt": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
        }
    return {
        "name": path.name,
        "type": "zip",
        "size": path.stat().st_size,
        "modifiedAt": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
    }
