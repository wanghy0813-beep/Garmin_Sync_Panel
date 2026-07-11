from __future__ import annotations

import ipaddress
import os
import re
from datetime import datetime
from typing import Any

import httpx

from .preferences import load_personal_profile


def _clean(value: Any, limit: int = 120) -> str:
    text = str(value or "").strip()
    text = " ".join(text.split())
    return text[:limit]


def client_ip_from_request(request: Any) -> str:
    forwarded = str(request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    real_ip = str(request.headers.get("x-real-ip") or "").strip()
    fallback = getattr(getattr(request, "client", None), "host", "") or ""
    return forwarded or real_ip or fallback


def _public_ip(value: str) -> str:
    text = _clean(value, 80)
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return ""
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        return ""
    return str(ip)


def locate_ip(ip_address: str, *, timeout: float = 4.0) -> dict[str, Any]:
    public_ip = _public_ip(ip_address)
    if not public_ip:
        return {"ok": False, "ip": "", "message": "当前访问 IP 无法用于公网定位"}
    url_template = os.environ.get("IP_GEOLOCATION_URL", "https://ipapi.co/{ip}/json/")
    url = url_template.format(ip=public_ip)
    try:
        response = httpx.get(url, timeout=timeout, headers={"accept": "application/json"})
        data = response.json()
    except Exception as exc:
        return {"ok": False, "ip": public_ip, "message": f"IP 定位失败：{exc}"}
    city = _clean(data.get("city") or data.get("city_name"))
    region = _clean(data.get("region") or data.get("regionName") or data.get("region_name"))
    country = _clean(data.get("country_name") or data.get("country"))
    latitude = data.get("latitude") if data.get("latitude") is not None else data.get("lat")
    longitude = data.get("longitude") if data.get("longitude") is not None else data.get("lon")
    label = " ".join(part for part in [country, region, city] if part)
    return {
        "ok": bool(city or region or country),
        "ip": public_ip,
        "city": city,
        "region": region,
        "country": country,
        "label": label,
        "latitude": latitude,
        "longitude": longitude,
        "timezone": _clean(data.get("timezone"), 80),
        "source": "ip",
    }


def locate_coordinates(latitude: float, longitude: float, *, timeout: float = 4.0) -> dict[str, Any]:
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return {"ok": False, "message": "经纬度不可用"}
    try:
        response = httpx.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"format": "jsonv2", "lat": lat, "lon": lon, "accept-language": "zh-CN"},
            timeout=timeout,
            headers={"accept": "application/json", "user-agent": "GarminSync/0.3.5 location context"},
        )
        data = response.json()
    except Exception as exc:
        return {"ok": False, "message": f"经纬度反查失败：{exc}", "latitude": lat, "longitude": lon}
    address = data.get("address") if isinstance(data.get("address"), dict) else {}
    city = _clean(address.get("city") or address.get("town") or address.get("county") or address.get("state"))
    district = _clean(address.get("city_district") or address.get("suburb") or address.get("district") or address.get("county"))
    region = _clean(address.get("state") or address.get("province"))
    country = _clean(address.get("country"))
    label = " ".join(part for part in [country, region, city, district] if part)
    return {
        "ok": bool(city or region or country),
        "city": city,
        "region": region,
        "district": district,
        "country": country,
        "label": label or _clean(data.get("display_name"), 160),
        "latitude": lat,
        "longitude": lon,
        "source": "activity-route",
    }


_KNOWN_CITY_HINTS = {
    "石家庄": {"city": "石家庄市", "region": "河北省"},
    "西安": {"city": "西安市", "region": "陕西省"},
}


def infer_activity_location(activity_name: str, latitude: Any = None, longitude: Any = None, *, message: str = "") -> dict[str, Any]:
    name = _clean(activity_name, 160)
    city = ""
    region = ""
    district = ""
    for key, value in _KNOWN_CITY_HINTS.items():
        if key in name:
            city = value["city"]
            region = value["region"]
            break
    if not city:
        city_match = re.search(r"([\u4e00-\u9fff]{2,12}市)", name)
        if city_match:
            city = city_match.group(1)
    district_match = re.search(r"([\u4e00-\u9fff]{2,12}(?:区|县))", name)
    if district_match and district_match.group(1) != city:
        district = district_match.group(1)
    label = " ".join(part for part in [region, city, district] if part)
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        lat = None
        lon = None
    if not label and lat is not None and lon is not None:
        label = "已获取经纬度，城市待确认"
    return {
        "ok": bool(label or (lat is not None and lon is not None)),
        "city": city,
        "region": region,
        "district": district,
        "country": "",
        "label": label,
        "latitude": lat,
        "longitude": lon,
        "source": "activity-route",
        "fallback": "activity-name",
        "message": message,
    }


def profile_location_context(settings: Any) -> dict[str, Any]:
    profile = load_personal_profile(settings)
    location = _clean(profile.get("weatherLocation") or " ".join(
        part for part in [profile.get("homeCity"), profile.get("homeDistrict"), profile.get("homeAddress")] if part
    ))
    return {
        "homeCity": profile.get("homeCity") or "",
        "homeDistrict": profile.get("homeDistrict") or "",
        "homeAddress": profile.get("homeAddress") or "",
        "weatherLocation": location,
        "locationSource": profile.get("locationSource") or "",
    }


def activity_location_hint(activity: dict[str, Any], settings: Any | None = None) -> dict[str, Any]:
    name = _clean(activity.get("name"), 160)
    profile_context = profile_location_context(settings) if settings is not None else {}
    candidates = []
    if name:
        candidates.append({"source": "activityName", "text": name})
    if profile_context.get("weatherLocation"):
        candidates.append({"source": "profile", "text": profile_context["weatherLocation"]})
    return {
        "activityName": name,
        "candidates": candidates[:3],
        "preferredLocation": candidates[0]["text"] if candidates else "",
        "profile": profile_context,
        "usage": "优先从运动名称识别地点；名称不明确时使用个人档案中的天气参考地点。",
    }


def _looks_like_location(text: str) -> bool:
    value = str(text or "")
    markers = ["市", "区", "县", "镇", "乡", "路", "公园", "体育场", "石家庄", "北京", "上海", "广州", "深圳"]
    return any(marker in value for marker in markers)


def _activity_date(activity: dict[str, Any]) -> str:
    text = str(activity.get("start_time") or activity.get("startTime") or "")[:10]
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return text
    except ValueError:
        return datetime.now().date().isoformat()


def _geocode(location: str, *, timeout: float) -> dict[str, Any]:
    if not location:
        return {}
    try:
        response = httpx.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": location, "count": 1, "language": "zh", "format": "json"},
            timeout=timeout,
        )
        data = response.json()
        result = (data.get("results") or [None])[0] or {}
    except Exception:
        return {}
    if result.get("latitude") is None or result.get("longitude") is None:
        return {}
    return {
        "name": _clean(result.get("name")),
        "admin1": _clean(result.get("admin1")),
        "country": _clean(result.get("country")),
        "latitude": result.get("latitude"),
        "longitude": result.get("longitude"),
        "timezone": _clean(result.get("timezone"), 80),
    }


def _nearest_hour(values: dict[str, list[Any]], target_hour: int = 12) -> dict[str, Any]:
    times = values.get("time") or []
    if not times:
        return {}
    index = min(range(len(times)), key=lambda i: abs(int(str(times[i])[11:13] or 0) - target_hour))
    return {key: rows[index] for key, rows in values.items() if isinstance(rows, list) and len(rows) > index}


def external_weather_context(activity: dict[str, Any], settings: Any, *, timeout: float = 5.0) -> dict[str, Any]:
    if os.environ.get("GARMIN_SYNC_EXTERNAL_WEATHER", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {"available": False, "reason": "external weather lookup disabled"}
    hint = activity_location_hint(activity, settings)
    location = hint.get("preferredLocation") or ""
    profile_location = ((hint.get("profile") or {}).get("weatherLocation") or "").strip()
    if not profile_location and not _looks_like_location(str(activity.get("name") or "")):
        return {"available": False, "reason": "no explicit location hint", "locationHint": hint}
    geocoded = _geocode(location, timeout=timeout)
    if not geocoded:
        return {"available": False, "reason": "location not geocoded", "locationHint": hint}
    day = _activity_date(activity)
    try:
        response = httpx.get(
            "https://archive-api.open-meteo.com/v1/archive",
            params={
                "latitude": geocoded["latitude"],
                "longitude": geocoded["longitude"],
                "start_date": day,
                "end_date": day,
                "hourly": "temperature_2m,relative_humidity_2m,apparent_temperature,wind_speed_10m,weather_code",
                "timezone": geocoded.get("timezone") or "auto",
            },
            timeout=timeout,
        )
        data = response.json()
    except Exception as exc:
        return {"available": False, "reason": f"weather lookup failed: {exc}", "locationHint": hint, "geocoded": geocoded}
    hourly = _nearest_hour(data.get("hourly") or {})
    return {
        "available": bool(hourly),
        "source": "open-meteo-archive",
        "activityDate": day,
        "locationHint": hint,
        "geocoded": geocoded,
        "hourlyNearestNoon": hourly,
        "usage": "用于补充天气、湿度、风速、体感温度；若与 FIT 温度冲突，优先说明来源差异。",
    }
