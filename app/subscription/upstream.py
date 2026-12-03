from __future__ import annotations

import base64
from datetime import UTC, datetime as dt
import hashlib
import json
import random
import re
import time
import uuid
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import aiohttp
import yaml

from app.utils.logger import get_logger

logger = get_logger("upstream-subscription")

_UPSTREAM_CACHE_TTL_S = 15.0
_UPSTREAM_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_SUPPORTED_SCHEMES = ("vless://", "hysteria2://", "hy2://", "ss://", "trojan://", "vmess://")
_CLASH_PROXIES_RE = re.compile(r"(?m)^\s*proxies\s*:")


def clear_upstream_cache() -> None:
    _UPSTREAM_CACHE.clear()


def _default_panel_hwid() -> str:
    """Derive a stable UUID-formatted HWID for upstream subscription requests."""
    seed = "pasarguard-panel-hwid"
    try:
        from config import jwt_settings

        secret = getattr(jwt_settings, "secret_key", None)
        if secret:
            seed = f"pasarguard:{secret}"
    except Exception:
        pass
    digest = hashlib.sha256(seed.encode("utf-8")).digest()[:16]
    return str(uuid.UUID(bytes=digest))


def _decode_b64_text(raw: str) -> str:
    cleaned = "".join(raw.strip().split())
    if not cleaned:
        return ""
    pad = (-len(cleaned)) % 4
    cleaned_padded = cleaned + ("=" * pad)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(cleaned_padded).decode("utf-8", errors="ignore")
            if any(scheme in decoded for scheme in _SUPPORTED_SCHEMES):
                return decoded
        except Exception:
            continue
    return ""


def is_clash_yaml(raw_text: str) -> bool:
    return bool(raw_text and _CLASH_PROXIES_RE.search(raw_text))


def parse_upstream_uris(raw_text: str) -> list[str]:
    """Extract clean proxy URI lines from raw or Base64-encoded upstream subscription content."""
    if not raw_text or not raw_text.strip():
        return []

    text = raw_text.strip()
    if not any(scheme in text for scheme in _SUPPORTED_SCHEMES):
        decoded = _decode_b64_text(text)
        if decoded:
            text = decoded

    uris: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.lower().startswith(_SUPPORTED_SCHEMES):
            uris.append(stripped)
    return uris


def _dedupe_name(name: str, seen: dict[str, int]) -> str:
    base = (name or "Proxy").strip() or "Proxy"
    count = seen.get(base, 0) + 1
    seen[base] = count
    if count == 1:
        return base
    return f"{base} ({count})"


def _parse_uri_to_clash_proxy(uri: str, seen_names: dict[str, int]) -> dict[str, Any] | None:
    lower = uri.lower()

    if lower.startswith("vmess://"):
        payload_b64 = uri[8:].strip()
        pad = (-len(payload_b64)) % 4
        try:
            data = json.loads(base64.b64decode(payload_b64 + "=" * pad).decode("utf-8"))
        except Exception:
            return None
        name = _dedupe_name(str(data.get("ps") or data.get("add") or "VMess"), seen_names)
        proxy: dict[str, Any] = {
            "name": name,
            "type": "vmess",
            "server": str(data.get("add") or ""),
            "port": int(data.get("port") or 443),
            "uuid": str(data.get("id") or ""),
            "alterId": int(data.get("aid") or 0),
            "cipher": str(data.get("scy") or "auto"),
            "udp": True,
            "skip-cert-verify": True,
        }
        if str(data.get("tls") or "").lower() == "tls":
            proxy["tls"] = True
            if data.get("sni"):
                proxy["servername"] = str(data["sni"])
        net = str(data.get("net") or "tcp").lower()
        if net in ("ws", "grpc", "h2", "http"):
            proxy["network"] = net
            if net == "ws":
                ws_opts: dict[str, Any] = {"path": str(data.get("path") or "/")}
                if data.get("host"):
                    ws_opts["headers"] = {"Host": str(data["host"])}
                proxy["ws-opts"] = ws_opts
        return proxy if proxy["server"] and proxy["uuid"] else None

    if lower.startswith("ss://"):
        body = uri[5:]
        frag = ""
        if "#" in body:
            body, frag = body.split("#", 1)
        name = _dedupe_name(unquote(frag) if frag else "Shadowsocks", seen_names)
        if "?" in body:
            body = body.split("?", 1)[0]

        method = ""
        password = ""
        server = ""
        port = 0
        if "@" in body:
            userinfo, hostport = body.rsplit("@", 1)
            userinfo = unquote(userinfo)
            if ":" in userinfo:
                method, password = userinfo.split(":", 1)
            else:
                pad = (-len(userinfo)) % 4
                try:
                    dec = base64.urlsafe_b64decode(userinfo + "=" * pad).decode("utf-8")
                    if ":" in dec:
                        method, password = dec.split(":", 1)
                except Exception:
                    return None
            parsed_hp = urlparse(f"ss://{hostport}")
            server = parsed_hp.hostname or ""
            port = parsed_hp.port or 0
        else:
            pad = (-len(body)) % 4
            try:
                dec = base64.urlsafe_b64decode(body + "=" * pad).decode("utf-8")
                userinfo, hostport = dec.rsplit("@", 1)
                method, password = userinfo.split(":", 1)
                parsed_hp = urlparse(f"ss://{hostport}")
                server = parsed_hp.hostname or ""
                port = parsed_hp.port or 0
            except Exception:
                return None

        if not (server and port and method):
            return None
        return {
            "name": name,
            "type": "ss",
            "server": server,
            "port": int(port),
            "cipher": method,
            "password": password,
            "udp": True,
        }

    parsed = urlparse(uri)
    scheme = (parsed.scheme or "").lower()
    server = parsed.hostname or ""
    port = parsed.port or 443
    if not server:
        return None

    qs = parse_qs(parsed.query, keep_blank_values=True)

    def _q(key: str, default: str = "") -> str:
        vals = qs.get(key)
        return vals[0] if vals else default

    raw_name = unquote(parsed.fragment) if parsed.fragment else f"{scheme.upper()} {server}"
    name = _dedupe_name(raw_name, seen_names)

    if scheme in ("hysteria2", "hy2"):
        password = unquote(parsed.username or "")
        if parsed.password:
            password = f"{password}:{unquote(parsed.password)}"
        proxy = {
            "name": name,
            "type": "hysteria2",
            "server": server,
            "port": int(port),
            "password": password,
            "udp": True,
            "skip-cert-verify": True,
        }
        sni = _q("sni") or _q("peer")
        if sni:
            proxy["sni"] = sni
        obfs = _q("obfs")
        if obfs and obfs.lower() != "none":
            proxy["obfs"] = obfs
            obfs_pw = _q("obfs-password")
            if obfs_pw:
                proxy["obfs-password"] = obfs_pw
        pin = _q("pinSHA256") or _q("pcs")
        if pin:
            proxy["fingerprint"] = pin
        fp = _q("fp") or _q("client-fingerprint")
        if fp:
            proxy["client-fingerprint"] = fp
        return proxy

    if scheme == "trojan":
        password = unquote(parsed.username or "")
        proxy = {
            "name": name,
            "type": "trojan",
            "server": server,
            "port": int(port),
            "password": password,
            "udp": True,
            "skip-cert-verify": True,
        }
        sni = _q("sni") or _q("peer")
        if sni:
            proxy["sni"] = sni
        fp = _q("fp") or _q("client-fingerprint")
        if fp:
            proxy["client-fingerprint"] = fp
        return proxy

    if scheme == "vless":
        uid = unquote(parsed.username or "")
        if not uid:
            return None
        security = _q("security", "none").lower()
        net = _q("type", "tcp").lower()
        proxy = {
            "name": name,
            "type": "vless",
            "server": server,
            "port": int(port),
            "uuid": uid,
            "udp": True,
            "tls": security in ("tls", "reality"),
            "skip-cert-verify": True,
        }
        flow = _q("flow")
        if flow:
            proxy["flow"] = flow
        sni = _q("sni") or _q("servername")
        if sni:
            proxy["servername"] = sni
        fp = _q("fp") or _q("client-fingerprint")
        if fp:
            proxy["client-fingerprint"] = fp
        if security == "reality":
            reality_opts: dict[str, Any] = {}
            pbk = _q("pbk")
            sid = _q("sid")
            if pbk:
                reality_opts["public-key"] = pbk
            if sid:
                reality_opts["short-id"] = sid
            if reality_opts:
                proxy["reality-opts"] = reality_opts
        if net in ("ws", "grpc", "h2", "http"):
            proxy["network"] = net
            if net == "ws":
                ws_opts: dict[str, Any] = {"path": _q("path", "/")}
                host = _q("host")
                if host:
                    ws_opts["headers"] = {"Host": host}
                proxy["ws-opts"] = ws_opts
            elif net == "grpc":
                svc = _q("serviceName")
                if svc:
                    proxy["grpc-opts"] = {"grpc-service-name": svc}
        return proxy

    return None


def uris_to_clash_yaml(uris: list[str]) -> str:
    seen_names: dict[str, int] = {}
    proxies: list[dict[str, Any]] = []
    for uri in uris:
        parsed = _parse_uri_to_clash_proxy(uri, seen_names)
        if parsed:
            proxies.append(parsed)

    proxy_names = [p["name"] for p in proxies]
    doc: dict[str, Any] = {
        "mixed-port": 7890,
        "allow-lan": False,
        "mode": "rule",
        "log-level": "info",
        "ipv6": True,
        "proxies": proxies,
        "proxy-groups": [
            {
                "name": "PROXY",
                "type": "select",
                "proxies": (["Fastest", *proxy_names] if proxy_names else ["DIRECT"]),
            },
            {
                "name": "Fastest",
                "type": "url-test",
                "proxies": proxy_names or ["DIRECT"],
                "url": "http://cp.cloudflare.com/generate_204",
                "interval": 300,
            },
        ],
        "rules": ["MATCH,PROXY"],
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)


async def fetch_upstream_raw(url: str, hwid: str | None = None, timeout_seconds: float = 15.0) -> str:
    """Fetch raw subscription payload from an external upstream URL with HWID headers."""
    effective_hwid = (hwid or "").strip() or _default_panel_hwid()
    cache_key = (url.strip(), effective_hwid)

    now = time.monotonic()
    cached = _UPSTREAM_CACHE.get(cache_key)
    if cached is not None and cached[0] > now:
        return cached[1]

    headers = {
        "User-Agent": "clash-verge/v2.5.10",
        "Accept": "*/*",
        "x-hwid": effective_hwid,
        "x-device-os": "windows",
        "x-ver-os": "10.0.22631",
        "x-device-model": "x86_64",
    }

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
        async with session.get(url.strip(), headers=headers, allow_redirects=True) as resp:
            body = await resp.text(errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"Upstream subscription HTTP {resp.status}: {body[:200]}")

    _UPSTREAM_CACHE[cache_key] = (now + _UPSTREAM_CACHE_TTL_S, body)
    return body


async def build_upstream_subscription(
    url: str,
    hwid: str | None,
    config_format: str,
    as_base64: bool = False,
    randomize_order: bool = False,
) -> str:
    """Fetch and render upstream subscription nodes in the requested client format."""
    raw_text = await fetch_upstream_raw(url=url, hwid=hwid)

    if is_clash_yaml(raw_text) and config_format in ("clash", "clash_meta"):
        return raw_text

    uris = parse_upstream_uris(raw_text)
    if not uris:
        # Upstream returned non-URI text (e.g. YAML/JSON); return as-is
        return raw_text

    if randomize_order and len(uris) > 1:
        uris = list(uris)
        random.shuffle(uris)

    if config_format in ("clash", "clash_meta"):
        return uris_to_clash_yaml(uris)

    joined = "\n".join(uris)
    if as_base64:
        return base64.b64encode(joined.encode("utf-8")).decode("ascii")
    return joined


def _parse_iso_utc(raw_value: Any) -> dt | None:
    if not raw_value:
        return None
    if isinstance(raw_value, dt):
        return raw_value.replace(tzinfo=UTC) if raw_value.tzinfo is None else raw_value.astimezone(UTC)
    text = str(raw_value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_subscription_userinfo(header_value: str | None) -> int | None:
    if not header_value:
        return None
    upload: int | None = None
    download: int | None = None
    for part in str(header_value).split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val_str = v.strip()
        if key in ("upload", "download"):
            try:
                val = max(0, int(float(val_str)))
            except ValueError:
                continue
            if key == "upload":
                upload = val
            else:
                download = val
    if upload is None and download is None:
        return None
    return (upload or 0) + (download or 0)


async def _extract_json_dict(resp: Any) -> dict[str, Any] | None:
    try:
        data = await resp.json()
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    try:
        raw_text = await resp.text(errors="replace")
        data = json.loads(raw_text)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


async def fetch_upstream_info(
    url: str, hwid: str | None = None, timeout_seconds: float = 12.0
) -> dict[str, Any] | None:
    """Fetch upstream traffic and online status from /info JSON or subscription-userinfo header."""
    base_url = (url or "").strip()
    if not base_url:
        return None

    effective_hwid = (hwid or "").strip() or _default_panel_hwid()
    headers = {
        "User-Agent": "Happ/4.8.0/Android",
        "Accept": "application/json, */*",
        "x-hwid": effective_hwid,
    }
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    info_url = f"{base_url.rstrip('/')}/info"

    try:
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            try:
                async with session.get(info_url, headers=headers, allow_redirects=True) as resp:
                    if resp.status == 200:
                        data = await _extract_json_dict(resp)
                        if data is not None:
                            raw_used = data.get("used_traffic")
                            if raw_used is None:
                                raw_used = data.get("lifetime_used_traffic")
                            try:
                                used_traffic = max(0, int(raw_used or 0))
                            except (TypeError, ValueError):
                                used_traffic = 0
                            online_at = _parse_iso_utc(data.get("online_at"))
                            raw_status = data.get("status")
                            status_val = str(raw_status) if raw_status is not None else None
                            return {
                                "used_traffic": used_traffic,
                                "online_at": online_at,
                                "status": status_val,
                            }
            except Exception as exc:
                logger.debug(f"Upstream /info lookup failed for {info_url}: {exc}")

            async with session.get(base_url, headers=headers, allow_redirects=True) as resp:
                if resp.status >= 400:
                    logger.warning(f"Upstream subscription info fallback HTTP {resp.status} for {base_url}")
                    return None
                header_val = resp.headers.get("subscription-userinfo")
                used_traffic = _parse_subscription_userinfo(header_val)
                if used_traffic is None:
                    return None
                return {
                    "used_traffic": used_traffic,
                    "online_at": None,
                    "status": None,
                }
    except Exception as exc:
        logger.warning(f"Failed to fetch upstream info from {base_url}: {exc}")
        return None
