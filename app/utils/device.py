import re

from app.utils.device_catalog import resolve_marketing_name

_GENERIC_MODELS = {
    "",
    "client device",
    "connected device",
    "windows pc",
    "apple mac",
    "linux pc",
    "iphone",
    "ipad",
    "ipod",
}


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
    if raw_os and raw_os_ver and raw_os_ver.lower() not in raw_os.lower():
        os_info = f"{raw_os} {raw_os_ver}".strip()
    else:
        os_info = raw_os or raw_os_ver
    client_name = ""

    # 1. Dynamically extract client app name from User-Agent
    if ua:
        first_token = ua.split()[0]
        if "/" in first_token:
            app_part = first_token.split("/")[0].strip()
            if app_part.lower() not in {"mozilla", "okhttp", "dart", "go-http-client", "curl"}:
                client_name = app_part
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
        elif "macintosh" in ua_lower or "mac os" in ua_lower:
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
    resolved_name = resolve_marketing_name(model)
    if resolved_name:
        marketing_name = resolved_name
    elif model:
        marketing_name = model
    elif os_info:
        marketing_name = f"{os_info} Device"
    else:
        marketing_name = "Connected Device"

    display_raw_model = model.strip()
    if (
        not display_raw_model
        or display_raw_model.lower() == marketing_name.lower()
        or display_raw_model.lower() in _GENERIC_MODELS
    ):
        display_raw_model = ""

    full_text = f"{marketing_name} {display_raw_model} {os_info}".lower()
    icon = "💻" if any(k in full_text for k in ("pc", "mac", "windows", "linux")) else "📱"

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
