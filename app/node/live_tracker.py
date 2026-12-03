from __future__ import annotations

import asyncio
import ipaddress
import re
import time

from PasarGuardNodeBridge.controller import NodeAPIError

from app.node import node_manager
from app.utils.logger import get_logger
from config import runtime_settings

logger = get_logger("live-ip-tracker")

_ACCESS_LOG_RE = re.compile(
    r"\bfrom\s+(?:tcp:|udp:)?(\[?[0-9a-fA-F:.]+\]?):\d+\s+accepted\b.*?\bemail:\s*(\S+)"
)


def normalize_client_ip(raw_ip: str | None, server_ips: set[str] | None = None) -> str:
    """Normalize and validate a client IP, filtering loopback, unspecified, link-local, multicast, and server IPs."""
    if not raw_ip:
        return ""

    text = str(raw_ip).strip()
    if not text:
        return ""

    # Handle bracketed IPv6 like "[2001:db8::1]" or "[2001:db8::1]:12345"
    if text.startswith("["):
        end_bracket = text.find("]")
        if end_bracket != -1:
            text = text[1:end_bracket]
        else:
            text = text.strip("[]")
    elif text.count(":") == 1 and "." in text:
        # Strip IPv4 ":port"
        text = text.rsplit(":", 1)[0]

    try:
        ip_obj = ipaddress.ip_address(text)
    except ValueError:
        return ""

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped

    if ip_obj.is_loopback or ip_obj.is_unspecified or ip_obj.is_link_local or ip_obj.is_multicast:
        return ""

    normalized = str(ip_obj)
    if server_ips:
        server_lower = {str(s).strip().lower() for s in server_ips if s}
        if normalized.lower() in server_lower or text.lower() in server_lower:
            return ""

    return normalized


class NodeLiveIPTracker:
    """Tracks real-time per-node, per-user client IPs from Xray node log streams."""

    def __init__(self, ttl_seconds: float = 10.0):
        self.ttl_seconds = ttl_seconds
        self._active: dict[tuple[int, str], dict[str, float]] = {}
        self._external_active: dict[int, dict[str, tuple[float, float]]] = {}
        self._watchers: dict[int, asyncio.Task] = {}
        self._stopped = False

    def record_log_line(
        self, node_id: int, line: str, now: float | None = None
    ) -> tuple[str, str] | None:
        if not line:
            return None
        match = _ACCESS_LOG_RE.search(line)
        if not match:
            return None

        raw_ip, raw_email = match.group(1), match.group(2)
        email = raw_email.strip().rstrip(",;)")
        client_ip = normalize_client_ip(raw_ip)
        if not email or not client_ip:
            return None

        ts = time.time() if now is None else float(now)
        key = (node_id, email)
        user_ips = self._active.setdefault(key, {})
        user_ips[client_ip] = ts
        return email, client_ip

    def record_external_online(
        self,
        user_id: int,
        ip: str | None = None,
        ttl_seconds: float = 10.0,
        now: float | None = None,
        replace: bool = False,
    ) -> str:
        """Record an active external upstream session for a user with per-entry TTL."""
        seen_at = time.time() if now is None else float(now)
        expires_at = seen_at + max(1.0, float(ttl_seconds))
        raw_ip = (ip or "").strip()
        clean_ip = normalize_client_ip(raw_ip) if raw_ip and raw_ip.lower() != "upstream" else ""
        entry_key = clean_ip or "Active"
        uid = int(user_id)
        if replace:
            self._external_active[uid] = {entry_key: (seen_at, expires_at)}
        else:
            user_entries = self._external_active.setdefault(uid, {})
            user_entries[entry_key] = (seen_at, expires_at)
        return entry_key

    def get_external_user_ips(
        self,
        user_id: int,
        server_ips: set[str] | None = None,
        now: float | None = None,
    ) -> dict[str, int]:
        """Return non-expired external upstream IPs for a user."""
        uid = int(user_id)
        entries = self._external_active.get(uid)
        if not entries:
            return {}

        current_ts = time.time() if now is None else float(now)
        expired = [ip for ip, (_, expires_at) in entries.items() if current_ts > expires_at]
        for ip in expired:
            entries.pop(ip, None)
        if not entries:
            self._external_active.pop(uid, None)
            return {}

        result: dict[str, int] = {}
        for raw_ip, (seen_at, _) in entries.items():
            if raw_ip == "Active":
                result["Active"] = max(result.get("Active", 0), int(seen_at))
                continue
            clean_ip = normalize_client_ip(raw_ip, server_ips)
            target_key = clean_ip or "Active"
            result[target_key] = max(result.get(target_key, 0), int(seen_at))
        return result

    def clear_external_user(self, user_id: int) -> None:
        self._external_active.pop(int(user_id), None)

    def get_user_ips(
        self,
        node_id: int,
        email: str | None = None,
        server_ips: set[str] | None = None,
        now: float | None = None,
    ) -> dict[str, int]:
        if email is None:
            return self.get_external_user_ips(node_id, server_ips=server_ips, now=now)

        key = (node_id, str(email))
        entries = self._active.get(key)
        if not entries:
            return {}

        current_ts = time.time() if now is None else float(now)
        cutoff = current_ts - self.ttl_seconds

        expired = [ip for ip, seen_at in entries.items() if seen_at < cutoff]
        for ip in expired:
            entries.pop(ip, None)
        if not entries:
            self._active.pop(key, None)
            return {}

        result: dict[str, int] = {}
        for ip, seen_at in entries.items():
            clean_ip = normalize_client_ip(ip, server_ips)
            if clean_ip:
                result[clean_ip] = int(seen_at)
        return result

    def clear_user(self, node_id: int, email: str) -> None:
        self._active.pop((node_id, str(email)), None)

    def clear_user_all_nodes(self, email: str) -> None:
        target = str(email)
        keys = [k for k in self._active if k[1] == target]
        for k in keys:
            self._active.pop(k, None)
        if target.isdigit():
            self._external_active.pop(int(target), None)

    def clear_node(self, node_id: int) -> None:
        keys = [k for k in self._active if k[0] == node_id]
        for k in keys:
            self._active.pop(k, None)

    def ensure_watching(self, node_id: int) -> None:
        if self._stopped or not runtime_settings.role.runs_node:
            return
        existing = self._watchers.get(node_id)
        if existing is not None and not existing.done():
            return
        self._watchers[node_id] = asyncio.create_task(
            self._watch_node(node_id),
            name=f"live_ip_watch_{node_id}",
        )

    def stop_watching(self, node_id: int) -> None:
        task = self._watchers.pop(node_id, None)
        if task is not None and not task.done():
            task.cancel()
        self.clear_node(node_id)

    async def stop_all(self) -> None:
        self._stopped = True
        tasks = list(self._watchers.values())
        self._watchers.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active.clear()
        self._external_active.clear()

    async def _watch_node(self, node_id: int) -> None:
        backoff_steps = (2.0, 5.0, 15.0, 30.0)
        attempt = 0

        try:
            while not self._stopped:
                node = await node_manager.get_node(node_id)
                if node is None:
                    return

                try:
                    async with node.stream_logs() as log_queue:
                        attempt = 0
                        while not self._stopped:
                            item = await log_queue.get()
                            if isinstance(item, NodeAPIError):
                                raise item
                            if isinstance(item, str):
                                self.record_log_line(node_id, item)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    delay = backoff_steps[min(attempt, len(backoff_steps) - 1)]
                    attempt += 1
                    logger.debug(f"Live IP log stream for node {node_id} paused ({exc}); retrying in {delay}s")
                    await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return


live_ip_tracker = NodeLiveIPTracker(ttl_seconds=10.0)
