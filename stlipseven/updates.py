# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 StlipSeven Contributors
"""Lightweight stdlib-only GitHub Releases update checker for StlipSeven."""

from __future__ import annotations

import json
import platform
import re
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import __version__

GITHUB_REPO = "manchoz/stlipseven"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"

_SEMVER_RE = re.compile(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$")


@dataclass(frozen=True)
class UpdateInfo:
    """Result of checking GitHub Releases for a newer StlipSeven version."""

    has_update: bool
    current_version: str
    latest_version: str
    release_url: str
    dmg_url: str | None = None
    notes: str = ""


def parse_version_tuple(version: str) -> tuple[int, int, int] | None:
    """Parse a semver-like string (with optional leading ``v``) into ``(major, minor, patch)``."""
    match = _SEMVER_RE.match(str(version or ""))
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    return (major, minor, patch)


def _select_macos_dmg_url(assets: object) -> str | None:
    if not isinstance(assets, list):
        return None
    machine = platform.machine().lower()
    arch_token = "arm64" if machine in ("arm64", "aarch64") else "x86_64"
    fallback_dmg: str | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name.lower().endswith(".dmg") or not url.startswith("https://"):
            continue
        if arch_token in name.lower():
            return url
        if fallback_dmg is None:
            fallback_dmg = url
    return fallback_dmg


def parse_release_payload(payload: dict[str, object], current_version: str = __version__) -> UpdateInfo:
    """Convert a GitHub Releases API JSON payload into an ``UpdateInfo`` record."""
    tag = str(payload.get("tag_name") or "").strip()
    latest_clean = tag.lstrip("vV") or current_version
    release_url = str(payload.get("html_url") or RELEASES_PAGE_URL)
    if not release_url.startswith("https://"):
        release_url = RELEASES_PAGE_URL

    cur_tuple = parse_version_tuple(current_version)
    lat_tuple = parse_version_tuple(tag)
    has_update = bool(cur_tuple is not None and lat_tuple is not None and lat_tuple > cur_tuple)

    dmg_url = _select_macos_dmg_url(payload.get("assets"))
    body = str(payload.get("body") or "").strip()
    if len(body) > 400:
        body = body[:397].rstrip() + "..."

    return UpdateInfo(
        has_update=has_update,
        current_version=current_version,
        latest_version=latest_clean,
        release_url=release_url,
        dmg_url=dmg_url,
        notes=body,
    )


def check_for_updates(
    current_version: str = __version__,
    *,
    timeout: float = 5.0,
    api_url: str = LATEST_RELEASE_API,
) -> UpdateInfo:
    """Query the GitHub Releases API for a newer version of StlipSeven."""
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"StlipSeven/{current_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Could not check for updates: {exc}") from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("GitHub Releases API returned invalid JSON.") from exc

    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected GitHub Releases API response.")

    return parse_release_payload(payload, current_version=current_version)
