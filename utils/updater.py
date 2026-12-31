"""GitHub Releases Auto-Updater for Bot Promoções BR (Windows standalone EXE).

Checks `https://api.github.com/repos/<owner>/<repo>/releases/latest` against `APP_VERSION`,
downloads the newest Windows ZIP/EXE from official GitHub hosts only, replaces the running
executable safely via a detached updater script (preserving `sessions/` and `.env`), and
restarts the app automatically.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from version import APP_VERSION, GITHUB_REPO

logger = logging.getLogger("bot_promocoes.updater")

_ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_version_tuple(version_str: str) -> tuple[int, int, int]:
    """Parse 'v0.3.2' or '0.3.2' into (0, 3, 2)."""
    m = _SEMVER_RE.search(version_str or "")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    """Return True if `latest` is strictly newer than `current`."""
    return parse_version_tuple(latest) > parse_version_tuple(current)


def is_trusted_github_asset_url(url: str) -> bool:
    """Allow downloads strictly over HTTPS from official GitHub release hosts."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host in _ALLOWED_DOWNLOAD_HOSTS or host.endswith(".githubusercontent.com")


def select_windows_asset(assets: list[dict[str, Any]]) -> tuple[Optional[str], Optional[str]]:
    """Pick the Windows ZIP bundle first, falling back to standalone .exe asset."""
    zip_cand: tuple[Optional[str], Optional[str]] = (None, None)
    exe_cand: tuple[Optional[str], Optional[str]] = (None, None)
    for asset in assets or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name or not is_trusted_github_asset_url(url):
            continue
        low = name.lower()
        if low.endswith(".zip") and "windows" in low:
            return name, url
        if low.endswith(".zip") and zip_cand[0] is None:
            zip_cand = (name, url)
        elif low.endswith(".exe") and exe_cand[0] is None:
            exe_cand = (name, url)
    return zip_cand if zip_cand[0] else exe_cand


async def check_for_update(*, timeout: float = 6.0) -> dict[str, Any]:
    """Query GitHub Releases API to check if a newer version is available."""
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    is_frozen = bool(getattr(sys, "frozen", False))
    base_info: dict[str, Any] = {
        "update_available": False,
        "current_version": APP_VERSION,
        "latest_version": APP_VERSION,
        "release_url": f"https://github.com/{GITHUB_REPO}/releases",
        "release_notes": "",
        "asset_name": None,
        "asset_url": None,
        "is_frozen": is_frozen,
        "error": None,
    }
    try:
        async with httpx.AsyncClient(
            headers={"Accept": "application/vnd.github+json", "User-Agent": "BotPromocoesBR-Updater"},
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
        ) as client:
            resp = await client.get(api_url)
            if resp.status_code != 200:
                base_info["error"] = f"GitHub API HTTP {resp.status_code}"
                return base_info
            data = resp.json()

        tag = str(data.get("tag_name") or "").strip()
        latest_clean = tag.lstrip("vV") or APP_VERSION
        asset_name, asset_url = select_windows_asset(data.get("assets") or [])
        newer = is_newer_version(latest_clean, APP_VERSION)

        base_info.update({
            "update_available": newer and bool(asset_url),
            "latest_version": latest_clean,
            "release_url": str(data.get("html_url") or base_info["release_url"]),
            "release_notes": str(data.get("body") or "")[:600],
            "asset_name": asset_name,
            "asset_url": asset_url,
        })
        return base_info
    except Exception as exc:
        logger.debug("[updater] Update check failed: %s", exc)
        base_info["error"] = f"Update check failed: {type(exc).__name__}"
        return base_info


async def download_and_schedule_install(asset_url: str, asset_name: str) -> dict[str, Any]:
    """Download the newest release asset and launch a detached Windows self-updater script.

    Preserves `sessions/` and `.env` completely untouched.
    """
    if not getattr(sys, "frozen", False):
        return {
            "ok": False,
            "restarting": False,
            "message": "Auto-install is only available in the standalone BotPromocoesBR.exe build. Pull the latest commit with git or download the release from GitHub.",
        }

    if not is_trusted_github_asset_url(asset_url):
        return {
            "ok": False,
            "restarting": False,
            "message": "Rejected untrusted download URL (only official GitHub release assets are allowed).",
        }

    current_exe = Path(sys.executable).resolve()
    app_dir = current_exe.parent
    tmp_dir = Path(tempfile.mkdtemp(prefix="bot_promocoes_update_"))
    download_path = tmp_dir / asset_name
    stage_dir = tmp_dir / "staged"
    stage_dir.mkdir(parents=True, exist_ok=True)

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": "BotPromocoesBR-Updater"},
            timeout=httpx.Timeout(120.0),
            follow_redirects=True,
        ) as client:
            async with client.stream("GET", asset_url) as resp:
                if resp.status_code != 200:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return {"ok": False, "restarting": False, "message": f"Download failed (HTTP {resp.status_code})."}
                with download_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=131072):
                        fh.write(chunk)

        # Stage extracted files safely
        new_exe: Optional[Path] = None
        new_bat: Optional[Path] = None
        if asset_name.lower().endswith(".zip"):
            with zipfile.ZipFile(download_path, "r") as zf:
                for member in zf.infolist():
                    fname = Path(member.filename).name
                    if not fname or member.is_dir():
                        continue
                    if fname.lower().endswith(".exe") or fname.lower().endswith(".bat"):
                        target = stage_dir / fname
                        with zf.open(member, "r") as src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        if fname.lower().endswith(".exe"):
                            new_exe = target
                        elif fname.lower() == "loginstores.bat":
                            new_bat = target
        elif asset_name.lower().endswith(".exe"):
            new_exe = stage_dir / current_exe.name
            shutil.move(str(download_path), str(new_exe))

        if new_exe is None or not new_exe.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {"ok": False, "restarting": False, "message": "Downloaded archive did not contain BotPromocoesBR.exe."}

        # Write detached Windows batch script to wait for current PID, swap files, clean up, and relaunch
        pid = os.getpid()
        updater_bat = tmp_dir / "apply_update.bat"
        bat_lines = [
            "@echo off",
            "title Updating Bot Promocoes BR...",
            "echo Waiting for Bot Promocoes BR to close...",
            f":waitloop",
            f"tasklist /FI \"PID eq {pid}\" 2>NUL | find /I \"{pid}\" >NUL",
            "if not errorlevel 1 (",
            "    timeout /t 1 /nobreak >NUL",
            "    goto waitloop",
            ")",
            "timeout /t 1 /nobreak >NUL",
            f"copy /Y \"{new_exe}\" \"{current_exe}\" >NUL",
        ]
        if new_bat is not None and new_bat.exists():
            bat_lines.append(f"copy /Y \"{new_bat}\" \"{app_dir / 'LoginStores.bat'}\" >NUL")
        bat_lines.extend([
            "echo Update installed! Restarting Bot Promocoes BR...",
            f"start \"\" \"{current_exe}\"",
            f"rmdir /S /Q \"{tmp_dir}\" >NUL 2>&1",
        ])
        updater_bat.write_text("\r\n".join(bat_lines) + "\r\n", encoding="utf-8")

        creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(
            ["cmd.exe", "/c", str(updater_bat)],
            cwd=str(app_dir),
            creationflags=creation_flags,
            close_fds=True,
        )
        return {
            "ok": True,
            "restarting": True,
            "message": "Update downloaded! Restarting with the newest version...",
        }
    except Exception as exc:
        logger.warning("[updater] Install failed: %s", exc)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": False, "restarting": False, "message": f"Update install error: {type(exc).__name__}"}
