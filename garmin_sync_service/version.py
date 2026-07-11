from __future__ import annotations

import html
import os
from datetime import datetime
from pathlib import Path
from typing import Any


APP_VERSION = "0.3.5"
RELEASE_DATE = "2026-07-08"
CHANGELOG_FILE = "CHANGELOG.md"


def current_version() -> str:
    return (os.environ.get("GARMIN_SYNC_VERSION") or APP_VERSION).strip() or APP_VERSION


def asset_version() -> str:
    override = os.environ.get("GARMIN_SYNC_ASSET_VERSION")
    if override:
        return override.strip()
    static_dir = Path(__file__).with_name("static")
    latest_mtime = 0
    for name in ("dashboard.css", "dashboard.js", "app-icon.png"):
        try:
            latest_mtime = max(latest_mtime, (static_dir / name).stat().st_mtime_ns)
        except OSError:
            continue
    suffix = f"-{latest_mtime:x}" if latest_mtime else ""
    return f"v{current_version()}{suffix}"


def release_date() -> str:
    return (os.environ.get("GARMIN_SYNC_RELEASE_DATE") or RELEASE_DATE).strip()


def changelog_path(root_dir: Path) -> Path:
    return root_dir / CHANGELOG_FILE


def version_info(settings: Any | None = None) -> dict[str, Any]:
    root_dir = Path(getattr(settings, "root_dir", Path(__file__).resolve().parents[1]))
    path = changelog_path(root_dir)
    updated_at = ""
    if path.exists():
        updated_at = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    return {
        "version": current_version(),
        "label": f"v{current_version()}",
        "releaseDate": release_date(),
        "assetVersion": asset_version(),
        "changelogFile": CHANGELOG_FILE,
        "changelogAvailable": path.exists(),
        "changelogUpdatedAt": updated_at,
    }


def changelog_markdown(settings: Any | None = None) -> str:
    root_dir = Path(getattr(settings, "root_dir", Path(__file__).resolve().parents[1]))
    path = changelog_path(root_dir)
    if not path.exists():
        return "# 更新日志\n\n暂无更新日志。"
    return path.read_text(encoding="utf-8")


def changelog_payload(settings: Any | None = None) -> dict[str, Any]:
    markdown = changelog_markdown(settings)
    return {
        "version": version_info(settings),
        "markdown": markdown,
        "html": markdown_to_html(markdown),
    }


def markdown_to_html(markdown: str) -> str:
    blocks: list[str] = []
    list_items: list[str] = []
    code_lines: list[str] = []
    in_code = False

    def close_list() -> None:
        nonlocal list_items
        if list_items:
            blocks.append("<ul>" + "".join(list_items) + "</ul>")
            list_items = []

    def close_code() -> None:
        nonlocal code_lines
        if code_lines:
            blocks.append("<pre><code>" + html.escape("\n".join(code_lines)) + "</code></pre>")
            code_lines = []

    for raw_line in markdown.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                close_code()
                in_code = False
            else:
                close_list()
                in_code = True
            continue
        if in_code:
            code_lines.append(line)
            continue
        if not stripped:
            close_list()
            continue
        if stripped.startswith("- "):
            list_items.append("<li>" + inline_markdown(stripped[2:].strip()) + "</li>")
            continue
        close_list()
        if stripped.startswith("### "):
            blocks.append("<h3>" + inline_markdown(stripped[4:].strip()) + "</h3>")
        elif stripped.startswith("## "):
            blocks.append("<h2>" + inline_markdown(stripped[3:].strip()) + "</h2>")
        elif stripped.startswith("# "):
            blocks.append("<h1>" + inline_markdown(stripped[2:].strip()) + "</h1>")
        else:
            blocks.append("<p>" + inline_markdown(stripped) + "</p>")
    close_list()
    if in_code:
        close_code()
    return "\n".join(blocks)


def inline_markdown(text: str) -> str:
    parts: list[str] = []
    buffer: list[str] = []
    in_code = False

    def flush() -> None:
        if buffer:
            escaped = html.escape("".join(buffer))
            parts.append(("<code>" + escaped + "</code>") if in_code else escaped)
            buffer.clear()

    for char in text:
        if char == "`":
            flush()
            in_code = not in_code
            continue
        buffer.append(char)
    flush()
    if in_code:
        return html.escape(text)
    return "".join(parts)
