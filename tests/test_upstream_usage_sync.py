from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.crud.user import create_user, modify_user
from app.db.models import Admin, User, UserHWID, UserStatus, UserSubscriptionUpdate
from app.jobs.sync_upstream_usage import (
    EXTERNAL_ONLINE_TTL_SECONDS,
    UPSTREAM_FETCH_TIMEOUT_SECONDS,
    UPSTREAM_ONLINE_FRESHNESS_SECONDS,
    UPSTREAM_SYNC_INTERVAL_SECONDS,
    reset_upstream_sync_state,
    sync_upstream_usage_once,
)
from app.models.settings import ConfigFormat, SubRule, Subscription
from app.models.user import UserCreate, UserModify, UserResponse, UsersResponseWithInbounds
from app.node.live_tracker import NodeLiveIPTracker, live_ip_tracker
from app.operation import OperatorType
from app.operation.node import NodeOperation
from app.operation.subscription import SubscriptionOperation
from app.subscription.upstream import clear_upstream_cache, fetch_upstream_info


class _FakeResponse:
    def __init__(self, status: int = 200, json_data=None, text_data: str = "", headers=None):
        self.status = status
        self._json_data = json_data
        self._text_data = text_data
        self.headers = headers or {}

    async def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        if self._json_data is None:
            raise ValueError("No JSON")
        return self._json_data

    async def text(self, errors: str = "replace"):
        return self._text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, routes: dict[str, _FakeResponse | Exception]):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, headers: dict | None = None, allow_redirects: bool = True):
        self.calls.append((url, dict(headers or {})))
        outcome = self.routes.get(url)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            return _FakeResponse(status=404)
        return outcome

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_fetch_upstream_info_json_and_header_fallback_and_errors():
    info_url = "https://upstream.example/sub/tok/info"
    sub_url = "https://upstream.example/sub/tok"

    # 1. Valid /info JSON
    session_ok = _FakeSession(
        {
            info_url: _FakeResponse(
                status=200,
                json_data={
                    "used_traffic": 65_000_000_000,
                    "online_at": "2026-12-03T10:00:00Z",
                    "status": "active",
                },
            )
        }
    )
    with patch("app.subscription.upstream.aiohttp.ClientSession", return_value=session_ok):
        res = await fetch_upstream_info(sub_url + "/", hwid="hwid-1")
    assert res is not None
    assert res["used_traffic"] == 65_000_000_000
    assert res["online_at"] == dt(2026, 12, 3, 10, 0, 0, tzinfo=UTC)
    assert res["status"] == "active"
    assert session_ok.calls[0][0] == info_url
    assert session_ok.calls[0][1]["User-Agent"] == "Happ/4.8.0/Android"
    assert session_ok.calls[0][1]["x-hwid"] == "hwid-1"

    # 2. Fallback to lifetime_used_traffic when used_traffic is None
    session_lt = _FakeSession(
        {
            info_url: _FakeResponse(
                status=200,
                json_data={"used_traffic": None, "lifetime_used_traffic": 123456, "status": "active"},
            )
        }
    )
    with patch("app.subscription.upstream.aiohttp.ClientSession", return_value=session_lt):
        res_lt = await fetch_upstream_info(sub_url)
    assert res_lt == {"used_traffic": 123456, "online_at": None, "status": "active"}

    # 3. /info returns 404 -> fallback to GET <url> subscription-userinfo header
    session_fb = _FakeSession(
        {
            info_url: _FakeResponse(status=404, text_data="not found"),
            sub_url: _FakeResponse(
                status=200,
                headers={"subscription-userinfo": "upload=1000; download=2500; total=999999; expire=1800000000"},
            ),
        }
    )
    with patch("app.subscription.upstream.aiohttp.ClientSession", return_value=session_fb):
        res_fb = await fetch_upstream_info(sub_url)
    assert res_fb == {"used_traffic": 3500, "online_at": None, "status": None}

    # 4. Network error returns None without raising
    session_err = _FakeSession({info_url: ConnectionError("boom"), sub_url: TimeoutError("timed out")})
    with patch("app.subscription.upstream.aiohttp.ClientSession", return_value=session_err):
        res_err = await fetch_upstream_info(sub_url)
    assert res_err is None


@pytest.mark.asyncio
async def test_user_models_crud_and_fetch_config_per_user_override():
    # Verify Pydantic schemas carry external_sub_url and external_sub_hwid
    for cls in (UserCreate, UserModify, UserResponse, UsersResponseWithInbounds):
        assert "external_sub_url" in cls.model_fields
        assert "external_sub_hwid" in cls.model_fields

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as db:
        admin = Admin(username="admin1", hashed_password="x")
        db.add(admin)
        await db.commit()
        await db.refresh(admin)

        created = await create_user(
            db,
            UserCreate(
                username="alice",
                external_sub_url="  https://user.upstream/sub/alice  ",
                external_sub_hwid="  alice-hwid  ",
            ),
            groups=[],
            admin=admin,
        )
        assert created.external_sub_url == "https://user.upstream/sub/alice"
        assert created.external_sub_hwid == "alice-hwid"

        # Empty string -> None
        modified = await modify_user(
            db,
            created,
            UserModify(external_sub_url="   ", external_sub_hwid=""),
        )
        assert modified.external_sub_url is None
        assert modified.external_sub_hwid is None

    await engine.dispose()

    # fetch_config: per-user external_sub_url overrides global (even when global is disabled)
    clear_upstream_cache()
    op = SubscriptionOperation(operator_type=OperatorType.API)
    disabled_global = Subscription(
        rules=[SubRule(pattern=".*", target=ConfigFormat.links_base64)],
        external_sub_enabled=False,
        external_sub_url="https://global.upstream/sub",
        external_sub_hwid="global-hwid",
    )
    per_user = SimpleNamespace(
        id=5,
        status=UserStatus.active,
        external_sub_url="https://user.upstream/sub/5",
        external_sub_hwid=None,
    )
    with (
        patch("app.operation.subscription.subscription_settings", AsyncMock(return_value=disabled_global)),
        patch(
            "app.subscription.upstream.fetch_upstream_raw",
            AsyncMock(return_value="vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443#UserNode\n"),
        ) as mock_fetch,
    ):
        content, media_type = await op.fetch_config(per_user, ConfigFormat.links_base64)
        assert media_type == "text/plain"
        assert "UserNode" in base64.b64decode(content).decode("utf-8")
        mock_fetch.assert_awaited_once_with(url="https://user.upstream/sub/5", hwid="global-hwid")


@pytest.mark.asyncio
async def test_ensure_user_external_sub_columns_idempotent():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(128))"))

    import app.db.base as db_base

    with patch.object(db_base, "engine", engine):
        await db_base.ensure_user_external_sub_columns()
        await db_base.ensure_user_external_sub_columns()  # idempotent second call

    async with engine.begin() as conn:
        def _cols(sync_conn):
            return {c["name"] for c in inspect(sync_conn).get_columns("users")}

        cols = await conn.run_sync(_cols)
    assert "external_sub_url" in cols
    assert "external_sub_hwid" in cols
    await engine.dispose()


@pytest.mark.asyncio
async def test_sync_upstream_usage_baseline_delta_isolation_limit_reset_and_live_device():
    reset_upstream_sync_state()
    live_ip_tracker._external_active.clear()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _test_get_db():
        async with session_factory() as s:
            yield s

    now = dt.now(UTC)

    async with session_factory() as db:
        u_recent = User(
            username="Benjamin123",
            status=UserStatus.active,
            used_traffic=0,
            data_limit=10_000_000,
        )
        u_old = User(
            username="stale_user",
            status=UserStatus.active,
            used_traffic=0,
            data_limit=100_000_000,
        )
        u_per = User(
            username="vip_user",
            status=UserStatus.active,
            used_traffic=0,
            data_limit=3_000_000,
            external_sub_url="https://vip.upstream/sub/1",
            external_sub_hwid="vip-hwid",
        )
        db.add_all([u_recent, u_old, u_per])
        await db.commit()
        await db.refresh(u_recent)
        await db.refresh(u_old)
        await db.refresh(u_per)

        # Recent subscription update + HWID for Benjamin123
        sub_recent = UserSubscriptionUpdate(
            user_id=u_recent.id,
            user_agent="Happ/4.8.0 (Android 17; SM-S938B)",
            ip="177.202.69.101",
            hwid="dev-hwid-1",
        )
        sub_recent.created_at = now - td(minutes=5)

        hwid_recent = UserHWID(
            user_id=u_recent.id,
            hwid="dev-hwid-1",
            device_os="Android",
            os_version="17",
            device_model="SM-S938B",
        )
        hwid_recent.last_used_at = now - td(minutes=5)

        # Old (>24h) subscription update + HWID for stale_user
        sub_old = UserSubscriptionUpdate(
            user_id=u_old.id,
            user_agent="Happ/4.8.0",
            ip="198.51.100.77",
        )
        sub_old.created_at = now - td(hours=30)

        hwid_old = UserHWID(
            user_id=u_old.id,
            hwid="old-hwid",
            device_os="Android",
            os_version="14",
            device_model="Pixel 8",
        )
        hwid_old.last_used_at = now - td(hours=30)

        # Per-user sub update
        sub_per = UserSubscriptionUpdate(
            user_id=u_per.id,
            user_agent="Happ/4.8.0",
            ip="203.0.113.88",
        )
        sub_per.created_at = now - td(minutes=2)

        db.add_all([sub_recent, hwid_recent, sub_old, hwid_old, sub_per])
        await db.commit()

        uid_recent, uid_old, uid_per = u_recent.id, u_old.id, u_per.id

    global_sub = Subscription(
        rules=[SubRule(pattern=".*", target=ConfigFormat.links_base64)],
        external_sub_enabled=True,
        external_sub_url="https://global.upstream/sub",
        external_sub_hwid="global-hwid",
    )

    # Tick 1: Baseline initialization (65 GB historical on global, 1 GB on vip) + fresh online_at
    tick1_map = {
        "https://global.upstream/sub": {
            "used_traffic": 65_000_000_000,
            "online_at": dt.now(UTC) - td(seconds=10),
            "status": "active",
        },
        "https://vip.upstream/sub/1": {
            "used_traffic": 1_000_000_000,
            "online_at": dt.now(UTC) - td(minutes=10),  # stale -> offline
            "status": "active",
        },
    }

    async def _mock_fetch(url: str, hwid: str | None = None, timeout_seconds: float = 12.0):
        return tick1_map.get(url)

    with (
        patch("app.jobs.sync_upstream_usage.GetDB", _test_get_db),
        patch("app.jobs.sync_upstream_usage.subscription_settings", AsyncMock(return_value=global_sub)),
        patch("app.jobs.sync_upstream_usage.flush_user_sub_updates", AsyncMock(return_value=0)),
        patch("app.jobs.sync_upstream_usage.fetch_upstream_info", side_effect=_mock_fetch),
    ):
        await sync_upstream_usage_once()

    async with session_factory() as db:
        r = await db.get(User, uid_recent)
        o = await db.get(User, uid_old)
        p = await db.get(User, uid_per)
        assert r.used_traffic == 0
        assert r.lifetime_used_traffic == 0
        assert r.online_at is not None
        assert o.used_traffic == 0
        assert o.online_at is None
        assert p.used_traffic == 0
        assert p.online_at is None

    assert "177.202.69.101" in live_ip_tracker.get_user_ips(uid_recent)
    assert live_ip_tracker.get_user_ips(uid_old) == {}
    assert live_ip_tracker.get_user_ips(uid_per) == {}

    # Verify NodeOperation._get_user_ip_list_all_local returns formatted live device even when Xray returns {}
    node_op = NodeOperation(operator_type=OperatorType.SYSTEM)
    async with session_factory() as db:
        with (
            patch("app.operation.node.node_manager.get_healthy_nodes", AsyncMock(return_value=[(1, MagicMock())])),
            patch.object(NodeOperation, "_get_known_server_ips", AsyncMock(return_value={"127.0.0.1"})),
            patch.object(node_op, "_get_node_user_ip_list_safe", AsyncMock(return_value={})),
            patch.object(node_op, "_get_node_user_online_count_safe", AsyncMock(return_value=0)),
            patch.object(live_ip_tracker, "ensure_watching", MagicMock()),
        ):
            ip_list_all = await node_op._get_user_ip_list_all_local(db, uid_recent)
            assert 1 in ip_list_all.nodes
            keys = list(ip_list_all.nodes[1].ips.keys())
            assert len(keys) == 1
            assert keys[0] == "177.202.69.101 | 📱 Samsung Galaxy S25 Ultra | SM-S938B | Android 17 • Happ"

    # Tick 2: +5,000,000 on global (goes only to u_recent), +3,500,000 on vip (hits data_limit 3,000,000 -> limited)
    tick2_map = {
        "https://global.upstream/sub": {
            "used_traffic": 65_005_000_000,
            "online_at": dt.now(UTC) - td(seconds=5),
            "status": "active",
        },
        "https://vip.upstream/sub/1": {
            "used_traffic": 1_003_500_000,
            "online_at": None,
            "status": "active",
        },
    }

    async def _mock_fetch_2(url: str, hwid: str | None = None, timeout_seconds: float = 12.0):
        return tick2_map.get(url)

    with (
        patch("app.jobs.sync_upstream_usage.GetDB", _test_get_db),
        patch("app.jobs.sync_upstream_usage.subscription_settings", AsyncMock(return_value=global_sub)),
        patch("app.jobs.sync_upstream_usage.flush_user_sub_updates", AsyncMock(return_value=0)),
        patch("app.jobs.sync_upstream_usage.fetch_upstream_info", side_effect=_mock_fetch_2),
    ):
        await sync_upstream_usage_once()

    async with session_factory() as db:
        r = await db.get(User, uid_recent)
        o = await db.get(User, uid_old)
        p = await db.get(User, uid_per)
        assert r.used_traffic == 5_000_000
        assert r.lifetime_used_traffic == 5_000_000
        assert r.status == UserStatus.active
        assert o.used_traffic == 0
        assert o.lifetime_used_traffic == 0
        assert p.used_traffic == 3_500_000
        assert p.lifetime_used_traffic == 3_500_000
        assert p.status == UserStatus.limited
        assert p.online_at is not None  # delta > 0 marks online

    assert "203.0.113.88" in live_ip_tracker.get_user_ips(uid_per)

    # Tick 3: Upstream reset (current < baseline) -> 0 delta, no negative bytes
    tick3_map = {
        "https://global.upstream/sub": {
            "used_traffic": 1_000,
            "online_at": dt.now(UTC) - td(minutes=10),
            "status": "active",
        },
    }

    async def _mock_fetch_3(url: str, hwid: str | None = None, timeout_seconds: float = 12.0):
        return tick3_map.get(url)

    with (
        patch("app.jobs.sync_upstream_usage.GetDB", _test_get_db),
        patch("app.jobs.sync_upstream_usage.subscription_settings", AsyncMock(return_value=global_sub)),
        patch("app.jobs.sync_upstream_usage.flush_user_sub_updates", AsyncMock(return_value=0)),
        patch("app.jobs.sync_upstream_usage.fetch_upstream_info", side_effect=_mock_fetch_3),
    ):
        await sync_upstream_usage_once()

    async with session_factory() as db:
        r = await db.get(User, uid_recent)
        assert r.used_traffic == 5_000_000
        assert r.lifetime_used_traffic == 5_000_000

    # Stale online_at (>45s) with delta == 0 must clear external live state immediately
    assert live_ip_tracker.get_user_ips(uid_recent) == {}

    await engine.dispose()
    live_ip_tracker._external_active.clear()
    reset_upstream_sync_state()


def test_live_ip_tracker_external_online_ttl_expiry():
    tracker = NodeLiveIPTracker()
    assert tracker.ttl_seconds == 10.0
    assert live_ip_tracker.ttl_seconds == 10.0
    tracker.record_external_online(77, "177.202.69.101", ttl_seconds=90.0, now=1000.0)
    assert tracker.get_user_ips(77, now=1050.0) == {"177.202.69.101": 1000}
    assert tracker.get_user_ips(77, now=1091.0) == {}

    # replace=True removes previous ghost IP when switching devices/IPs and expires after default 10s TTL
    tracker.record_external_online(77, "80.47.224.193", now=2000.0, replace=True)
    tracker.record_external_online(77, "185.194.37.96", now=2010.0, replace=True)
    assert tracker.get_user_ips(77, now=2015.0) == {"185.194.37.96": 2010}
    assert tracker.get_user_ips(77, now=2021.0) == {}


@pytest.mark.asyncio
async def test_sync_upstream_usage_clears_stale_and_replaces_switched_ip():
    assert UPSTREAM_SYNC_INTERVAL_SECONDS == 3.0
    assert UPSTREAM_ONLINE_FRESHNESS_SECONDS == 15.0
    assert EXTERNAL_ONLINE_TTL_SECONDS == 10.0
    assert UPSTREAM_FETCH_TIMEOUT_SECONDS == 5.0

    reset_upstream_sync_state()
    live_ip_tracker._external_active.clear()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _test_get_db():
        async with session_factory() as s:
            yield s

    now = dt.now(UTC)
    async with session_factory() as db:
        u = User(
            username="switcher",
            status=UserStatus.active,
            used_traffic=0,
            external_sub_url="https://switch.upstream/sub/1",
        )
        db.add(u)
        await db.commit()
        await db.refresh(u)

        sub1 = UserSubscriptionUpdate(user_id=u.id, user_agent="Happ/4.8", ip="80.47.224.193")
        sub1.created_at = now - td(minutes=2)
        db.add(sub1)
        await db.commit()
        uid = u.id

    sub_settings = Subscription(rules=[SubRule(pattern=".*", target=ConfigFormat.links_base64)])

    # Tick 1: online on phone IP 80.47.224.193
    tick_data = {"used_traffic": 1000, "online_at": dt.now(UTC) - td(seconds=5), "status": "active"}
    seen_timeouts: list[float] = []

    async def _mock_fetch(url: str, hwid: str | None = None, timeout_seconds: float = 12.0):
        seen_timeouts.append(timeout_seconds)
        return dict(tick_data)

    with (
        patch("app.jobs.sync_upstream_usage.GetDB", _test_get_db),
        patch("app.jobs.sync_upstream_usage.subscription_settings", AsyncMock(return_value=sub_settings)),
        patch("app.jobs.sync_upstream_usage.flush_user_sub_updates", AsyncMock(return_value=0)),
        patch("app.jobs.sync_upstream_usage.fetch_upstream_info", side_effect=_mock_fetch),
    ):
        await sync_upstream_usage_once()
        assert seen_timeouts == [5.0]
        assert list(live_ip_tracker.get_user_ips(uid).keys()) == ["80.47.224.193"]

        # User switches to PC IP 185.194.37.96 -> old phone IP must be replaced, not kept
        async with session_factory() as db:
            sub2 = UserSubscriptionUpdate(user_id=uid, user_agent="clash-verge/v2.5.10", ip="185.194.37.96")
            sub2.created_at = dt.now(UTC)
            db.add(sub2)
            await db.commit()

        tick_data["online_at"] = dt.now(UTC) - td(seconds=5)
        await sync_upstream_usage_once()
        assert list(live_ip_tracker.get_user_ips(uid).keys()) == ["185.194.37.96"]

        # Upstream online_at becomes stale (>15s) and delta == 0 -> immediately cleared to {}
        tick_data["online_at"] = dt.now(UTC) - td(seconds=20)
        await sync_upstream_usage_once()
        assert live_ip_tracker.get_user_ips(uid) == {}

    await engine.dispose()
    live_ip_tracker._external_active.clear()
    reset_upstream_sync_state()


@pytest.mark.asyncio
async def test_sync_upstream_usage_splits_delta_and_remainder_to_most_recent():
    reset_upstream_sync_state()
    live_ip_tracker._external_active.clear()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _test_get_db():
        async with session_factory() as s:
            yield s

    now = dt.now(UTC)
    async with session_factory() as db:
        u1 = User(username="u1", status=UserStatus.active, used_traffic=0)
        u2 = User(username="u2", status=UserStatus.active, used_traffic=0)
        u3 = User(username="u3", status=UserStatus.active, used_traffic=0)
        db.add_all([u1, u2, u3])
        await db.commit()
        await db.refresh(u1)
        await db.refresh(u2)
        await db.refresh(u3)

        s1 = UserSubscriptionUpdate(user_id=u1.id, user_agent="Happ/4.8", ip="198.51.100.1")
        s1.created_at = now - td(hours=2)
        s2 = UserSubscriptionUpdate(user_id=u2.id, user_agent="Happ/4.8", ip="198.51.100.2")
        s2.created_at = now - td(minutes=1)  # most recently active -> gets remainder
        s3 = UserSubscriptionUpdate(user_id=u3.id, user_agent="Happ/4.8", ip="198.51.100.3")
        s3.created_at = now - td(hours=5)
        db.add_all([s1, s2, s3])
        await db.commit()
        uid1, uid2, uid3 = u1.id, u2.id, u3.id

    global_sub = Subscription(
        rules=[SubRule(pattern=".*", target=ConfigFormat.links_base64)],
        external_sub_enabled=True,
        external_sub_url="https://shared.upstream/sub",
    )

    responses = [
        {"used_traffic": 1000, "online_at": None, "status": "active"},
        {"used_traffic": 1010, "online_at": None, "status": "active"},
    ]

    async def _mock_fetch(url: str, hwid: str | None = None, timeout_seconds: float = 12.0):
        return responses.pop(0)

    with (
        patch("app.jobs.sync_upstream_usage.GetDB", _test_get_db),
        patch("app.jobs.sync_upstream_usage.subscription_settings", AsyncMock(return_value=global_sub)),
        patch("app.jobs.sync_upstream_usage.flush_user_sub_updates", AsyncMock(return_value=0)),
        patch("app.jobs.sync_upstream_usage.fetch_upstream_info", side_effect=_mock_fetch),
    ):
        await sync_upstream_usage_once()
        await sync_upstream_usage_once()

    async with session_factory() as db:
        r1 = await db.get(User, uid1)
        r2 = await db.get(User, uid2)
        r3 = await db.get(User, uid3)
        assert r2.used_traffic == 4  # 10 // 3 + 10 % 3
        assert r1.used_traffic == 3
        assert r3.used_traffic == 3

    await engine.dispose()
    live_ip_tracker._external_active.clear()
    reset_upstream_sync_state()
