import re

from app.utils.device_catalog import resolve_marketing_name

_GENERIC_MODELS = {
    "",
    "client device",
    "connected device",
    "windows pc",
    "apple mac",
    "linux pc",
    "desktop pc",
    "iphone",
    "ipad",
    "ipod",
}

_DESKTOP_ARCH_RE = re.compile(r"^(?P<host>.+?)_(?P<arch>x86_64|amd64|arm64|aarch64|x86|i[36]86)$", re.IGNORECASE)
_BARE_ARCH_SET = {"x86_64", "amd64", "arm64", "aarch64", "x86", "i386", "i686"}

# Maps lowercase client token -> (friendly_name, default_os_if_absent, is_desktop)
_CLIENT_PROFILES: dict[str, tuple[str, str, bool]] = {
    "clash-verge": ("Clash Verge Desktop", "", True),
    "clash verge": ("Clash Verge Desktop", "", True),
    "clash-nyanpasu": ("Clash Nyanpasu Desktop", "", True),
    "clash nyanpasu": ("Clash Nyanpasu Desktop", "", True),
    "clashx": ("ClashX Desktop", "", True),
    "clash-meta": ("Clash Meta Desktop", "", True),
    "clash meta": ("Clash Meta Desktop", "", True),
    "mihomo": ("Mihomo Desktop", "", True),
    "flclash": ("FlClash Desktop", "", True),
    "v2rayn": ("v2rayN PC", "", True),
    "nekoray": ("NekoRay Desktop", "", True),
    "throne": ("Throne Desktop", "", True),
    "hiddify-next": ("Hiddify Desktop", "", True),
    "hiddify": ("Hiddify Desktop", "", True),
    "sing-box": ("sing-box Desktop", "", True),
    "shadowrocket": ("Shadowrocket", "iOS", False),
    "v2rayng": ("v2rayNG", "Android", False),
    "nekobox": ("NekoBox", "Android", False),
    "sagernet": ("SagerNet", "Android", False),
    "matsuri": ("Matsuri", "Android", False),
    "stash": ("Stash", "Apple", False),
    "surge": ("Surge", "Apple", False),
    "loon": ("Loon", "Apple", False),
    "quantumult": ("Quantumult", "Apple", False),
}
_SORTED_CLIENT_KEYS = sorted(_CLIENT_PROFILES.keys(), key=len, reverse=True)


def _match_client_profile(client_name: str) -> tuple[str, str, bool] | None:
    if not client_name:
        return None
    normalized = client_name.lower().replace("%20", " ").strip()
    if normalized in _CLIENT_PROFILES:
        return _CLIENT_PROFILES[normalized]
    for key in _SORTED_CLIENT_KEYS:
        if normalized.startswith(key):
            return _CLIENT_PROFILES[key]
    return None


def _format_os_info(raw_os: str, raw_os_ver: str) -> str:
    os_clean = raw_os.strip()
    ver_clean = raw_os_ver.strip()
    if os_clean and os_clean.lower().startswith("windows") and ver_clean:
        m_win = re.match(r"^(\d+)_(\d+\.\d+.*)$", ver_clean)
        if m_win:
            return f"Windows {m_win.group(1)} ({m_win.group(2)})"
        m_win_under = re.match(r"^(\d+)_(.+)$", ver_clean)
        if m_win_under:
            return f"Windows {m_win_under.group(1)} ({m_win_under.group(2)})"
    if os_clean and ver_clean and ver_clean.lower() not in os_clean.lower():
        return f"{os_clean} {ver_clean}".strip()
    return os_clean or ver_clean


def _desktop_os_label(os_info: str) -> str:
    os_lower = os_info.lower()
    if "windows" in os_lower:
        return "Windows PC"
    if "macos" in os_lower or "mac os" in os_lower or "darwin" in os_lower or "apple mac" in os_lower:
        return "Apple Mac"
    if "linux" in os_lower:
        return "Linux PC"
    return ""


def parse_device_details(
    user_agent: str | None = None,
    hwid: str | None = None,
    device_os: str | None = None,
    os_version: str | None = None,
    device_model: str | None = None,
) -> dict[str, str]:
    """
    Dynamically extract device marketing name, raw model code, OS info, and client app
    directly from client headers and User-Agent, enriched via Google Play / Apple catalog.
    """
    ua = (user_agent or "").strip()
    raw_model = (device_model or "").strip()
    raw_os = (device_os or "").strip()
    raw_os_ver = (os_version or "").strip()

    model = raw_model
    os_info = _format_os_info(raw_os, raw_os_ver)
    client_name = ""

    # 1. Dynamically extract client app name from User-Agent
    if ua:
        first_token = ua.split()[0]
        if "/" in first_token:
            app_part = first_token.split("/")[0].strip()
            if app_part.lower() not in {"mozilla", "okhttp", "dart", "go-http-client", "curl"}:
                client_name = app_part.replace("%20", " ")
        else:
            m_spaced = re.match(r"^([a-zA-Z0-9][a-zA-Z0-9_\- ]{1,30})\/v?\d", ua)
            if m_spaced:
                candidate = m_spaced.group(1).strip()
                if candidate.lower() not in {"mozilla", "okhttp", "dart", "go-http-client", "curl"}:
                    client_name = candidate
            elif not any(char in first_token for char in ";()"):
                client_name = first_token.strip()

        if not client_name:
            m_app = re.search(r"([a-zA-Z0-9_\-]+)\/[\d\.]+", ua)
            if m_app:
                candidate = m_app.group(1).strip()
                if candidate.lower() not in {"mozilla", "applewebkit", "safari", "khtml", "gecko", "version", "scale"}:
                    client_name = candidate

    # 2. Dynamically extract OS and Model from User-Agent if not already provided
    if ua:
        ua_lower = ua.lower()

        inside_parens = ""
        m_parens = re.search(r"\((.*?)\)", ua)
        if m_parens:
            inside_parens = m_parens.group(1).strip()

        # Android device extraction
        if "android" in ua_lower:
            if not os_info:
                m_and = re.search(r"Android\s*([\d\.]+)", ua, re.IGNORECASE)
                if m_and:
                    os_info = f"Android {m_and.group(1)}"
                else:
                    os_info = "Android"

            if not model and inside_parens:
                parts = [p.strip() for p in inside_parens.split(";") if p.strip()]
                for part in parts:
                    part_clean = re.sub(r"Build\/[a-zA-Z0-9_\.]+", "", part, flags=re.IGNORECASE).strip()
                    part_lower = part_clean.lower()
                    if not part_clean:
                        continue
                    if part_lower in {"linux", "u", "wv", "arm", "arm64", "x86", "x86_64"}:
                        continue
                    if part_lower.startswith("android"):
                        continue
                    if re.match(r"^[a-z]{2}(?:-[a-z]{2})?$", part_lower):
                        continue
                    model = part_clean
                    break

        # Apple iOS / iPadOS extraction
        elif "iphone" in ua_lower or "ipad" in ua_lower or "ipod" in ua_lower:
            if not os_info:
                m_ios = re.search(r"(?:iOS|CPU (?:iPhone )?OS)\s*([\d_\.]+)", ua)
                if m_ios:
                    ver = m_ios.group(1).replace("_", ".")
                    os_info = f"iOS {ver}"
                else:
                    os_info = "iOS"

            if not model:
                if inside_parens:
                    parts = [p.strip() for p in inside_parens.split(";") if p.strip()]
                    for p in parts:
                        if "iphone" in p.lower() or "ipad" in p.lower():
                            model = p.split("like")[0].strip()
                            break
                if not model:
                    model = "iPad" if "ipad" in ua_lower else "iPhone"

        # Desktop OS extraction
        elif "windows" in ua_lower:
            if not os_info:
                os_info = "Windows"
            if not model:
                model = "Windows PC"
        elif "macintosh" in ua_lower or "mac os" in ua_lower or "macos" in ua_lower or "darwin" in ua_lower:
            if not os_info:
                os_info = "macOS"
            if not model:
                model = "Apple Mac"
        elif "linux" in ua_lower:
            if not os_info:
                os_info = "Linux"
            if not model:
                model = "Linux PC"

    # 3. Resolve marketing name from catalog (e.g. SM-S938B/DS -> Samsung Galaxy S25 Ultra)
    profile = _match_client_profile(client_name)
    resolved_name = resolve_marketing_name(model)
    m_arch = _DESKTOP_ARCH_RE.match(model) if (not resolved_name and model) else None

    if resolved_name:
        marketing_name = resolved_name
        display_raw_model = model.strip()
    elif m_arch:
        host = m_arch.group("host").strip()
        arch = m_arch.group("arch")
        os_label = _desktop_os_label(os_info)
        marketing_name = f"{host} ({os_label})" if os_label else host
        display_raw_model = arch
    elif model and model.lower() in _BARE_ARCH_SET:
        marketing_name = _desktop_os_label(os_info) or "Desktop PC"
        display_raw_model = model.strip()
    elif model:
        marketing_name = model
        display_raw_model = model.strip()
    elif profile and (not os_info or profile[2]):
        friendly_label, default_os, _ = profile
        if not os_info and default_os:
            os_info = default_os
        marketing_name = friendly_label
        display_raw_model = ""
    elif os_info:
        marketing_name = f"{os_info} Device"
        display_raw_model = ""
    else:
        marketing_name = "Connected Device"
        display_raw_model = ""

    if (
        not display_raw_model
        or display_raw_model.lower() == marketing_name.lower()
        or display_raw_model.lower() in _GENERIC_MODELS
    ):
        display_raw_model = ""

    os_lower = os_info.lower()
    is_mobile_os = any(k in os_lower for k in ("android", "ios", "iphone", "ipad", "ipod"))
    model_lower = f"{model} {display_raw_model}".lower()
    is_desktop_client = bool(profile and profile[2]) and not is_mobile_os
    is_desktop = (
        any(k in os_lower for k in ("windows", "macos", "mac os", "darwin", "linux"))
        or any(k in model_lower for k in ("x86_64", "amd64"))
        or (bool(m_arch) and not is_mobile_os)
        or any(k in marketing_name.lower() for k in ("pc", "mac", "desktop", "windows", "linux"))
        or is_desktop_client
    )
    icon = "💻" if is_desktop else "📱"

    meta_parts: list[str] = []
    if os_info and os_info.lower() not in marketing_name.lower():
        meta_parts.append(os_info)
    if client_name and client_name.lower() not in marketing_name.lower():
        meta_parts.append(client_name)
    meta = " • ".join(meta_parts)

    return {
        "icon": icon,
        "marketing_name": marketing_name,
        "raw_model": display_raw_model,
        "os_info": os_info,
        "client_name": client_name,
        "meta": meta,
    }


def format_device_ip_key(ip: str | None, details: dict[str, str]) -> str:
    """Format a structured 4-part key backwards-compatible with UserIPList (dict[str, int])."""
    ip_part = str(ip).strip() if ip and str(ip).strip() else "Active"
    icon = details.get("icon") or "📱"
    marketing_name = details.get("marketing_name") or "Connected Device"
    raw_model = details.get("raw_model") or ""
    meta = details.get("meta") or ""
    return f"{ip_part} | {icon} {marketing_name} | {raw_model} | {meta}"


def parse_device_info(
    user_agent: str | None = None,
    hwid: str | None = None,
    device_os: str | None = None,
    os_version: str | None = None,
    device_model: str | None = None,
) -> str:
    """Human-readable single-line device summary (backward-compatible helper)."""
    details = parse_device_details(
        user_agent=user_agent,
        hwid=hwid,
        device_os=device_os,
        os_version=os_version,
        device_model=device_model,
    )
    parts = [details["marketing_name"]]
    if details["raw_model"]:
        parts.append(f"[{details['raw_model']}]")
    if details["os_info"] and details["os_info"].lower() not in details["marketing_name"].lower():
        parts.append(f"({details['os_info']})")
    if details["client_name"] and details["client_name"].lower() not in details["marketing_name"].lower():
        parts.append(f"• {details['client_name']}")
    return f"{details['icon']} {' '.join(parts)}".strip()
