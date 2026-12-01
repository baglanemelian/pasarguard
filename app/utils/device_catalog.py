from __future__ import annotations

import asyncio
import csv
import gzip
import io
import json
import os
import re
import time
import urllib.request
from pathlib import Path

from app.utils.logger import get_logger

logger = get_logger("device-catalog")

_PLAY_DEVICES_CSV_URL = "https://storage.googleapis.com/play_public/supported_devices.csv"
_BUNDLED_CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "device_models.json.gz"
_CACHE_CATALOG_PATH = Path("data") / "device_models_cache.json.gz"
_REFRESH_INTERVAL_SECONDS = 7 * 24 * 3600

_APPLE_HARDWARE_MODELS: dict[str, str] = {
    "IPHONE10,1": "iPhone 8",
    "IPHONE10,4": "iPhone 8",
    "IPHONE10,2": "iPhone 8 Plus",
    "IPHONE10,5": "iPhone 8 Plus",
    "IPHONE10,3": "iPhone X",
    "IPHONE10,6": "iPhone X",
    "IPHONE11,2": "iPhone XS",
    "IPHONE11,4": "iPhone XS Max",
    "IPHONE11,6": "iPhone XS Max",
    "IPHONE11,8": "iPhone XR",
    "IPHONE12,1": "iPhone 11",
    "IPHONE12,3": "iPhone 11 Pro",
    "IPHONE12,5": "iPhone 11 Pro Max",
    "IPHONE12,8": "iPhone SE (2nd gen)",
    "IPHONE13,1": "iPhone 12 mini",
    "IPHONE13,2": "iPhone 12",
    "IPHONE13,3": "iPhone 12 Pro",
    "IPHONE13,4": "iPhone 12 Pro Max",
    "IPHONE14,2": "iPhone 13 Pro",
    "IPHONE14,3": "iPhone 13 Pro Max",
    "IPHONE14,4": "iPhone 13 mini",
    "IPHONE14,5": "iPhone 13",
    "IPHONE14,6": "iPhone SE (3rd gen)",
    "IPHONE14,7": "iPhone 14",
    "IPHONE14,8": "iPhone 14 Plus",
    "IPHONE15,2": "iPhone 14 Pro",
    "IPHONE15,3": "iPhone 14 Pro Max",
    "IPHONE15,4": "iPhone 15",
    "IPHONE15,5": "iPhone 15 Plus",
    "IPHONE16,1": "iPhone 15 Pro",
    "IPHONE16,2": "iPhone 15 Pro Max",
    "IPHONE17,1": "iPhone 16 Pro",
    "IPHONE17,2": "iPhone 16 Pro Max",
    "IPHONE17,3": "iPhone 16",
    "IPHONE17,4": "iPhone 16 Plus",
    "IPHONE17,5": "iPhone 16e",
    "IPHONE18,1": "iPhone 17 Pro",
    "IPHONE18,2": "iPhone 17 Pro Max",
    "IPHONE18,3": "iPhone 17",
    "IPHONE18,4": "iPhone 17 Air",
    "IPAD13,4": "iPad Pro 11-inch (3rd gen)",
    "IPAD13,8": "iPad Pro 12.9-inch (5th gen)",
    "IPAD14,3": "iPad Pro 11-inch (4th gen)",
    "IPAD14,5": "iPad Pro 12.9-inch (6th gen)",
    "IPAD16,3": "iPad Pro 11-inch (M4)",
    "IPAD16,5": "iPad Pro 13-inch (M4)",
}

_CATALOG: dict[str, str] | None = None
_REFRESH_STARTED = False


def _load_catalog() -> dict[str, str]:
    """Lazily load bundled or refreshed device model -> marketing name catalog."""
    global _CATALOG
    if _CATALOG is not None:
        return _CATALOG

    merged: dict[str, str] = dict(_APPLE_HARDWARE_MODELS)
    candidates: list[Path] = []
    if _BUNDLED_CATALOG_PATH.is_file():
        candidates.append(_BUNDLED_CATALOG_PATH)
    if _CACHE_CATALOG_PATH.is_file():
        # Prefer fresher cache if newer than bundled
        if not candidates or _CACHE_CATALOG_PATH.stat().st_mtime > _BUNDLED_CATALOG_PATH.stat().st_mtime:
            candidates.append(_CACHE_CATALOG_PATH)
        else:
            candidates.insert(0, _CACHE_CATALOG_PATH)

    for path in candidates:
        try:
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                for key, val in data.items():
                    if isinstance(key, str) and isinstance(val, str) and key.strip() and val.strip():
                        merged[key.strip().upper()] = val.strip()
        except Exception as exc:
            logger.debug(f"Could not read device catalog {path}: {exc}")

    _CATALOG = merged
    return _CATALOG


def _clean_model_token(raw_model: str) -> str:
    cleaned = re.sub(r"\s*Build\/[a-zA-Z0-9._-]+.*$", "", raw_model, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", cleaned)
    return cleaned.strip().upper()


def resolve_marketing_name(raw_model: str | None) -> str:
    """Resolve a raw device model identifier (e.g. 'SM-S938B/DS') to its official marketing name."""
    if not raw_model or not str(raw_model).strip():
        return ""

    catalog = _load_catalog()
    raw_upper = str(raw_model).strip().upper()

    # 1. Exact match
    if raw_upper in catalog:
        return catalog[raw_upper]

    # 2. Clean Build/... or parentheticals
    cleaned = _clean_model_token(raw_upper)
    if cleaned in catalog:
        return catalog[cleaned]

    # 3. Strip dual-SIM / carrier suffix after '/' (e.g. SM-S938B/DS -> SM-S938B)
    if "/" in cleaned:
        base_slash = cleaned.split("/", 1)[0].strip()
        if base_slash in catalog:
            return catalog[base_slash]
        cleaned = base_slash

    # 4. Samsung regional model fallback (e.g. SM-S938U1 / SM-S938N -> SM-S938B / SM-S938U)
    sm_match = re.match(r"^(SM-[A-Z]\d{3})[A-Z0-9]+$", cleaned)
    if sm_match:
        prefix = sm_match.group(1)
        for suffix in ("B", "U", "N", "W", "0", "F", "E"):
            candidate = f"{prefix}{suffix}"
            if candidate in catalog:
                return catalog[candidate]
        for key, name in catalog.items():
            if key.startswith(prefix):
                return name

    # 5. Mac model identifiers (e.g. MacBookPro18,1)
    if cleaned.startswith("MACBOOKPRO"):
        return "MacBook Pro"
    if cleaned.startswith("MACBOOKAIR"):
        return "MacBook Air"
    if cleaned.startswith("MACMINI"):
        return "Mac mini"
    if cleaned.startswith("IMAC"):
        return "iMac"

    return ""


def _parse_play_csv_bytes(raw_bytes: bytes) -> dict[str, str]:
    text = raw_bytes.decode("utf-16", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    catalog: dict[str, str] = {}
    for row in reader:
        brand = (row.get("Retail Branding") or "").strip()
        marketing = (row.get("Marketing Name") or "").strip()
        model = (row.get("Model") or "").strip()
        if not model or not marketing:
            continue
        m_key = model.upper()
        if brand and not marketing.lower().startswith(brand.lower()):
            full_name = f"{brand} {marketing}"
        else:
            full_name = marketing
        if m_key not in catalog:
            catalog[m_key] = full_name
    catalog.update(_APPLE_HARDWARE_MODELS)
    return catalog


def _download_and_cache_sync() -> int:
    req = urllib.request.Request(_PLAY_DEVICES_CSV_URL, headers={"User-Agent": "PasarGuard/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw_bytes = resp.read()
    catalog = _parse_play_csv_bytes(raw_bytes)
    if not catalog:
        return 0
    _CACHE_CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(_CACHE_CATALOG_PATH, "wt", encoding="utf-8") as gz:
        json.dump(catalog, gz, ensure_ascii=False, separators=(",", ":"))
    global _CATALOG
    _CATALOG = catalog
    return len(catalog)


async def refresh_device_catalog_background() -> None:
    """Refresh Google Play supported devices cache at most once every 7 days without blocking startup."""
    global _REFRESH_STARTED
    if _REFRESH_STARTED:
        return
    _REFRESH_STARTED = True

    try:
        newest_mtime = 0.0
        for p in (_BUNDLED_CATALOG_PATH, _CACHE_CATALOG_PATH):
            if p.is_file():
                newest_mtime = max(newest_mtime, os.path.getmtime(p))
        if newest_mtime and (time.time() - newest_mtime) < _REFRESH_INTERVAL_SECONDS:
            return

        count = await asyncio.to_thread(_download_and_cache_sync)
        if count:
            logger.info(f"Refreshed device marketing catalog ({count} models)")
    except Exception as exc:
        logger.debug(f"Background device catalog refresh skipped: {exc}")
