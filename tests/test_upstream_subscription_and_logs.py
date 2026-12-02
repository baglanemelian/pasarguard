import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from app.db.crud.user import clear_user_sub_updates
from app.db.models import UserStatus
from app.models.settings import ConfigFormat, SubRule, Subscription
from app.operation import OperatorType
from app.operation.subscription import SubscriptionOperation
from app.subscription.upstream import (
    build_upstream_subscription,
    clear_upstream_cache,
    parse_upstream_uris,
    uris_to_clash_yaml,
)


def test_subscription_settings_external_sub_validation():
    sub = Subscription(
        rules=[SubRule(pattern=".*", target=ConfigFormat.links_base64)],
        external_sub_enabled=True,
        external_sub_url="  https://example.com/sub/token  ",
        external_sub_hwid="  custom-hwid-123  ",
    )
    assert sub.external_sub_enabled is True
    assert sub.external_sub_url == "https://example.com/sub/token"
    assert sub.external_sub_hwid == "custom-hwid-123"

    sub_empty = Subscription(
        rules=[SubRule(pattern=".*", target=ConfigFormat.links)],
        external_sub_enabled=False,
        external_sub_url="   ",
        external_sub_hwid="",
    )
    assert sub_empty.external_sub_url is None
    assert sub_empty.external_sub_hwid is None

    with pytest.raises(ValueError):
        Subscription(
            rules=[SubRule(pattern=".*", target=ConfigFormat.links)],
            external_sub_url="ftp://invalid.example.com",
        )


def test_parse_upstream_uris_plain_and_base64():
    raw_lines = "\n".join(
        [
            "hysteria2://pass1@46.8.230.6:191?sni=example.com&insecure=1#Zurich",
            "vless://11111111-1111-1111-1111-111111111111@203.0.113.10:443?security=reality&pbk=ABC&sid=123#RealityNode",
        ]
    )
    assert len(parse_upstream_uris(raw_lines)) == 2

    b64_payload = base64.b64encode(raw_lines.encode("utf-8")).decode("ascii")
    parsed_b64 = parse_upstream_uris(b64_payload)
    assert len(parsed_b64) == 2
    assert parsed_b64[0].startswith("hysteria2://")
    assert parsed_b64[1].startswith("vless://")


def test_uris_to_clash_yaml_and_deduplication():
    uris = [
        "hysteria2://pw1@46.8.230.6:191?sni=a.example.com&obfs=salamander&obfs-password=opw#Europe",
        "hysteria2://pw2@46.8.230.6:192?sni=b.example.com#Europe",
        "ss://YWVzLTI1Ni1nY206c2VjcmV0@198.51.100.1:8388#SSNode",
        "trojan://tpw@198.51.100.2:443?sni=t.example.com#TrojanNode",
    ]
    yaml_str = uris_to_clash_yaml(uris)
    parsed = yaml.safe_load(yaml_str)
    names = [p["name"] for p in parsed["proxies"]]
    assert names == ["Europe", "Europe (2)", "SSNode", "TrojanNode"]
    assert parsed["proxies"][0]["type"] == "hysteria2"
    assert parsed["proxies"][0]["skip-cert-verify"] is True
    assert parsed["proxies"][0]["obfs"] == "salamander"
    assert parsed["proxies"][2]["type"] == "ss"
    assert parsed["proxies"][2]["cipher"] == "aes-256-gcm"
    assert parsed["proxies"][3]["type"] == "trojan"
    assert "MATCH,PROXY" in parsed["rules"]


@pytest.mark.asyncio
async def test_build_upstream_subscription_formats():
    clear_upstream_cache()
    sample_raw = "hysteria2://pw@46.8.230.6:191?sni=test.local#Zurich\n"

    with patch("app.subscription.upstream.fetch_upstream_raw", AsyncMock(return_value=sample_raw)):
        plain = await build_upstream_subscription("https://example.com/sub/1", "hwid-1", "links", as_base64=False)
        assert plain == "hysteria2://pw@46.8.230.6:191?sni=test.local#Zurich"

        b64 = await build_upstream_subscription("https://example.com/sub/1", "hwid-1", "links", as_base64=True)
        assert base64.b64decode(b64).decode("utf-8") == plain

        clash_yaml = await build_upstream_subscription("https://example.com/sub/1", "hwid-1", "clash_meta", as_base64=False)
        doc = yaml.safe_load(clash_yaml)
        assert doc["proxies"][0]["name"] == "Zurich"


@pytest.mark.asyncio
async def test_clear_user_sub_updates():
    mock_db = AsyncMock()
    mock_db.execute.return_value = SimpleNamespace(rowcount=6)

    with patch("app.db.crud.user.flush_user_sub_updates", AsyncMock()) as mock_flush:
        deleted = await clear_user_sub_updates(mock_db, user_id=99)

    assert deleted == 6
    mock_flush.assert_awaited_once()
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_subscription_operation_fetch_config_uses_upstream():
    op = SubscriptionOperation(operator_type=OperatorType.API)
    fake_sub_settings = Subscription(
        rules=[SubRule(pattern=".*", target=ConfigFormat.links_base64)],
        external_sub_enabled=True,
        external_sub_url="https://example.com/sub/token",
        external_sub_hwid="hwid-abc",
    )
    active_user = SimpleNamespace(id=1, status=UserStatus.active)

    with (
        patch("app.operation.subscription.subscription_settings", AsyncMock(return_value=fake_sub_settings)),
        patch(
            "app.subscription.upstream.fetch_upstream_raw",
            AsyncMock(return_value="hysteria2://pw@46.8.230.6:191?sni=test.local#Zurich\n"),
        ),
    ):
        content, media_type = await op.fetch_config(active_user, ConfigFormat.links_base64)
        assert media_type == "text/plain"
        assert base64.b64decode(content).decode("utf-8") == "hysteria2://pw@46.8.230.6:191?sni=test.local#Zurich"

