import asyncio
import sys
from datetime import UTC, datetime as dt, timedelta as td
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Ensure tests run cleanly even when invoked without explicit PYTHONPATH
from app.core.xray import XRayConfig
from app.db.base import Base
from app.db.models import User, UserHWID, UserStatus, UserSubscriptionUpdate
from app.jobs import ip_limit_checker
from app.node.live_tracker import NodeLiveIPTracker, live_ip_tracker, normalize_client_ip
from app.node import sync as node_sync
from app.operation import OperatorType
from app.operation.node import NodeOperation
from app.utils.device import format_device_ip_key, parse_device_details
from app.utils.device_catalog import resolve_marketing_name


def test_device_catalog_and_details():
    assert resolve_marketing_name("SM-S938B") == "Samsung Galaxy S25 Ultra"
    assert resolve_marketing_name("SM-S938B/DS") == "Samsung Galaxy S25 Ultra"
    assert resolve_marketing_name("2209116AG") == "Redmi Note 12 Pro"
    assert resolve_marketing_name("SM-A165F") == "Samsung Galaxy A16"
    assert resolve_marketing_name("iPhone17,2") == "iPhone 16 Pro Max"

    s25 = parse_device_details(
        user_agent="Happ/2.4.1 (Android 17; SM-S938B/DS)",
        device_os="Android",
        os_version="17",
        device_model="SM-S938B/DS",
    )
    assert s25["icon"] == "📱"
    assert s25["marketing_name"] == "Samsung Galaxy S25 Ultra"
    assert s25["raw_model"] == "SM-S938B/DS"
    assert s25["client_name"] == "Happ"
    assert s25["meta"] == "Android 17 • Happ"
    assert (
        format_device_ip_key("203.0.113.45", s25)
        == "203.0.113.45 | 📱 Samsung Galaxy S25 Ultra | SM-S938B/DS | Android 17 • Happ"
    )

    unknown = parse_device_details(user_agent="Happ/1.0", device_model="CUSTOM-XYZ-99")
    assert unknown["marketing_name"] == "CUSTOM-XYZ-99"
    assert unknown["raw_model"] == ""
    assert unknown["client_name"] == "Happ"


def test_desktop_vpn_clients_and_windows_formatting():
    clash_verge = parse_device_details(user_agent="clash-verge/v2.5.10")
    assert clash_verge["icon"] == "💻"
    assert clash_verge["marketing_name"] == "Clash Verge Desktop"
    assert clash_verge["marketing_name"] != "Connected Device"
    assert clash_verge["client_name"] == "clash-verge"
    assert clash_verge["meta"] == "clash-verge"

    for ua, expected_label in [
        ("clash-nyanpasu/1.6.1", "Clash Nyanpasu Desktop"),
        ("v2rayN/6.45", "v2rayN PC"),
        ("nekoray/3.26", "NekoRay Desktop"),
        ("throne/1.0.0", "Throne Desktop"),
        ("ClashX/1.118.0", "ClashX Desktop"),
        ("mihomo/1.18.0", "Mihomo Desktop"),
        ("flclash/0.8.0", "FlClash Desktop"),
        ("hiddify-next/2.0.5", "Hiddify Desktop"),
        ("sing-box/1.9.0", "sing-box Desktop"),
    ]:
        parsed = parse_device_details(user_agent=ua)
        assert parsed["icon"] == "💻"
        assert parsed["marketing_name"] == expected_label

    assert parse_device_details(user_agent="Shadowrocket/2.2")["icon"] == "📱"
    assert parse_device_details(user_agent="Shadowrocket/2.2")["os_info"] == "iOS"
    assert parse_device_details(user_agent="v2rayNG/1.8.23")["os_info"] == "Android"
    assert parse_device_details(user_agent="Stash/2.5.0")["os_info"] == "Apple"

    win_pc = parse_device_details(
        user_agent="clash-verge/v2.5.10",
        device_os="Windows",
        os_version="10_10.0.19045",
        device_model="Guwanch_x86_64",
    )
    assert win_pc["icon"] == "💻"
    assert win_pc["marketing_name"] == "Guwanch (Windows PC)"
    assert win_pc["raw_model"] == "x86_64"
    assert win_pc["os_info"] == "Windows 10 (10.0.19045)"
    assert win_pc["client_name"] == "clash-verge"
    assert win_pc["meta"] == "Windows 10 (10.0.19045) • clash-verge"

    amd_pc = parse_device_details(device_model="DESKTOP-XYZ_amd64")
    assert amd_pc["icon"] == "💻"
    assert amd_pc["marketing_name"] == "DESKTOP-XYZ"
    assert amd_pc["raw_model"] == "amd64"


@pytest.mark.asyncio
async def test_resolve_user_devices_enriches_no_hwid_desktop_client_from_same_ip():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    now = dt.now(UTC)

    async with session_factory() as db:
        user = User(username="pc_user", status=UserStatus.active)
        db.add(user)
        await db.commit()
        await db.refresh(user)

        hw = UserHWID(
            user_id=user.id,
            hwid="pc-hwid-1",
            device_os="Windows",
            os_version="10_10.0.19045",
            device_model="Guwanch_x86_64",
        )
        hw.last_used_at = now - td(minutes=10)

        sub_old_pc = UserSubscriptionUpdate(
            user_id=user.id,
            user_agent="Happ/2.4.1",
            ip="185.194.37.96",
            hwid="pc-hwid-1",
        )
        sub_old_pc.created_at = now - td(minutes=10)

        sub_clash_verge = UserSubscriptionUpdate(
            user_id=user.id,
            user_agent="clash-verge/v2.5.10",
            ip="185.194.37.96",
            hwid=None,
        )
        sub_clash_verge.created_at = now - td(minutes=1)

        db.add_all([hw, sub_old_pc, sub_clash_verge])
        await db.commit()

        node_op = NodeOperation(operator_type=OperatorType.SYSTEM)
        with patch("app.subscription.sub_update_buffer.flush_user_sub_updates", AsyncMock(return_value=0)):
            ip_to_details, _ = await node_op._resolve_user_devices(db, user, {"127.0.0.1"})

    await engine.dispose()

    details = ip_to_details["185.194.37.96"]
    assert details["icon"] == "💻"
    assert details["marketing_name"] == "Guwanch (Windows PC)"
    assert details["raw_model"] == "x86_64"
    assert details["os_info"] == "Windows 10 (10.0.19045)"
    assert details["client_name"] == "clash-verge"
    assert details["meta"] == "Windows 10 (10.0.19045) • clash-verge"


def test_live_ip_tracker_normalization_ttl_and_clear():
    server_ips = {"127.0.0.1", "57.131.138.15", "216.167.31.51"}
    assert normalize_client_ip("127.0.0.1", server_ips) == ""
    assert normalize_client_ip("[::1]:1234", server_ips) == ""
    assert normalize_client_ip("57.131.138.15", server_ips) == ""
    assert normalize_client_ip("[::ffff:203.0.113.10]:55000", server_ips) == "203.0.113.10"
    assert normalize_client_ip("[2001:db8::1]:443", server_ips) == "2001:db8::1"

    tracker = NodeLiveIPTracker(ttl_seconds=30.0)
    # Loopback & server IPs must be ignored
    assert tracker.record_log_line(1, "2026/12/01 12:00:00 from 127.0.0.1:4444 accepted tcp:1.1.1.1:443 email: 7", now=1000) is None
    assert tracker.record_log_line(
        1, "2026/12/01 12:00:00 from tcp:57.131.138.15:5555 accepted tcp:1.1.1.1:443 [vless -> direct] email: 7", now=1000
    ) == ("7", "57.131.138.15")
    # Real client IPs recorded
    assert tracker.record_log_line(
        1, "2026/12/01 12:00:01 from tcp:203.0.113.10:51111 accepted tcp:1.1.1.1:443 [vless -> direct] email: 7", now=1001
    ) == ("7", "203.0.113.10")
    assert tracker.record_log_line(
        1, "2026/12/01 12:00:02 from [::ffff:203.0.113.11]:52222 accepted tcp:8.8.8.8:443 [vless -> direct] email: 7", now=1002
    ) == ("7", "203.0.113.11")

    ips_now = tracker.get_user_ips(1, "7", server_ips=server_ips, now=1010)
    assert ips_now == {"203.0.113.10": 1001, "203.0.113.11": 1002}

    # TTL expiry
    assert tracker.get_user_ips(1, "7", server_ips=server_ips, now=1040) == {}

    tracker.record_log_line(1, "from 203.0.113.10:1234 accepted tcp:1.1.1.1:443 email: 7", now=2000)
    tracker.clear_user(1, "7")
    assert tracker.get_user_ips(1, "7", server_ips=server_ips, now=2005) == {}


def test_xray_config_enables_stats_and_access_logs():
    cfg = XRayConfig(
        {
            "log": {"loglevel": "error", "access": "none"},
            "api": {"tag": "api", "services": ["HandlerService"]},
            "inbounds": [{"tag": "vless-in", "port": 443, "protocol": "vless", "settings": {"clients": []}}],
            "outbounds": [{"tag": "direct", "protocol": "freedom"}],
        }
    )
    assert "stats" in cfg
    assert cfg["policy"]["levels"]["0"]["statsUserOnline"] is True
    assert "access" not in cfg["log"]
    assert "StatsService" in cfg["api"]["services"]


@pytest.mark.asyncio
async def test_node_operation_multi_device_and_disconnect():
    node_op = NodeOperation(operator_type=OperatorType.SYSTEM)
    fake_user = SimpleNamespace(id=10, username="arzygul", online_at=None)
    server_ips = {"127.0.0.1", "57.131.138.15", "216.167.31.51"}

    s25_details = parse_device_details(user_agent="Happ/2.4.1 (Android 17; SM-S938B/DS)", device_model="SM-S938B/DS")
    xiaomi_details = parse_device_details(user_agent="Happ/2.4.1 (Android 13; 2209116AG)", device_model="2209116AG")
    distinct_sessions = [
        {"ip": "203.0.113.10", "details": s25_details, "created_at": dt.now(UTC)},
        {"ip": "203.0.113.11", "details": xiaomi_details, "created_at": dt.now(UTC)},
    ]
    ip_to_details = {"203.0.113.10": s25_details, "203.0.113.11": xiaomi_details}

    mock_db = MagicMock()
    live_ip_tracker.clear_user_all_nodes("10")

    # 1. Two phones via GetUserOnlineIpListStats (+ server IP filtered out)
    with (
        patch("app.operation.node.get_user_by_id", AsyncMock(return_value=fake_user)),
        patch.object(NodeOperation, "_get_known_server_ips", AsyncMock(return_value=server_ips)),
        patch("app.operation.node.node_manager.get_healthy_nodes", AsyncMock(return_value=[(1, MagicMock())])),
        patch.object(
            node_op,
            "_get_node_user_ip_list_safe",
            AsyncMock(return_value={"203.0.113.10": 1700000010, "203.0.113.11": 1700000020}),
        ),
        patch.object(node_op, "_get_node_user_online_count_safe", AsyncMock(return_value=2)),
        patch.object(NodeOperation, "_resolve_user_devices", AsyncMock(return_value=(ip_to_details, distinct_sessions))),
        patch.object(live_ip_tracker, "ensure_watching", MagicMock()),
    ):
        res = await node_op._get_user_ip_list_all_local(mock_db, 10)
        assert 1 in res.nodes
        keys = list(res.nodes[1].ips.keys())
        assert len(keys) == 2
        assert any("203.0.113.10 | 📱 Samsung Galaxy S25 Ultra | SM-S938B/DS" in k for k in keys)
        assert any("203.0.113.11 | 📱 Redmi Note 12 Pro | 2209116AG" in k for k in keys)

    # 2. GetUserOnlineIpListStats returns empty {}, live_ip_tracker supplies 2 real IPs from node logs
    now_ts = int(dt.now(UTC).timestamp())
    live_ip_tracker.record_log_line(1, "from 203.0.113.10:1111 accepted tcp:1.1.1.1:443 email: 10", now=now_ts)
    live_ip_tracker.record_log_line(1, "from 203.0.113.11:2222 accepted tcp:1.1.1.1:443 email: 10", now=now_ts)
    with (
        patch("app.operation.node.get_user_by_id", AsyncMock(return_value=fake_user)),
        patch.object(NodeOperation, "_get_known_server_ips", AsyncMock(return_value=server_ips)),
        patch("app.operation.node.node_manager.get_healthy_nodes", AsyncMock(return_value=[(1, MagicMock())])),
        patch.object(node_op, "_get_node_user_ip_list_safe", AsyncMock(return_value={})),
        patch.object(node_op, "_get_node_user_online_count_safe", AsyncMock(return_value=2)),
        patch.object(NodeOperation, "_resolve_user_devices", AsyncMock(return_value=(ip_to_details, distinct_sessions))),
        patch.object(live_ip_tracker, "ensure_watching", MagicMock()),
    ):
        res = await node_op._get_user_ip_list_all_local(mock_db, 10)
        assert 1 in res.nodes
        assert len(res.nodes[1].ips) == 2

    # 3. VPN disconnect: online_count == 0 -> clears tracker and returns empty {}
    with (
        patch("app.operation.node.get_user_by_id", AsyncMock(return_value=fake_user)),
        patch.object(NodeOperation, "_get_known_server_ips", AsyncMock(return_value=server_ips)),
        patch("app.operation.node.node_manager.get_healthy_nodes", AsyncMock(return_value=[(1, MagicMock())])),
        patch.object(node_op, "_get_node_user_ip_list_safe", AsyncMock(return_value={})),
        patch.object(node_op, "_get_node_user_online_count_safe", AsyncMock(return_value=0)),
        patch.object(NodeOperation, "_resolve_user_devices", AsyncMock(return_value=(ip_to_details, distinct_sessions))),
        patch.object(live_ip_tracker, "ensure_watching", MagicMock()),
    ):
        res = await node_op._get_user_ip_list_all_local(mock_db, 10)
        assert res.nodes == {}
        assert live_ip_tracker.get_user_ips(1, "10", server_ips) == {}


@pytest.mark.asyncio
async def test_ip_limit_enforcement_and_active_filtering():
    ip_limit_checker._violations_cache.clear()
    node_sync._active_enforcements.clear()

    user = SimpleNamespace(
        id=42,
        username="limit_user",
        status=UserStatus.active,
        uuid_limit=1,
        proxy_settings={"vless": {"id": "11111111-1111-1111-1111-111111111111"}},
    )

    fake_ips_resp = SimpleNamespace(
        nodes={
            1: SimpleNamespace(
                ips={
                    "Active | 📱 Samsung Galaxy S25 Ultra | SM-S938B/DS | Android 17 • Happ": 1700000001,
                    "203.0.113.55 | 📱 Redmi Note 12 Pro | 2209116AG | Android 13 • Happ": 1700000002,
                }
            )
        }
    )

    mock_db_cm = MagicMock()
    mock_db = AsyncMock()
    mock_db.execute.return_value = MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[user]))))
    mock_db_cm.__aenter__.return_value = mock_db
    mock_db_cm.__aexit__.return_value = False

    sever_calls = []

    async def fake_sever(u, block_seconds=10.0):
        sever_calls.append((u.id, block_seconds))

    with (
        patch("app.jobs.ip_limit_checker.GetDB", return_value=mock_db_cm),
        patch.object(NodeOperation, "_get_known_server_ips", AsyncMock(return_value={"127.0.0.1"})),
        patch.object(ip_limit_checker.node_operator, "get_user_ip_list_all_nodes", AsyncMock(return_value=fake_ips_resp)),
        patch("app.jobs.ip_limit_checker.sever_user_connections", side_effect=fake_sever),
    ):
        await ip_limit_checker.check_user_ip_limits_job()
        await asyncio.sleep(0)

    assert 42 in ip_limit_checker._violations_cache
    viol = ip_limit_checker._violations_cache[42]
    assert viol["ip_count"] == 2
    assert viol["ips"] == ["203.0.113.55"]  # 'Active' must NOT be treated as an IP
    assert len(sever_calls) == 1

    # Verify sever_user_connections pushes empty inbounds immediately, prevents re-entry, and re-enables active user
    pushed = []

    async def fake_immediate_sync(proto_user):
        pushed.append(list(proto_user.inbounds))

    async def fake_serialize(u):
        return SimpleNamespace(email=str(u.id), inbounds=["vless-in"])

    live_ip_tracker.record_log_line(1, "from 203.0.113.55:1111 accepted tcp:1.1.1.1:443 email: 42")

    with (
        patch("app.node.sync.node_manager.sync_user_immediately", side_effect=fake_immediate_sync),
        patch("app.node.sync._serialize_user_for_node", side_effect=lambda uid, ps, inbounds=None: SimpleNamespace(email=str(uid), inbounds=inbounds or [])),
        patch("app.node.sync.serialize_user", side_effect=fake_serialize),
        patch("app.node.sync.GetDB", return_value=mock_db_cm),
        patch("app.node.sync.get_user_by_id", AsyncMock(return_value=user)),
        patch("app.node.sync.asyncio.sleep", AsyncMock()),
    ):
        # Simulate concurrent call blocked while active
        node_sync._active_enforcements.add(42)
        await node_sync.sever_user_connections(user, block_seconds=1.0)
        assert pushed == []
        node_sync._active_enforcements.discard(42)

        await node_sync.sever_user_connections(user, block_seconds=1.0)

    assert pushed == [[], ["vless-in"]]
    assert live_ip_tracker.get_user_ips(1, "42") == {}
