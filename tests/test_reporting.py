import csv
import json
import math
import sqlite3
import zipfile
from datetime import datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from pathlib import Path

from garmin_sync_service import ai_analysis
from garmin_sync_service import microsoft_graph_mail
from garmin_sync_service import reporting
from garmin_sync_service.mail_status import load_mail_status
from garmin_sync_service.one_time_prompt import load_one_time_prompt, save_one_time_prompt
from garmin_sync_service import dashboard
from garmin_sync_service.dashboard import activity_bulk_download_archive, activity_detail_payload, activity_download_archive, activity_page_payload, dashboard_payload, sport_profile_payload
from garmin_sync_service.preferences import save_personal_profile, settings_overview
from garmin_sync_service.reporting import generate_report, send_report_email
from garmin_sync_service.sync_runner import CommandResult, SyncRunner
from garmin_sync_service.system_status import account_status_payload, record_node_event, record_service_status, record_sync_result, system_status_payload
from tests.test_auth import settings_for


def init_activity_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute("""
            CREATE TABLE activities (
                activity_id TEXT PRIMARY KEY,
                name TEXT,
                sport_type TEXT,
                start_time TEXT,
                distance_m REAL,
                duration_s REAL,
                avg_pace_s_per_km REAL,
                avg_hr INTEGER,
                max_hr INTEGER,
                calories INTEGER,
                elevation_gain_m REAL
            )
        """)
        conn.execute("""
            INSERT INTO activities VALUES (
                'a1', 'Morning Run', 'running', '2026-06-23T06:30:00',
                5000, 1500, 300, 142, 170, 320, 12
            )
        """)
        conn.execute("""
            CREATE TABLE laps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                activity_id TEXT NOT NULL,
                lap_index INTEGER,
                distance_m REAL,
                duration_s REAL,
                avg_pace_s_per_km REAL,
                avg_hr INTEGER,
                calories INTEGER
            )
        """)
        conn.execute("""
            INSERT INTO laps (activity_id, lap_index, distance_m, duration_s, avg_pace_s_per_km, avg_hr, calories)
            VALUES ('a1', 0, 1000, 300, 300, 140, 60)
        """)
        recent = (datetime.now() - timedelta(days=1)).date().isoformat()
        older = (datetime.now() - timedelta(days=8)).date().isoformat()
        conn.execute("""
            CREATE TABLE daily_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                steps INTEGER,
                distance_m REAL,
                calories INTEGER,
                floors_climbed INTEGER
            )
        """)
        conn.executemany(
            "INSERT INTO daily_steps (date, steps, distance_m, calories, floors_climbed) VALUES (?, ?, ?, ?, ?)",
            [(older, 8000, 6200, 300, 3), (recent, 12000, 9400, 420, 5)],
        )
        conn.execute("""
            CREATE TABLE heart_rate_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                resting_hr INTEGER,
                max_hr INTEGER,
                min_hr INTEGER,
                avg_hr INTEGER
            )
        """)
        conn.executemany(
            "INSERT INTO heart_rate_data (date, resting_hr, max_hr, min_hr, avg_hr) VALUES (?, ?, ?, ?, ?)",
            [(older, 55, 165, 48, 75), (recent, 50, 160, 45, 70)],
        )
        conn.execute("""
            CREATE TABLE hrv_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                weekly_avg REAL,
                last_night_avg REAL,
                last_night_5min_high REAL,
                status TEXT
            )
        """)
        conn.executemany(
            "INSERT INTO hrv_data (date, weekly_avg, last_night_avg, last_night_5min_high, status) VALUES (?, ?, ?, ?, ?)",
            [(older, 50, 48, 80, "BALANCED"), (recent, 60, 66, 100, "BALANCED")],
        )
        conn.execute("""
            CREATE TABLE sleep_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                sleep_start TEXT,
                sleep_end TEXT,
                total_sleep_s INTEGER,
                deep_sleep_s INTEGER,
                light_sleep_s INTEGER,
                rem_sleep_s INTEGER,
                awake_s INTEGER,
                sleep_score INTEGER
            )
        """)
        conn.executemany(
            """
            INSERT INTO sleep_data (
                date, sleep_start, sleep_end, total_sleep_s, deep_sleep_s,
                light_sleep_s, rem_sleep_s, awake_s, sleep_score
            ) VALUES (?, '', '', ?, ?, ?, ?, ?, ?)
            """,
            [(older, 24000, 5000, 14000, 4000, 1000, 70), (recent, 27000, 6000, 15000, 5000, 900, 82)],
        )
        conn.execute("""
            CREATE TABLE spo2_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                avg_spo2 REAL,
                min_spo2 REAL
            )
        """)
        conn.executemany(
            "INSERT INTO spo2_data (date, avg_spo2, min_spo2) VALUES (?, ?, ?)",
            [(older, 94, 88), (recent, 96, 90)],
        )
        conn.commit()
    finally:
        conn.close()


def test_dashboard_and_report_generation(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    settings.weight_data_path.parent.mkdir(parents=True, exist_ok=True)
    settings.weight_data_path.write_text(
        json.dumps([{"Date": "2026-06-23", "Weight": 70.5, "BodyFat": 15.2, "MuscleMass": 31.4}]),
        encoding="utf-8",
    )

    payload = dashboard_payload(settings)
    assert payload["activityStats"]["total"] == 1
    assert len(payload["activityStats"]["dailyDistance"]) == 14
    assert payload["activityStats"]["dailyDistance"][-1]["date"]
    assert payload["healthSummary"]["steps"]["avgSteps"] == 10000
    assert payload["healthSummary"]["steps"]["trend"]["direction"] == "up"
    assert "comparisonLabel" in payload["healthSummary"]["steps"]["trend"]
    assert payload["healthSummary"]["steps"]["trend"]["previousRange"]["start"]
    assert payload["healthSummary"]["steps"]["trend"]["currentRange"]["end"]
    assert payload["healthSummary"]["sleep"]["avgSleepScore"] == 76
    assert payload["weight"]["latest"]["Weight"] == 70.5
    assert payload["weight"]["bodyScale"]["latest"]["weightKg"] == 70.5
    assert payload["weight"]["bodyScale"]["latest"]["bodyFatPct"] == 15.2
    assert payload["weight"]["bodyScale"]["latest"]["muscleMassKg"] == 31.4
    assert payload["periodOptions"]["years"]
    assert payload["selectedRange"]["rangeType"] == "recent60"
    assert payload["selectedRange"]["days"] == 60
    assert len(payload["activityRange"]["series"]) == 60
    assert payload["activityRange"]["summary"]["periodStart"]
    assert payload["healthRange"]["startDate"] == payload["selectedRange"]["startDate"]

    lightweight_payload = dashboard_payload(settings, include_view_data=False)
    assert lightweight_payload["systemStatus"] == {}
    assert lightweight_payload["latestReport"] is None
    assert lightweight_payload["activities"] == []
    assert lightweight_payload["activityStats"] == {}
    assert lightweight_payload["drilldowns"] == {}
    assert lightweight_payload["activityRange"]["summary"]["periodStart"]
    assert lightweight_payload["healthRange"]["startDate"] == lightweight_payload["selectedRange"]["startDate"]

    recent30_payload = dashboard_payload(settings, range_type="recent30")
    assert recent30_payload["selectedRange"]["label"] == "近 30 天"
    assert len(recent30_payload["activityRange"]["series"]) == 30

    month_payload = dashboard_payload(settings, range_type="month", year=2026, month=6)
    assert month_payload["selectedRange"]["startDate"] == "2026-06-01"
    assert month_payload["selectedRange"]["endDate"] == "2026-06-30"
    assert len(month_payload["activityRange"]["series"]) == 30

    week_payload = dashboard_payload(settings, range_type="week", week_start="2026-06-21")
    assert week_payload["selectedRange"]["startDate"] == "2026-06-21"
    assert week_payload["selectedRange"]["endDate"] == "2026-06-27"
    assert len(week_payload["activityRange"]["series"]) == 7

    conn = sqlite3.connect(settings.activity_db_path)
    try:
        conn.execute(
            """
            INSERT INTO activities VALUES (
                'a2', 'Evening Run', 'running', '2026-06-24T18:30:00',
                3000, 1000, 333, 135, 160, 200, 5
            )
            """
        )
        conn.execute(
            """
            INSERT INTO activities(activity_id, name, sport_type, start_time, distance_m, duration_s, avg_pace_s_per_km, avg_hr, max_hr, calories, elevation_gain_m)
            VALUES (
                'a0', 'Previous Month Run', 'running', '2026-05-31T18:30:00',
                5000, 1600, 320, 140, 162, 300, 8
            )
            """
        )
        conn.commit()
    finally:
        conn.close()
    page_1 = activity_page_payload(settings, range_type="month", year=2026, month=6, limit=1, offset=0)
    page_2 = activity_page_payload(settings, range_type="month", year=2026, month=6, limit=1, offset=1)
    assert page_1["total"] == 2
    assert page_1["hasMore"] is True
    assert page_1["nextOffset"] == 1
    assert page_1["activities"][0]["activity_id"] == "a2"
    assert page_2["hasMore"] is False
    assert page_2["activities"][0]["activity_id"] == "a1"
    visible_page = activity_page_payload(settings, range_type="month", year=2026, month=6, start_date="2026-05-31", end_date="2026-07-11", limit=10)
    assert visible_page["total"] == 3
    assert visible_page["selectedRange"]["startDate"] == "2026-06-01"
    assert {item["activity_id"] for item in visible_page["activities"]} == {"a0", "a1", "a2"}

    quarter_payload = dashboard_payload(settings, range_type="quarter", year=2026, quarter=2)
    assert quarter_payload["selectedRange"]["label"] == "2026 Q2"
    assert quarter_payload["healthRange"]["endDate"] == quarter_payload["selectedRange"]["endDate"]

    ai_payload = dashboard_payload(settings, include_long_range=True)
    assert ai_payload["longRangeContext"]["days"] == 120
    assert len(ai_payload["longRangeContext"]["activityDaily"]) == 120
    assert len(ai_payload["longRangeContext"]["healthDaily"]) == 120

    report = generate_report(settings, {"ok": True})
    assert report["ok"] is True
    report_path = Path(report["path"])
    assert report_path.exists()
    assert report_path.is_dir()
    file_names = {item["name"] for item in report["files"]}
    attachment_names = {item["name"] for item in report["attachments"]}
    assert {
        "activity_summary.json",
        "laps.csv",
        "records.csv",
        "km_summary.csv",
        "segment_summary.csv",
        "hr_zone_summary.csv",
        "drift_summary.json",
        "training_effect.json",
        "weather_summary.json",
        "latest_health_snapshot.json",
        "health_summary.json",
        "one_time_context.json",
        "recent_activities.csv",
        "daily_distance.csv",
        "long_range_activity_daily.csv",
        "long_range_health_daily.csv",
        "long_range_period_summary.json",
        "README_ATTACHMENTS.md",
    }.issubset(file_names)
    assert {
        "km_summary.csv",
        "segment_summary.csv",
        "hr_zone_summary.csv",
        "drift_summary.json",
        "training_effect.json",
        "weather_summary.json",
    }.issubset(attachment_names)
    assert {"latest_health_snapshot.json", "one_time_context.json"}.issubset(attachment_names)
    assert "records.csv" not in attachment_names
    assert "records_5s.csv" not in attachment_names
    assert not any(name.endswith(".zip") for name in attachment_names)
    assert "activity_summary.json" not in attachment_names
    assert "laps.csv" not in attachment_names
    assert "summary.md" not in attachment_names
    assert "README_ATTACHMENTS.md" not in attachment_names
    km_rows = list(csv.DictReader(StringIO((report_path / "km_summary.csv").read_text(encoding="utf-8"))))
    assert km_rows[0]["duration_s"] == "333.3"
    assert km_rows[0]["pace_s_per_km"] == "333.3"
    zone_rows = list(csv.DictReader(StringIO((report_path / "hr_zone_summary.csv").read_text(encoding="utf-8"))))
    zone_by_name = {row["zone"]: row for row in zone_rows}
    assert zone_by_name["Z1"]["time_s"] == "1000.0"
    assert zone_by_name["Z1"]["percent_time"] == "100.0"


def test_send_report_email_skips_when_smtp_not_configured(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    report = generate_report(settings, {"ok": True})
    result = send_report_email(settings, report)
    assert result["skipped"] is True


def test_send_report_email_attaches_uncompressed_files(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{
        **settings.__dict__,
        "smtp_host": "smtp.example.com",
        "smtp_username": "runner@example.com",
        "smtp_password": "secret",
        "smtp_from": "Garmin Sync <runner@example.com>",
        "smtp_to": "target@example.com",
    })
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    report = generate_report(settings, {"ok": True})
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            self.host = host
            self.port = port
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def login(self, username, password):
            sent.append(("login", username, password))

        def send_message(self, message):
            sent.append(("message", message))

    monkeypatch.setattr("garmin_sync_service.reporting.smtplib.SMTP_SSL", FakeSMTP)
    result = send_report_email(settings, report)

    assert result["ok"] is True
    assert result["sentAt"]
    assert "activity_summary.json" not in result["attachments"]
    assert "laps.csv" not in result["attachments"]
    assert settings.mail_status_path.exists()
    message = [item[1] for item in sent if item[0] == "message"][0]
    filenames = [part.get_filename() for part in message.iter_attachments()]
    assert "activity_summary.json" not in filenames
    assert "laps.csv" not in filenames
    assert "km_summary.csv" in filenames
    assert "segment_summary.csv" in filenames
    assert "hr_zone_summary.csv" in filenames
    assert "drift_summary.json" in filenames
    assert "training_effect.json" in filenames
    assert "weather_summary.json" in filenames
    assert "health_summary.json" in filenames
    assert "latest_health_snapshot.json" in filenames
    assert "one_time_context.json" in filenames
    assert "long_range_activity_daily.csv" in filenames
    assert "long_range_health_daily.csv" in filenames
    assert "long_range_period_summary.json" in filenames
    assert "records.csv" not in filenames
    assert not any(str(name).endswith(".zip") for name in filenames)
    assert load_mail_status(settings)["lastActivityId"] == "a1"


def test_report_skips_latest_activity_attachments_after_activity_was_sent(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    settings.mail_status_path.write_text(json.dumps({"lastActivityId": "a1", "lastSentAt": "2026-06-24T13:50:00"}), encoding="utf-8")

    report = generate_report(settings, {"ok": True})
    attachment_names = {item["name"] for item in report["attachments"]}

    assert report["latestActivityId"] == "a1"
    assert report["latestActivityIncluded"] is False
    assert "km_summary.csv" not in attachment_names
    assert "segment_summary.csv" not in attachment_names
    assert "hr_zone_summary.csv" not in attachment_names
    assert "drift_summary.json" not in attachment_names
    assert "training_effect.json" not in attachment_names
    assert "weather_summary.json" not in attachment_names
    assert {
        "health_summary.json",
        "latest_health_snapshot.json",
        "long_range_activity_daily.csv",
        "long_range_health_daily.csv",
        "long_range_period_summary.json",
        "one_time_context.json",
        "weight.csv",
    }.issubset(attachment_names)
    assert "本条运动已随之前邮件发送过" in report["summary"]


def test_report_marks_correction_when_mail_already_sent_today(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{
        **settings.__dict__,
        "smtp_host": "smtp.example.com",
        "smtp_username": "runner@example.com",
        "smtp_password": "secret",
        "smtp_from": "Garmin Sync <runner@example.com>",
        "smtp_to": "target@example.com",
    })
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    settings.mail_status_path.write_text(
        json.dumps({"lastSentAt": datetime.now().isoformat(timespec="seconds"), "lastActivityId": "a1"}),
        encoding="utf-8",
    )
    report = generate_report(settings, {"ok": True})
    attachment_names = {item["name"] for item in report["attachments"]}
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def login(self, username, password):
            pass

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr("garmin_sync_service.reporting.smtplib.SMTP_SSL", FakeSMTP)
    result = send_report_email(settings, report)

    assert report["correction"] is True
    assert report["latestActivityIncluded"] is True
    assert "更正" in report["subject"]
    assert "更正/补发" in report["summary"]
    assert {
        "km_summary.csv",
        "segment_summary.csv",
        "hr_zone_summary.csv",
        "drift_summary.json",
        "training_effect.json",
        "weather_summary.json",
    }.issubset(attachment_names)
    assert result["ok"] is True
    assert "更正" in sent[0]["Subject"]


def test_activity_detail_and_download_archive(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "a1.fit").write_bytes(b"FIT")
    monkeypatch.setattr(
        "garmin_sync_service.dashboard.parse_fit_record_rows",
        lambda path: ([
            {"elapsed_s": 0, "distance_m": 0, "heart_rate": 140, "cadence": 168, "power_w": 220, "altitude_m": 10, "latitude": 38.0, "longitude": 114.0},
            {"elapsed_s": 100, "distance_m": 400, "heart_rate": 150, "cadence": 170, "power_w": 230, "altitude_m": 11, "latitude": 38.001, "longitude": 114.001},
            {"elapsed_s": 205, "distance_m": 800, "heart_rate": 155, "cadence": 172, "power_w": 235, "altitude_m": 12, "latitude": 38.002, "longitude": 114.002},
            {"elapsed_s": 315, "distance_m": 1200, "heart_rate": 160, "cadence": 174, "power_w": 240, "altitude_m": 13, "latitude": 38.003, "longitude": 114.003},
            ], {"available": True, "fitFile": path.name, "records": 4, "parser": "test"}),
    )
    settings.ai_analysis_path.write_text(json.dumps({
        "ok": True,
        "generatedAt": "2026-06-24T00:00:00",
        "activityPerformanceAdvice": {
            "a1": {
                "ok": True,
                "source": "daily_ai_json",
                "title": "AI 节奏判断",
                "focus": "配速控制",
                "risk": "低",
                "notes": ["AI 结合分段判断节奏稳定"],
                "metricNotes": {"训练负荷": "本次负荷适中"},
                "dataConfidence": "medium",
            }
        },
    }, ensure_ascii=False), encoding="utf-8")

    detail = activity_detail_payload(settings, "a1")
    assert detail["activity"]["name"] == "Morning Run"
    assert detail["activity"]["derived"]["distanceKm"] == 5
    assert detail["laps"][0]["derived"]["paceSecPerKm"] == 300
    assert detail["recordVisuals"]["trackSummary"]["completedLaps"] == 3
    assert detail["recordVisuals"]["trackSummary"]["estimatedLaps"] == 3
    assert len(detail["recordVisuals"]["trackSplits"]) == 3
    assert detail["recordVisuals"]["trackSplits"][0]["label"] == "第 1 圈"
    assert detail["recordVisuals"]["trackSplits"][0]["distanceM"] == 400
    assert detail["recordVisuals"]["trackSplits"][0]["paceSecPerKm"] == 250
    assert detail["recordVisuals"]["kmSplits"][0]["label"] == "1 KM"
    assert detail["recordVisuals"]["kmSplits"][0]["distanceM"] == 1000
    assert detail["recordVisuals"]["cumulativeSeries"][-1]["distanceKm"] == 1.2
    assert detail["route"]["available"] is True
    assert detail["route"]["coordinateSource"] == "degrees"
    assert detail["performanceAnalysis"]["available"] is True
    assert detail["performanceAnalysis"]["summary"]["splitCount"] >= 2
    assert detail["performanceAnalysis"]["summary"]["paceStabilityScore"] > 0
    assert detail["performanceAnalysis"]["chartRows"][0]["paceSecPerKm"] == 260
    assert "训练负荷" in {item["label"] for item in detail["performanceAnalysis"]["metrics"]}
    assert detail["performanceAnalysis"]["aiAdvice"]["title"] == "AI 节奏判断"
    assert detail["performanceAnalysis"]["metrics"][0]["aiNote"] == "本次负荷适中"

    archive = activity_download_archive(settings, "a1")
    assert archive["fitIncluded"] is True
    with zipfile.ZipFile(archive["path"]) as zf:
        names = set(zf.namelist())
    assert "activity-a1.json" in names
    assert "laps-a1.csv" in names
    assert "fit/a1.fit" in names


def test_route_points_preserve_degrees_convert_semicircles_and_drop_outliers(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "a1.fit").write_bytes(b"FIT")
    activity = {"activity_id": "a1", "name": "石家庄市 - 基础训练", "sport_type": "running"}
    scale = 2147483648.0 / 180.0
    rows = [
        {"elapsed_s": 0, "distance_m": 0, "latitude": 38.0, "longitude": 114.0},
        {"elapsed_s": 10, "distance_m": 30, "latitude": 38.0001, "longitude": 114.0001},
        {"elapsed_s": 11, "distance_m": 35, "latitude": 1.0, "longitude": 1.0},
        {"elapsed_s": 20, "distance_m": 60, "latitude": 38.0002 * scale, "longitude": 114.0002 * scale},
    ]
    monkeypatch.setattr(dashboard, "parse_fit_record_rows", lambda path: (rows, {"available": True, "fitFile": path.name, "records": len(rows)}))

    route = dashboard._route_points(settings, activity, limit=20)

    assert route["available"] is True
    assert route["droppedOutliers"] == 1
    assert route["coordinateSource"] == "degrees+semicircles"
    assert route["points"][0]["lat"] == 38.0
    assert route["points"][0]["lon"] == 114.0
    assert route["points"][-1]["lat"] == 38.0002
    assert route["points"][-1]["lon"] == 114.0002


def test_track_loop_route_uses_dense_distance_sampling(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "track.fit").write_bytes(b"FIT")
    activity = {"activity_id": "track", "name": "西安市 - 长距离跑", "sport_type": "running"}
    rows = []
    center_lat = 34.25
    center_lon = 108.94
    total_points = 360
    for index in range(total_points):
        angle = (index / 36) * 2 * 3.141592653589793
        rows.append({
            "elapsed_s": index * 6,
            "distance_m": index * (4000 / (total_points - 1)),
            "latitude": center_lat + 0.0012 * math.sin(angle),
            "longitude": center_lon + 0.0019 * math.cos(angle),
        })
    monkeypatch.setattr(dashboard, "parse_fit_record_rows", lambda path: (rows, {"available": True, "fitFile": path.name, "records": len(rows)}))

    route = dashboard._route_points(settings, activity, limit=30)

    assert route["available"] is True
    assert route["smallLoopRoute"] is True
    assert route["simplifiedPoints"] > 80
    assert route["displayLimit"] > 30
    assert route["simplifiedPoints"] <= route["displayLimit"]


def test_high_precision_race_route_keeps_dense_normal_distance_points(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "race.fit").write_bytes(b"FIT")
    activity = {"activity_id": "race", "name": "银川市 - 半程马拉松比赛", "sport_type": "running"}
    rows = []
    total_points = 1500
    for index in range(total_points):
        ratio = index / (total_points - 1)
        rows.append({
            "elapsed_s": index * 5,
            "distance_m": ratio * 21097.5,
            "latitude": 38.45 + ratio * 0.055,
            "longitude": 106.20 + math.sin(ratio * math.pi * 2) * 0.018,
        })
    monkeypatch.setattr(dashboard, "parse_fit_record_rows", lambda path: (rows, {"available": True, "fitFile": path.name, "records": len(rows)}))

    route = dashboard._route_points(settings, activity, limit=1200)

    assert route["available"] is True
    assert route["smallLoopRoute"] is False
    assert route["highPrecisionRoute"] is True
    assert route["displayLimit"] >= 1200
    assert route["simplifiedPoints"] == total_points
    assert route["points"][0]["lat"] < route["points"][-1]["lat"]


def test_route_render_payloads_strip_points_and_group_svg_paths(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "render.fit").write_bytes(b"FIT")
    conn = sqlite3.connect(settings.activity_db_path)
    try:
        conn.execute(
            "INSERT INTO activities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("render", "银川市 - 半程马拉松比赛", "running", "2026-07-01T07:00:00", 21097, 8580, 407, 158, 182, 1300, 80),
        )
        conn.commit()
    finally:
        conn.close()
    rows = []
    for index in range(900):
        ratio = index / 899
        rows.append({
            "elapsed_s": index * 5,
            "distance_m": ratio * 21097.5,
            "latitude": 38.45 + ratio * 0.055,
            "longitude": 106.20 + math.sin(ratio * math.pi * 2) * 0.018,
            "speed_mps": 2.8 + ratio,
        })
    monkeypatch.setattr(dashboard, "parse_fit_record_rows", lambda path: (rows, {"available": True, "fitFile": path.name, "records": len(rows)}))

    detail = activity_detail_payload(settings, "render", include_ai_advice=False)
    route = detail["route"]
    zoom = dashboard.activity_route_payload(settings, "render", quality="zoom")

    assert "points" not in route
    assert route["render"]["quality"] == "detail"
    assert route["render"]["type"] == "svg"
    assert route["render"]["width"] == 640
    assert len(route["render"]["speedPaths"]) <= 6
    assert route["render"]["start"]["x"] >= 0
    assert route["render"]["end"]["y"] >= 0
    assert "points" not in zoom
    assert zoom["render"]["quality"] == "zoom"
    assert zoom["render"]["width"] == 1440
    assert zoom["pointCount"] == 900


def test_route_thumbnail_png_is_cached(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "thumb.fit").write_bytes(b"FIT")
    conn = sqlite3.connect(settings.activity_db_path)
    try:
        conn.execute(
            "INSERT INTO activities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("thumb", "西安市 - 长距离跑", "running", "2026-07-01T07:00:00", 15000, 5400, 360, 150, 170, 120, 20),
        )
        conn.commit()
    finally:
        conn.close()
    rows = []
    for index in range(240):
        angle = (index / 40) * 2 * math.pi
        rows.append({
            "elapsed_s": index * 5,
            "distance_m": index * 60,
            "latitude": 34.25 + 0.0012 * math.sin(angle),
            "longitude": 108.94 + 0.0019 * math.cos(angle),
            "speed_mps": 3.0 + (index % 30) / 100,
        })
    monkeypatch.setattr(dashboard, "parse_fit_record_rows", lambda path: (rows, {"available": True, "fitFile": path.name, "records": len(rows)}))

    first = dashboard.activity_route_thumbnail_file(settings, "thumb", quality="archive")
    second = dashboard.activity_route_thumbnail_file(settings, "thumb", quality="archive")

    assert first == second
    assert first.exists()
    assert first.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert first.stat().st_size > 1000
    from PIL import Image
    with Image.open(first) as image:
        assert image.size == (1280, 760)


def test_route_points_are_cached_by_fit_fingerprint(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "cached.fit").write_bytes(b"FIT")
    activity = {"activity_id": "cached", "name": "石家庄市 - 基础训练", "sport_type": "running"}
    calls = {"count": 0}

    def parse(path):
        calls["count"] += 1
        return ([
            {"elapsed_s": 0, "distance_m": 0, "latitude": 38.0, "longitude": 114.0},
            {"elapsed_s": 10, "distance_m": 30, "latitude": 38.0001, "longitude": 114.0001},
        ], {"available": True, "fitFile": path.name, "records": 2})

    monkeypatch.setattr(dashboard, "parse_fit_record_rows", parse)

    first = dashboard._route_points(settings, activity, limit=20)
    second = dashboard._route_points(settings, activity, limit=20)

    assert calls["count"] == 1
    assert first["cache"]["hit"] is False
    assert second["cache"]["hit"] is True
    assert second["points"] == first["points"]


def test_activity_bulk_download_archive_includes_activity_files(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "a1.fit").write_bytes(b"FIT")

    archive = activity_bulk_download_archive(settings, limit=20)
    assert archive["activityCount"] == 1
    assert archive["fitCount"] == 1
    with zipfile.ZipFile(archive["path"]) as zf:
        names = set(zf.namelist())
    assert "activities.csv" in names
    assert "activities/a1/activity.json" in names
    assert "activities/a1/laps.csv" in names
    assert "activities/a1/fit/a1.fit" in names


def test_activity_detail_falls_back_to_fit_laps_when_db_laps_missing(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    conn = sqlite3.connect(settings.activity_db_path)
    try:
        conn.execute("DELETE FROM laps WHERE activity_id = 'a1'")
        conn.commit()
    finally:
        conn.close()
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "a1.fit").write_bytes(b"FIT")

    monkeypatch.setattr(
        "garmin_sync_service.dashboard.parse_fit_laps",
        lambda path, activity_id: [{
            "id": None,
            "activity_id": activity_id,
            "lap_index": 0,
            "distance_m": 1000,
            "duration_s": 310,
            "avg_pace_s_per_km": 310,
            "avg_hr": 145,
            "calories": 62,
        }],
    )

    detail = activity_detail_payload(settings, "a1")
    assert detail["activity"]["derived"]["lapCount"] == 1
    assert detail["laps"][0]["source"] if "source" in detail["laps"][0] else True
    assert detail["laps"][0]["derived"]["paceSecPerKm"] == 310


def test_records_csv_falls_back_to_fitparse_when_fit_tool_fails(tmp_path, monkeypatch):
    from garmin_sync_service import reporting

    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    fit_dir = settings.activity_project_dir / "data" / "fit_files"
    fit_dir.mkdir(parents=True, exist_ok=True)
    (fit_dir / "a1.fit").write_bytes(b"FIT")

    def fail_primary(path):
        raise UnicodeDecodeError("utf-8", b"\xae", 0, 1, "invalid start byte")

    monkeypatch.setattr("fit_tool.fit_file.FitFile.from_file", fail_primary)
    monkeypatch.setattr(
        reporting,
        "parse_fit_record_rows",
        lambda path: ([
            {
                "timestamp": "2026-06-23T06:30:00",
                "elapsed_s": 0,
                "distance_m": 0,
                "distance_km": 0,
                "heart_rate": 120,
                "pace_sec_per_km": "",
                "speed_mps": "",
                "cadence": 80,
                "power_w": 210,
                "altitude_m": "",
                "latitude": "",
                "longitude": "",
                "temperature_c": "",
            }
        ], {"available": True, "fitFile": "a1.fit", "records": 1, "parser": "fitparse"}),
    )

    csv_text, meta = reporting._fit_records_csv(settings, {"activity_id": "a1"})
    assert meta["available"] is True
    assert meta["parser"] == "fitparse"
    assert "primaryError" in meta
    assert "heart_rate" in csv_text
    assert "120" in csv_text


def test_record_aggregate_files_summarize_km_zones_and_drift():
    records = [
        {"elapsed_s": 0, "distance_m": 0, "heart_rate": 140, "power_w": 220, "cadence": 168, "temperature_c": 28, "altitude_m": 10},
        {"elapsed_s": 300, "distance_m": 1000, "heart_rate": 150, "power_w": 235, "cadence": 170, "temperature_c": 29, "altitude_m": 15},
        {"elapsed_s": 620, "distance_m": 2000, "heart_rate": 160, "power_w": 245, "cadence": 172, "temperature_c": 30, "altitude_m": 18},
    ]

    km_rows = list(csv.DictReader(StringIO(reporting._km_summary_csv(records))))
    assert [row["km"] for row in km_rows] == ["1", "2"]
    assert km_rows[0]["distance_km"] == "1.0"
    assert km_rows[0]["duration_s"] == "300.0"
    assert km_rows[0]["pace_s_per_km"] == "300.0"
    assert km_rows[0]["avg_hr"] == "150.0"

    zone_rows = list(csv.DictReader(StringIO(reporting._hr_zone_summary_csv(records))))
    zone_by_name = {row["zone"]: row for row in zone_rows}
    assert zone_by_name["Z2"]["time_s"] == "300.0"
    assert zone_by_name["Z3"]["time_s"] == "320.0"
    assert zone_by_name["Z2"]["distance_km"] == "1.0"
    assert zone_by_name["Z3"]["distance_km"] == "1.0"

    drift = reporting._drift_summary(records, {"available": True, "records": 3})
    assert drift["available"] is True
    assert drift["splitBy"] == "distance"
    assert drift["first_half"]["pace_s_per_km"] == 300.0
    assert drift["second_half"]["pace_s_per_km"] == 320.0
    assert drift["changes"]["heart_rate_drift_pct"] == 6.7
    assert drift["changes"]["negative_split"] is False


def test_report_attaches_5s_records_when_fit_records_are_available(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    records = [
        {"elapsed_s": 0, "distance_m": 0, "heart_rate": 140, "pace_sec_per_km": 300},
        {"elapsed_s": 1, "distance_m": 3, "heart_rate": 141, "pace_sec_per_km": 300},
        {"elapsed_s": 5, "distance_m": 16, "heart_rate": 145, "pace_sec_per_km": 300},
        {"elapsed_s": 9, "distance_m": 30, "heart_rate": 148, "pace_sec_per_km": 300},
        {"elapsed_s": 10, "distance_m": 33, "heart_rate": 150, "pace_sec_per_km": 300},
    ]
    monkeypatch.setattr(
        reporting,
        "_fit_record_rows",
        lambda settings, activity: (records, {"available": True, "fitFile": "a1.fit", "records": len(records)}),
    )

    report = generate_report(settings, {"ok": True})
    attachment_names = {item["name"] for item in report["attachments"]}
    report_path = Path(report["path"])
    rows = list(csv.DictReader(StringIO((report_path / "records_5s.csv").read_text(encoding="utf-8"))))

    assert "records_5s.csv" in attachment_names
    assert [row["elapsed_s"] for row in rows] == ["0", "5", "10"]
    assert "records.csv" not in attachment_names


def test_report_derives_elapsed_from_numeric_fit_timestamps(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    records = [
        {"timestamp": "1783347730000", "elapsed_s": "", "distance_m": 0, "heart_rate": 140, "pace_sec_per_km": 300, "temperature_c": 31},
        {"timestamp": "1783347731000", "elapsed_s": "", "distance_m": 3, "heart_rate": 141, "pace_sec_per_km": 300, "temperature_c": 31},
        {"timestamp": "1783347735000", "elapsed_s": "", "distance_m": 16, "heart_rate": 145, "pace_sec_per_km": 300, "temperature_c": 32},
        {"timestamp": "1783347739000", "elapsed_s": "", "distance_m": 30, "heart_rate": 148, "pace_sec_per_km": 300, "temperature_c": 32},
        {"timestamp": "1783347740000", "elapsed_s": "", "distance_m": 33, "heart_rate": 150, "pace_sec_per_km": 300, "temperature_c": 32},
    ]
    monkeypatch.setattr(
        reporting,
        "_fit_record_rows",
        lambda settings, activity: (records, {"available": True, "fitFile": "a1.fit", "records": len(records), "parser": "fitparse"}),
    )

    report = generate_report(settings, {"ok": True})
    report_path = Path(report["path"])
    sampled_rows = list(csv.DictReader(StringIO((report_path / "records_5s.csv").read_text(encoding="utf-8"))))
    km_rows = list(csv.DictReader(StringIO((report_path / "km_summary.csv").read_text(encoding="utf-8"))))
    weather = json.loads((report_path / "weather_summary.json").read_text(encoding="utf-8"))

    assert [row["elapsed_s"] for row in sampled_rows] == ["0.0", "5.0", "10.0"]
    assert float(km_rows[0]["duration_s"]) > 0
    assert km_rows[0]["pace_s_per_km"]
    assert weather["temperature"]["avgC"] == 31.6
    assert "weather_summary.json" in {item["name"] for item in report["attachments"]}


def test_sync_runner_status_tracks_progress_and_last_sync(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    runner = SyncRunner(settings)

    def fake_run(name, command, cwd):
        now = datetime.now().isoformat(timespec="seconds")
        status = runner.status()
        assert status["running"] is True
        assert status["currentStep"] == name
        return CommandResult(
            name=name,
            command=command,
            cwd=str(cwd),
            returncode=0,
            started_at=now,
            finished_at=now,
            stdout_tail="",
            stderr_tail="",
        )

    monkeypatch.setattr(runner, "_run", fake_run)
    result = runner.run_all()
    status = runner.status()
    assert result["ok"] is True
    assert status["running"] is False
    assert status["state"] == "success"
    assert status["lastSyncAt"] == result["finishedAt"]
    assert status["lastSuccessAt"] == result["finishedAt"]
    assert status["progress"]["percent"] == 100


def test_ai_analysis_cache_deduplicates_and_omits_activity_names(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{**settings.__dict__, "mimo_api_key": "test-key"})
    settings.ensure_dirs()
    save_personal_profile(settings, {"sex": "male", "age": "35", "fitnessLevel": "半马训练期"})
    payload = {
        "generatedAt": "2026-06-24T00:00:00",
        "activityStats": {"total": 1, "last7Days": {}, "last30Days": {}, "bySport": [], "dailyDistance": []},
        "healthSummary": {"steps": {"avgSteps": 10000}},
        "weight": {"latest": {"Weight": 60.1}, "recent": [], "changeKg": -0.9},
        "activities": [{"activity_id": "a1", "name": "Sensitive Place Run", "sport_type": "running", "derived": {"distanceKm": 5}}],
    }
    calls = []

    def fake_post(url, headers, json, timeout):
        calls.append(json)
        return SimpleNamespace(
            status_code=200,
            content=b"{}",
            json=lambda: {
                "choices": [{
                    "message": {
                        "content": '{"summary":"分析结果","cards":[{"id":"training","title":"训练状态","kicker":"卡片","value":"有氧偏高","note":"降低强度一天","score":68,"tone":"warn","intensity":"threshold"}],"calendarCards":[{"dateOffset":0,"title":"轻松恢复","note":"降低强度观察心率","tone":"neutral","intensity":"low"}],"activityPerformanceAdvice":[{"activityId":"613648454","title":"节奏稳定","focus":"有氧控制","risk":"低","notes":["配速稳定，保持当前节奏","下次可安排轻松恢复跑"],"nextWorkout":"明天轻松跑或休息","metricNotes":{"训练负荷":"负荷可控"},"dataConfidence":"medium"}],"sections":[{"title":"总体结论","items":[{"label":"状态","text":"分析结果","tone":"good"}]}]}'
                    }
                }],
                "usage": {"total_tokens": 10},
            },
        )

    monkeypatch.setattr(ai_analysis.httpx, "post", fake_post)
    first = ai_analysis.generate_ai_analysis_if_needed(settings, payload, source_finished_at="sync-1")
    second = ai_analysis.generate_ai_analysis_if_needed(settings, payload, source_finished_at="sync-2")

    assert first["ok"] is True
    assert second["skipped"] is True
    assert len(calls) == 1
    request_text = calls[0]["messages"][1]["content"]
    assert "Sensitive Place Run" not in request_text
    assert "半马训练期" in request_text
    assert '"cards"' in request_text
    assert '"calendarCards"' in request_text
    assert '"activityPerformanceAdvice"' in request_text
    assert '"intensity"' in request_text
    assert "activityPerformanceAdvice" in first
    assert first["activityPerformanceAdvice"]["613648454"]["title"] == "节奏稳定"
    assert first["contextUsage"]["estimatedInputTokens"] > 0
    assert first["sections"][0]["title"] == "总体结论"
    assert first["cards"][0]["title"] == "训练状态"
    assert first["cards"][0]["intensity"] == "threshold"
    assert first["calendarCards"][0]["title"] == "轻松恢复"


def test_ai_analysis_recovers_sections_from_truncated_json():
    content = """
{
  "summary": "近期训练量较高",
  "sections": [
    {
      "title": "总体状态",
      "items": [
        {
          "label": "训练负荷",
          "text": "近7天跑量较高，需要控制恢复。",
          "tone": "warn"
        },
        {
          "label": "恢复",
          "text": "静息心率和HRV稳定。",
          "tone": "good"
        }
      ]
    },
    {
      "title": "运动趋势",
      "items": [
        {
          "label": "跑量"
    """
    sections = ai_analysis._content_sections(content)
    assert sections[0]["title"] == "总体状态"
    assert sections[0]["items"][0]["label"] == "训练负荷"
    assert sections[0]["items"][1]["tone"] == "good"


def test_system_status_payload_tracks_usage_data_and_history(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    settings.activity_db_path.parent.mkdir(parents=True, exist_ok=True)
    settings.activity_db_path.write_bytes(b"db")
    settings.weight_data_path.parent.mkdir(parents=True, exist_ok=True)
    settings.weight_data_path.write_text("[]", encoding="utf-8")
    (settings.reports_dir / "garmin-daily-2026-06-24.zip").write_bytes(b"zip")
    settings.ai_analysis_path.write_text(json.dumps({
        "generatedAt": "2026-06-24T00:00:00",
        "contextUsage": {
            "scope": "daily_dashboard_calendar_activity_advice",
            "inputChars": 3600,
            "estimatedInputTokens": 2000,
            "maxCompletionTokens": 1600,
            "recentActivities": 6,
            "longRangeActivityDays": 120,
            "longRangeHealthDays": 120,
        },
        "activityPerformanceAdvice": {"a1": {"title": "节奏稳定"}},
    }, ensure_ascii=False), encoding="utf-8")

    record_service_status(settings, ok=True, message="test-ok")
    payload = system_status_payload(settings)

    assert payload["memory"]["totalBytes"] >= 0
    assert payload["disk"]["totalBytes"] > 0
    assert payload["data"]["activityDbExists"] is True
    assert payload["data"]["activityDbBytes"] == 2
    assert payload["data"]["reportsCount"] == 1
    assert payload["data"]["aiContext"]["estimatedInputTokens"] == 2000
    assert payload["data"]["aiContext"]["activityAdviceCount"] == 1
    assert payload["history"][-1]["ok"] is True
    assert payload["statusBoard"]["range"]["days"] == 60
    assert len(payload["statusBoard"]["nodes"]) >= 9
    assert all(len(node["cells"]) == 60 for node in payload["statusBoard"]["nodes"])
    assert payload["version"]["version"] == "0.3.5"
    assert payload["version"]["label"] == "v0.3.5"


def test_status_board_maps_sync_mail_ai_and_unknown_days_without_private_values(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    now = datetime.now()
    settings.last_run_path.write_text(
        json.dumps(
            {
                "ok": False,
                "startedAt": (now - timedelta(minutes=2)).isoformat(timespec="seconds"),
                "finishedAt": now.isoformat(timespec="seconds"),
                "results": [
                    {
                        "name": "activity_sync",
                        "returncode": 1,
                        "started_at": (now - timedelta(minutes=2)).isoformat(timespec="seconds"),
                        "finished_at": (now - timedelta(minutes=1)).isoformat(timespec="seconds"),
                        "stdout_tail": "private output",
                        "stderr_tail": "failed",
                    },
                    {
                        "name": "health_sync",
                        "returncode": 0,
                        "started_at": (now - timedelta(minutes=1)).isoformat(timespec="seconds"),
                        "finished_at": now.isoformat(timespec="seconds"),
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    settings.mail_status_path.write_text(
        json.dumps(
            {
                "lastSentAt": now.isoformat(timespec="seconds"),
                "lastProvider": "smtp",
                "lastTo": "private@example.com",
                "lastAttachments": ["summary.md"],
                "lastTotalBytes": 1234,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    settings.ai_analysis_path.write_text(
        json.dumps(
            {
                "configured": True,
                "ok": False,
                "message": "AI 分析失败",
                "generatedAt": now.isoformat(timespec="seconds"),
                "provider": "xiaomi-mimo",
                "model": "mimo-v2.5-pro",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    payload = system_status_payload(settings)
    board = payload["statusBoard"]
    nodes = {node["id"]: node for node in board["nodes"]}

    assert board["range"]["days"] == 60
    assert nodes["garmin_activity_down"]["currentStatus"] == "failed"
    assert nodes["garmin_health_down"]["currentStatus"] == "ok"
    assert nodes["mail_delivery"]["currentStatus"] == "ok"
    assert nodes["ai_analysis"]["currentStatus"] == "failed"
    assert nodes["xiaomi_weight_up"]["cells"][0]["status"] == "unknown"
    assert "private@example.com" not in json.dumps(board, ensure_ascii=False)
    assert "stdout_tail" not in json.dumps(board, ensure_ascii=False)


def test_status_board_marks_recovered_scheduler_day_as_warning(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    now = datetime.now()
    record_node_event(
        settings,
        "scheduler",
        "failed",
        "[Errno 101] Network is unreachable",
        occurred_at=(now - timedelta(minutes=5)).isoformat(timespec="seconds"),
    )
    record_node_event(
        settings,
        "scheduler",
        "ok",
        "每日调度完成",
        occurred_at=now.isoformat(timespec="seconds"),
        details={"lastRunDate": now.date().isoformat()},
    )

    board = system_status_payload(settings)["statusBoard"]
    node = next(item for item in board["nodes"] if item["id"] == "scheduler")
    cell = next(item for item in node["cells"] if item["date"] == now.date().isoformat())

    assert cell["status"] == "warn"
    assert cell["message"] == "当日重试后成功"
    assert cell["details"]["异常事件"] == 1
    assert cell["details"]["正常事件"] == 1
    assert cell["details"]["当天恢复"] is True
    assert cell["details"]["主要异常"] == "[Errno 101] Network is unreachable"
    assert cell["details"]["最后事件"] == "每日调度完成"


def test_status_board_keeps_unrecovered_scheduler_failure_red(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    now = datetime.now()
    record_node_event(
        settings,
        "scheduler",
        "failed",
        "网络不可达",
        occurred_at=now.isoformat(timespec="seconds"),
    )

    board = system_status_payload(settings)["statusBoard"]
    node = next(item for item in board["nodes"] if item["id"] == "scheduler")
    cell = next(item for item in node["cells"] if item["date"] == now.date().isoformat())

    assert cell["status"] == "failed"
    assert cell["message"] == "网络不可达"
    assert cell["details"]["当天恢复"] is False


def test_account_status_payload_exposes_public_components_only(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    now = datetime.now()
    record_service_status(settings, ok=True, message="web ok")
    settings.last_run_path.write_text(
        json.dumps(
            {
                "ok": True,
                "finishedAt": now.isoformat(timespec="seconds"),
                "results": [
                    {
                        "name": "activity_sync",
                        "returncode": 0,
                        "started_at": (now - timedelta(seconds=8)).isoformat(timespec="seconds"),
                        "finished_at": now.isoformat(timespec="seconds"),
                        "command": ["secret"],
                        "stdout_tail": "private output",
                    },
                    {
                        "name": "weight_sync",
                        "returncode": 1,
                        "started_at": (now - timedelta(seconds=4)).isoformat(timespec="seconds"),
                        "finished_at": now.isoformat(timespec="seconds"),
                        "stderr_tail": "private failure",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    payload = account_status_payload(settings, sync_status={"running": False})

    assert payload["ok"] is False
    assert payload["status"] == "outage"
    assert payload["service"] == "garmin-sync"
    assert payload["version"] == "0.3.5"
    assert payload["checkedAt"]
    assert {item["name"] for item in payload["components"]} >= {"web", "activity-sync", "weight-sync"}
    assert next(item for item in payload["components"] if item["name"] == "activity-sync")["status"] == "operational"
    assert next(item for item in payload["components"] if item["name"] == "weight-sync")["status"] == "outage"
    assert payload["metrics"]["queuedJobs"] == 0
    assert payload["metrics"]["uptimeSeconds"] >= 0
    public_json = json.dumps(payload, ensure_ascii=False)
    assert "secret" not in public_json
    assert "stdout_tail" not in public_json
    assert "stderr_tail" not in public_json
    assert str(settings.root_dir) not in public_json


def test_record_sync_result_persists_node_history(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    now = datetime.now()
    payload = {
        "ok": True,
        "finishedAt": now.isoformat(timespec="seconds"),
        "results": [
            {
                "name": "weight_sync",
                "returncode": 0,
                "started_at": (now - timedelta(seconds=7)).isoformat(timespec="seconds"),
                "finished_at": now.isoformat(timespec="seconds"),
                "command": ["secret"],
            }
        ],
    }

    record_sync_result(settings, payload)
    board = system_status_payload(settings)["statusBoard"]
    node = next(item for item in board["nodes"] if item["id"] == "xiaomi_weight_up")

    assert node["currentStatus"] == "ok"
    assert any(cell["durationSec"] == 7 for cell in node["cells"] if cell["status"] == "ok")
    assert "secret" not in json.dumps(board, ensure_ascii=False)


def test_settings_overview_masks_mail_and_persists_profile(tmp_path):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{
        **settings.__dict__,
        "smtp_host": "smtp.example.com",
        "smtp_username": "runner@example.com",
        "smtp_password": "secret",
        "smtp_from": "Garmin Sync <runner@example.com>",
        "smtp_to": "target@example.com",
    })
    settings.ensure_dirs()
    profile = save_personal_profile(settings, {"age": "35", "trainingGoal": "提升 10km 配速"})
    overview = settings_overview(settings)

    assert profile["trainingGoal"] == "提升 10km 配速"
    assert overview["profile"]["age"] == "35"
    assert overview["mail"]["configured"] is True
    assert "secret" not in str(overview)


def test_personal_profile_birthdate_calculates_age_and_keeps_legacy_age(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    born = "2000-01-01"
    profile = save_personal_profile(settings, {"birthDate": born, "age": "99"})
    today = datetime.now().date()
    expected_years = today.year - 2000 - ((today.month, today.day) < (1, 1))

    assert profile["birthDate"] == born
    assert profile["age"] == str(expected_years)
    assert profile["ageLabel"].startswith(f"{expected_years} 岁")
    assert profile["ageExactYears"]

    legacy = save_personal_profile(settings, {"age": "35"})
    assert legacy["age"] == "35"
    assert legacy["ageLabel"] == "35 岁"


def test_one_time_prompt_accepts_structured_context(tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    saved = save_one_time_prompt(
        settings,
        "",
        {
            "fatigue": "整体疲劳 6/10",
            "sleep": "睡眠 6 小时",
            "nextWorkout": "8km 轻松跑",
            "notes": "避开中午高温",
        },
    )

    assert saved["active"] is True
    assert saved["context"]["fatigue"] == "整体疲劳 6/10"
    assert "疲劳状态：整体疲劳 6/10" in saved["prompt"]
    assert "下次训练：8km 轻松跑" in saved["prompt"]


def test_sport_profile_identifies_half_marathon_archive(monkeypatch, tmp_path):
    settings = settings_for(tmp_path)
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    conn = sqlite3.connect(settings.activity_db_path)
    try:
        conn.execute(
            "INSERT INTO activities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("hm1", "石家庄桥西区半程马拉松比赛", "running", "2026-07-01T07:00:00", 21097, 8580, 407, 158, 182, 1300, 80),
        )
        conn.execute(
            "INSERT INTO activities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("train18", "西安市 - 半马备赛_18KM_LSD", "running", "2026-04-30T07:00:00", 18250, 5844, 320, 160, 178, 900, 20),
        )
        conn.execute(
            "INSERT INTO activities VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("train20", "西安市 - 半马备赛_18KM_LSD", "running", "2026-06-27T07:00:00", 20400, 6612, 324, 164, 180, 1100, 30),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(
        dashboard,
        "_route_points",
        lambda settings, activity, limit=120: {
            "available": True,
            "points": [{"lat": 38.04, "lon": 114.46}, {"lat": 38.05, "lon": 114.48}],
            "bounds": {"minLat": 38.04, "maxLat": 38.05, "minLon": 114.46, "maxLon": 114.48},
        },
    )
    payload = sport_profile_payload(settings)
    record = next(item for item in payload["records"] if item["activityId"] == "hm1")

    assert record["profile"]["category"] == "half-marathon"
    assert record["profile"]["isRace"] is True
    assert record["route"]["available"] is True
    assert "points" not in record["route"]
    assert record["route"]["pointCount"] == 2
    assert record["route"]["thumbnailUrl"].startswith("/api/activities/hm1/route-thumbnail.png")
    assert payload["summary"]["bestHalfMarathon"]["activityId"] == "hm1"
    profiles = {item["activityId"]: item["profile"] for item in payload["records"]}
    assert profiles["train18"]["category"] == "long-run"
    assert profiles["train20"]["category"] == "long-run"
    assert profiles["train18"]["isHalfMarathonDistance"] is False
    assert profiles["train20"]["isHalfMarathonDistance"] is False


def test_graph_mail_send_uses_oauth_token_not_smtp_password(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{
        **settings.__dict__,
        "mail_provider": "microsoft_graph",
        "microsoft_graph_client_id": "client-id",
        "smtp_to": "target@example.com",
        "smtp_password": "smtp-secret",
    })
    settings.ensure_dirs()
    settings.microsoft_graph_token_path.write_text(
        json.dumps({"access_token": "access-token", "refresh_token": "refresh-token", "expires_at": 4102444800}),
        encoding="utf-8",
    )
    report_path = settings.reports_dir / "garmin-daily-2026-06-24.zip"
    report_path.write_bytes(b"zip")
    calls = []

    def fake_post(url, headers=None, json=None, data=None, timeout=None):
        calls.append({"url": url, "headers": headers or {}, "json": json, "data": data})
        return SimpleNamespace(status_code=202, content=b"", text="", json=lambda: {})

    monkeypatch.setattr(microsoft_graph_mail.requests, "post", fake_post)
    result = microsoft_graph_mail.send_report_via_graph(settings, {
        "path": str(report_path),
        "summary": "summary",
    })

    assert result["ok"] is True
    assert calls[0]["url"].endswith("/me/sendMail")
    assert calls[0]["headers"]["Authorization"] == "Bearer access-token"
    assert "smtp-secret" not in str(calls[0])
    assert calls[0]["json"]["message"]["toRecipients"][0]["emailAddress"]["address"] == "target@example.com"


def test_graph_mail_send_supports_uncompressed_report_attachments(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{
        **settings.__dict__,
        "mail_provider": "microsoft_graph",
        "microsoft_graph_client_id": "client-id",
        "smtp_to": "target@example.com",
    })
    settings.ensure_dirs()
    settings.microsoft_graph_token_path.write_text(
        json.dumps({"access_token": "access-token", "refresh_token": "refresh-token", "expires_at": 4102444800}),
        encoding="utf-8",
    )
    init_activity_db(settings.activity_db_path)
    report = generate_report(settings, {"ok": True})
    calls = []

    def fake_post(url, headers=None, json=None, data=None, timeout=None):
        calls.append({"url": url, "headers": headers or {}, "json": json, "data": data})
        return SimpleNamespace(status_code=202, content=b"", text="", json=lambda: {})

    monkeypatch.setattr(microsoft_graph_mail.requests, "post", fake_post)
    result = microsoft_graph_mail.send_report_via_graph(settings, report)

    assert result["ok"] is True
    attachments = calls[0]["json"]["message"]["attachments"]
    attachment_names = [item["name"] for item in attachments]
    assert "activity_summary.json" not in attachment_names
    assert "laps.csv" not in attachment_names
    assert "km_summary.csv" in attachment_names
    assert "segment_summary.csv" in attachment_names
    assert "hr_zone_summary.csv" in attachment_names
    assert "drift_summary.json" in attachment_names
    assert "training_effect.json" in attachment_names
    assert "weather_summary.json" in attachment_names
    assert "latest_health_snapshot.json" in attachment_names
    assert "one_time_context.json" in attachment_names
    assert "long_range_activity_daily.csv" in attachment_names
    assert "records.csv" not in attachment_names


def test_one_time_prompt_participates_in_ai_and_mail_then_deletes(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings = settings.__class__(**{
        **settings.__dict__,
        "mimo_api_key": "test-key",
        "smtp_host": "smtp.example.com",
        "smtp_username": "runner@example.com",
        "smtp_password": "secret",
        "smtp_from": "Garmin Sync <runner@example.com>",
        "smtp_to": "target@example.com",
    })
    settings.ensure_dirs()
    init_activity_db(settings.activity_db_path)
    save_one_time_prompt(settings, "今天小腿酸痛，下次计划 8km 轻松跑。")
    ai_calls = []

    def fake_post(url, headers, json, timeout):
        ai_calls.append(json)
        return SimpleNamespace(
            status_code=200,
            content=b"{}",
            json=lambda: {
                "choices": [{
                    "message": {
                        "content": '{"summary":"分析结果","cards":[{"id":"next","title":"下一步","kicker":"执行","value":"轻松跑","note":"按计划降强度","score":72,"tone":"neutral","intensity":"low"}],"calendarCards":[{"dateOffset":1,"title":"轻松跑","note":"按计划降强度","tone":"neutral","intensity":"low"}],"sections":[{"title":"本次训练评估","items":[{"label":"负荷","text":"轻松跑更合适","tone":"neutral"}]}]}'
                    }
                }],
                "usage": {"total_tokens": 10},
            },
        )

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def login(self, username, password):
            pass

        def send_message(self, message):
            pass

    monkeypatch.setattr(ai_analysis.httpx, "post", fake_post)
    monkeypatch.setattr("garmin_sync_service.reporting.smtplib.SMTP_SSL", FakeSMTP)

    payload = dashboard_payload(settings)
    analysis = ai_analysis.generate_ai_analysis_if_needed(settings, payload, force=True)
    assert analysis["ok"] is True
    assert "今天小腿酸痛" in ai_calls[0]["messages"][1]["content"]
    assert "latestActivityAggregateFiles" in ai_calls[0]["messages"][1]["content"]
    assert "km_summary.csv" in ai_calls[0]["messages"][1]["content"]
    assert "hr_zone_summary.csv" in ai_calls[0]["messages"][1]["content"]
    assert "drift_summary.json" in ai_calls[0]["messages"][1]["content"]
    assert load_one_time_prompt(settings)["aiUsed"] is True
    assert settings_overview(settings)["oneTimePrompt"]["prompt"] == "今天小腿酸痛，下次计划 8km 轻松跑。"
    assert settings.one_time_prompt_path.exists()

    report = generate_report(settings, {"ok": True})
    attachment_names = {item["name"] for item in report["attachments"]}
    assert "one_time_context.json" in attachment_names
    mail = send_report_email(settings, report)
    assert mail["ok"] is True
    assert not settings.one_time_prompt_path.exists()
