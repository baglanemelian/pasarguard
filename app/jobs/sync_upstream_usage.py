from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime as dt, timedelta as td

from sqlalchemy import select

from app.db import GetDB
from app.db.models import User, UserHWID, UserStatus, UserSubscriptionUpdate
from app.node.live_tracker import live_ip_tracker
from app.settings import subscription_settings
from app.subscription.sub_update_buffer import flush_user_sub_updates
from app.subscription.upstream import _default_panel_hwid, fetch_upstream_info
from app.utils.logger import get_logger

logger = get_logger("sync-upstream-usage")

UPSTREAM_SYNC_INTERVAL_SECONDS = 3.0
UPSTREAM_ONLINE_FRESHNESS_SECONDS = 15.0
EXTERNAL_ONLINE_TTL_SECONDS = 10.0
UPSTREAM_FETCH_TIMEOUT_SECONDS = 5.0
RECENT_ACTIVITY_WINDOW = td(hours=24)

_UPSTREAM_BASELINES: dict[tuple[str, str], int] = {}
_sync_task: asyncio.Task | None = None


def reset_upstream_sync_state() -> None:
    """Clear in-memory upstream traffic baselines (intended for tests)."""
    _UPSTREAM_BASELINES.clear()


def _as_utc(value: dt | None) -> dt | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _increment_user_traffic(user: User, share: int) -> None:
    if share <= 0:
        return
    user.used_traffic = (user.used_traffic or 0) + share
    lifetime_prop = getattr(type(user), "lifetime_used_traffic", None)
    if not isinstance(lifetime_prop, property) or lifetime_prop.fset is not None:
        user.lifetime_used_traffic = (getattr(user, "lifetime_used_traffic", 0) or 0) + share
    if user.data_limit is not None and user.data_limit > 0 and user.used_traffic >= user.data_limit:
        user.status = UserStatus.limited


async def sync_upstream_usage_once() -> None:
    """Poll upstream subscriptions once, distribute traffic deltas, and refresh live online state."""
    try:
        await flush_user_sub_updates()
    except Exception:
        pass

    sub_settings = await subscription_settings()

    async with GetDB() as db:
        now = dt.now(UTC)
        cutoff = now - RECENT_ACTIVITY_WINDOW

        users_res = await db.execute(
            select(User).where(User.status.in_([UserStatus.active, UserStatus.on_hold]))
        )
        users = list(users_res.scalars().all())
        if not users:
            return

        user_ids = [u.id for u in users]

        sub_rows = (
            await db.execute(
                select(
                    UserSubscriptionUpdate.user_id,
                    UserSubscriptionUpdate.ip,
                    UserSubscriptionUpdate.created_at,
                )
                .where(UserSubscriptionUpdate.user_id.in_(user_ids))
                .order_by(UserSubscriptionUpdate.created_at.desc(), UserSubscriptionUpdate.id.desc())
            )
        ).all()

        hwid_rows = (
            await db.execute(
                select(UserHWID.user_id, UserHWID.last_used_at)
                .where(UserHWID.user_id.in_(user_ids))
                .order_by(UserHWID.last_used_at.desc(), UserHWID.id.desc())
            )
        ).all()

        latest_sub_at: dict[int, dt] = {}
        latest_ip: dict[int, str] = {}
        for uid, raw_ip, created_at in sub_rows:
            created_utc = _as_utc(created_at)
            if uid not in latest_sub_at and created_utc is not None:
                latest_sub_at[uid] = created_utc
            clean_ip = (raw_ip or "").strip()
            if uid not in latest_ip and clean_ip:
                latest_ip[uid] = clean_ip

        latest_hwid_at: dict[int, dt] = {}
        for uid, last_used_at in hwid_rows:
            used_utc = _as_utc(last_used_at)
            if uid not in latest_hwid_at and used_utc is not None:
                latest_hwid_at[uid] = used_utc

        def _is_recent_user(user: User) -> bool:
            sub_at = latest_sub_at.get(user.id)
            if sub_at is not None and sub_at >= cutoff:
                return True
            hw_at = latest_hwid_at.get(user.id)
            if hw_at is not None and hw_at >= cutoff:
                return True
            online_utc = _as_utc(getattr(user, "online_at", None))
            return online_utc is not None and online_utc >= cutoff

        def _activity_sort_key(user: User) -> tuple[dt, int]:
            candidates = [
                latest_sub_at.get(user.id),
                latest_hwid_at.get(user.id),
                _as_utc(getattr(user, "online_at", None)),
            ]
            best = max((c for c in candidates if c is not None), default=dt.min.replace(tzinfo=UTC))
            return best, user.id

        groups_by_key: dict[tuple[str, str], list[User]] = {}
        global_fallback_users: list[User] = []

        default_hwid = (getattr(sub_settings, "external_sub_hwid", None) or "").strip() or _default_panel_hwid()

        for u in users:
            per_user_url = (getattr(u, "external_sub_url", None) or "").strip()
            if per_user_url:
                per_user_hwid = (getattr(u, "external_sub_hwid", None) or "").strip() or default_hwid
                groups_by_key.setdefault((per_user_url, per_user_hwid), []).append(u)
            else:
                global_fallback_users.append(u)

        global_url = (getattr(sub_settings, "external_sub_url", None) or "").strip()
        if getattr(sub_settings, "external_sub_enabled", False) and global_url:
            recent_users = [u for u in global_fallback_users if _is_recent_user(u)]
            if recent_users:
                groups_by_key.setdefault((global_url, default_hwid), []).extend(recent_users)

        if not groups_by_key:
            return

        db_dirty = False

        for key, target_users in groups_by_key.items():
            url, hwid = key
            info = await fetch_upstream_info(
                url=url,
                hwid=hwid,
                timeout_seconds=UPSTREAM_FETCH_TIMEOUT_SECONDS,
            )
            if info is None:
                continue

            current_bytes = max(0, int(info.get("used_traffic") or 0))
            if key not in _UPSTREAM_BASELINES:
                _UPSTREAM_BASELINES[key] = current_bytes
                delta = 0
            elif current_bytes < _UPSTREAM_BASELINES[key]:
                _UPSTREAM_BASELINES[key] = current_bytes
                delta = 0
            else:
                delta = current_bytes - _UPSTREAM_BASELINES[key]
                _UPSTREAM_BASELINES[key] = current_bytes

            upstream_online_at = _as_utc(info.get("online_at"))
            is_online = (
                upstream_online_at is not None
                and (now - upstream_online_at).total_seconds() <= UPSTREAM_ONLINE_FRESHNESS_SECONDS
            ) or (delta > 0)

            if delta > 0 and target_users:
                sorted_targets = sorted(target_users, key=_activity_sort_key, reverse=True)
                count = len(sorted_targets)
                base_share = delta // count
                remainder = delta % count
                for idx, u in enumerate(sorted_targets):
                    share = base_share + (remainder if idx == 0 else 0)
                    if share > 0:
                        _increment_user_traffic(u, share)
                        db_dirty = True

            if is_online:
                for u in target_users:
                    u.online_at = now
                    ip = latest_ip.get(u.id) or "upstream"
                    live_ip_tracker.record_external_online(
                        u.id,
                        ip,
                        ttl_seconds=EXTERNAL_ONLINE_TTL_SECONDS,
                        replace=True,
                    )
                    db_dirty = True
            else:
                for u in target_users:
                    live_ip_tracker.clear_external_user(u.id)

        if db_dirty:
            await db.commit()


async def _upstream_sync_loop() -> None:
    while True:
        try:
            await sync_upstream_usage_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"Upstream usage sync iteration failed: {exc}")
        await asyncio.sleep(UPSTREAM_SYNC_INTERVAL_SECONDS)


async def start_upstream_sync_loop() -> None:
    global _sync_task
    if _sync_task is not None and not _sync_task.done():
        return
    _sync_task = asyncio.create_task(_upstream_sync_loop(), name="sync_upstream_usage_loop")


async def stop_upstream_sync_loop() -> None:
    global _sync_task
    task = _sync_task
    _sync_task = None
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
