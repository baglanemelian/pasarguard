import asyncio
import contextlib
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime as dt
from typing import ClassVar

import psutil
from fastapi import HTTPException
from PasarGuardNodeBridge import Health, NodeAPIError, PasarGuardNode
from PasarGuardNodeBridge.common import service_pb2 as service
from PasarGuardNodeBridge.storage import LifecycleStatus
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import notification
from app.core.manager import core_manager
from app.db import AsyncSession, GetDB
from app.db.crud.node import (
    bulk_reset_node_usage,
    bulk_update_node_status,
    clear_usage_data,
    create_node,
    get_node_by_id,
    get_node_stats,
    get_nodes,
    get_nodes_outbound_usage,
    get_nodes_simple,
    get_nodes_usage,
    modify_node,
    remove_node,
    remove_nodes,
    reorder_nodes,
    reset_node_usage,
    update_node_status,
)
from app.db.crud.user import get_user_by_id, get_user_count_metric_stats
from app.db.models import Node, NodeStatus, NodeUserUsage, ProxyHost, UserHWID, UserSubscriptionUpdate
from app.node.live_tracker import live_ip_tracker, normalize_client_ip
from app.utils.device import format_device_ip_key, parse_device_details
from app.models.admin import AdminDetails
from app.models.core import CoreType
from app.models.node import (
    BulkNodesActionResponse,
    BulkNodeSelection,
    NodeClearUsageQuery,
    NodeCoreUpdate,
    NodeCreate,
    NodeGeoFilesUpdate,
    NodeListQuery,
    NodeModify,
    NodeNotification,
    NodeOutboundUsageQuery,
    NodeResponse,
    NodeSimple,
    NodeSimpleListQuery,
    NodesResponse,
    NodesSimpleResponse,
    NodeStatsPeriodQuery,
    NodeUsageQuery,
    RemoveNodesResponse,
    UsageTable,
    UserIPList,
    UserIPListAll,
)
from app.models.stats import (
    USAGE_RECORD_GRANULARITY,
    NodeOutboundsLatencyResponse,
    NodeOutboundUsageStatsList,
    NodeRealtimeStats,
    NodeStatsList,
    NodeUsageStatsList,
    UserCountMetric,
    UserCountMetricStatsList,
    validate_user_count_metric_scope,
)
from app.nats import needs_shared_bridge_memory
from app.nats.leader import needs_job_leader
from app.nats.node_rpc import node_nats_client
from app.node import UserSyncPreemptedError, core_users, node_manager
from app.node.bridge import FullSyncConflictError
from app.node.heartbeat import heartbeat_interval, keep_alive_too_short, shortest_safe_keep_alive
from app.node.manager_sync import publish_node_sync
from app.node.nats_memory import clear_bridge_memory_for_node
from app.operation import BaseOperation, OperatorType
from app.utils.logger import get_logger
from config import runtime_settings

MAX_MESSAGE_LENGTH = 128
# Cap parallel start/attach so ~100 nodes don't stampede NATS lifecycle KV.
CONNECT_CONCURRENCY = 10
NODE_RESTART_FIELDS = frozenset({"core_config_id", "keep_alive"})
WIREGUARD_BATCHED_START_THRESHOLD = 1000
WIREGUARD_START_BATCH_SIZE = 100
type CoreUsers = list | Callable[[], Awaitable[list]]

logger = get_logger("node-operation")


# Maintenance RPCs (split roles) wait for the node worker, which waits for node-serviced's pg-node command
# (5 minute deadline; the bridge itself allows 330 s). The default node RPC timeout (30 s) is far too short.
_MAINTENANCE_RPC_TIMEOUT = 340.0


class NodeOperation(BaseOperation):
    # Local Start RPCs in progress on this process. Health checks must not fire a
    # second Start just because pg-node still returns "core is not started yet".
    _in_flight_connects: ClassVar[set[int]] = set()

    def __init__(self, operator_type: OperatorType):
        """Select local or remote node-operation handlers for this process role."""
        super().__init__(operator_type)
        if runtime_settings.role.runs_node:
            sync = needs_shared_bridge_memory()
            self._update_node_impl = self._update_node_sync if sync else self._update_node_local
            self._remove_node_impl = self._remove_node_sync if sync else self._remove_node_local
            self._connect_single_impl = self._connect_single_node_sync if sync else self._connect_single_node_local
            self._connect_bulk_impl = self._connect_nodes_bulk_sync if sync else self._connect_nodes_bulk_local
            self._disconnect_single_impl = (
                self._disconnect_single_node_sync if sync else self._disconnect_single_node_local
            )

            self._sync_node_users_impl = self._sync_node_users_local
            self._get_node_stats_impl = self._get_node_system_stats_local
            self._get_nodes_stats_impl = self._get_nodes_system_stats_local
            self._get_outbounds_latency_impl = self._get_outbounds_latency_local
            self._get_user_online_stats_impl = self._get_user_online_stats_local
            self._get_user_ip_list_impl = self._get_user_ip_list_local
            self._get_user_ip_list_all_impl = self._get_user_ip_list_all_local
            self._update_node_api_impl = self._update_node_api_local
            self._update_core_impl = self._update_core_local
            self._update_geofiles_impl = self._update_geofiles_local
            self._get_logs_impl = self._get_logs_local
            self._restart_all_impl = self._restart_all_nodes_local
        else:
            self._update_node_impl = self._update_node_remote
            self._remove_node_impl = self._remove_node_remote
            self._connect_single_impl = self._connect_single_node_remote
            self._connect_bulk_impl = self._connect_nodes_bulk_remote
            self._disconnect_single_impl = self._disconnect_single_node_remote
            self._sync_node_users_impl = self._sync_node_users_remote
            self._get_node_stats_impl = self._get_node_system_stats_remote
            self._get_nodes_stats_impl = self._get_nodes_system_stats_remote
            self._get_outbounds_latency_impl = self._get_outbounds_latency_remote
            self._get_user_online_stats_impl = self._get_user_online_stats_remote
            self._get_user_ip_list_impl = self._get_user_ip_list_remote
            self._get_user_ip_list_all_impl = self._get_user_ip_list_all_remote
            self._update_node_api_impl = self._update_node_api_remote
            self._update_core_impl = self._update_core_remote
            self._update_geofiles_impl = self._update_geofiles_remote
            self._get_logs_impl = self._get_logs_remote
            self._restart_all_impl = self._restart_all_nodes_remote

    async def reorder_nodes(self, db: AsyncSession, ordered_ids: list[int], admin: AdminDetails) -> None:
        """Persist a node order requested by an administrator."""
        if not await reorder_nodes(db, ordered_ids):
            await self.raise_error(message="Node not found", code=404, db=db)
        logger.info('Nodes reordered by admin "%s"', admin.username)

    async def get_db_nodes(
        self,
        db: AsyncSession,
        query: NodeListQuery,
    ) -> NodesResponse:
        db_nodes, count = await get_nodes(
            db=db,
            query=query,
            load_usage_logs=False,
            load_lifetime_usage=True,
        )
        node_responses = [NodeResponse.model_validate(node) for node in db_nodes]
        return NodesResponse(nodes=node_responses, total=count)

    async def get_nodes_simple(
        self,
        db: AsyncSession,
        query: NodeSimpleListQuery,
    ) -> NodesSimpleResponse:
        """Get lightweight node list with only id and name"""
        rows, total = await get_nodes_simple(db=db, query=query)

        nodes = [NodeSimple(id=row[0], name=row[1], status=row[2], core_config_id=row[3]) for row in rows]

        return NodesSimpleResponse(nodes=nodes, total=total)

    @staticmethod
    async def _update_single_node_status(
        db: AsyncSession,
        node_id: int,
        status: NodeStatus,
        message: str = "",
        xray_version: str = "",
        node_version: str = "",
        send_notification: bool = True,
        expected_status: NodeStatus | None = None,
    ) -> bool:
        """
        Update single node status with optional notification.

        Args:
            db (AsyncSession): Database session to use.
            node_id (int): ID of the node to update.
            status (NodeStatus): New status.
            message (str): Status message (e.g., error details).
            xray_version (str): Xray version.
            node_version (str): Node version.
            send_notification (bool): Whether to send notification.
            expected_status: Ignore observations made before a concurrent status change.
        """
        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if not db_node:
            return False
        if expected_status is not None and db_node.status != expected_status:
            return False

        if db_node.status in (NodeStatus.disabled, NodeStatus.limited) and status not in (
            NodeStatus.disabled,
            NodeStatus.limited,
        ):
            return False

        old_status = db_node.status

        if expected_status is not None and old_status == status and db_node.message == message:
            return True

        if status == NodeStatus.error:
            if expected_status is not None:
                xray_version, node_version = db_node.xray_version, db_node.node_version
            logger.error(f"Failed to connect node {db_node.name} with id {db_node.id}, Error: {message}")

        updated = await update_node_status(
            db=db,
            db_node=db_node,
            status=status,
            message=message,
            xray_version=xray_version,
            node_version=node_version,
            expected_status=expected_status,
        )

        if updated is None or db_node.status != status:
            return False
        if not send_notification:
            return True

        if status == NodeStatus.connected and old_status != NodeStatus.connected:
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                xray_version=xray_version,
                node_version=node_version,
            )
            asyncio.create_task(notification.connect_node(node_notif))
        elif status == NodeStatus.error and old_status != NodeStatus.error:
            truncated_message = (
                message[: MAX_MESSAGE_LENGTH - 3] + "..." if len(message) > MAX_MESSAGE_LENGTH else message
            )
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                message=truncated_message,
            )
            asyncio.create_task(notification.error_node(node_notif))

        return True

    @staticmethod
    async def _get_core_users_map(
        db: AsyncSession, core_ids: set[int], *, lazy: bool = False
    ) -> tuple[dict[int, object | None], dict[int, CoreUsers]]:
        if not core_ids:
            return {}, {}

        resolved_cores = await core_manager.get_cores(core_ids | {1})
        default_core = resolved_cores.get(1)
        cores_by_id: dict[int, object | None] = {}
        users_by_core: dict[int, CoreUsers] = {}
        loaded_users: dict[int, list] = {}
        load_lock = asyncio.Lock()

        def user_loader(core_id, core):
            async def load():
                # Bulk connects share one session. Serialize first reads and reuse
                # the same snapshot for nodes that actually need a Start RPC.
                async with load_lock:
                    if core_id not in loaded_users:
                        loaded_users[core_id] = await core_users(
                            db=db, inbound_tags=core.inbounds, allowed_protocols=core.protocols
                        )
                    return loaded_users[core_id]

            return load

        for core_id in core_ids:
            core = resolved_cores.get(core_id) or default_core
            cores_by_id[core_id] = core
            if core is None:
                users_by_core[core_id] = []
                continue

            load = user_loader(core_id, core)
            users_by_core[core_id] = load if lazy else await load()

        return cores_by_id, users_by_core

    @staticmethod
    async def _resume_shared_sync(pg_node: PasarGuardNode):
        if needs_shared_bridge_memory():
            pg_node._work_available.set()
            await pg_node._ensure_sync_worker_running()

    @staticmethod
    async def _attach_if_running(pg_node: PasarGuardNode, node_name: str):
        """Attach to an already-started remote core without calling Start RPC."""
        try:
            state = await pg_node.get_lifecycle_state()
            if (
                state is not None
                and state.observed not in (LifecycleStatus.HEALTHY, LifecycleStatus.STARTING)
                and state.desired is not LifecycleStatus.HEALTHY
            ):
                return None

            info = await pg_node.info()
            if info is None or not info.started or not info.node_version or not info.core_version:
                return None

            # The running flag can outlive a missing WireGuard interface. Confirm
            # a broken backend has recovered before marking the attachment healthy.
            if await pg_node.get_health() is Health.BROKEN or (
                state is not None and state.observed is LifecycleStatus.BROKEN
            ):
                await pg_node.get_backend_stats()

            await pg_node.connect(info.node_version, info.core_version)
            # Shared pending work survives a panel restart. Attaching must
            # wake the lazy bridge worker even without a fresh user update.
            await NodeOperation._resume_shared_sync(pg_node)
            if state is not None:
                await pg_node.update_observed_lifecycle(LifecycleStatus.HEALTHY, expected_epoch=state.epoch)
            logger.debug(
                f'Attached to already-running "{node_name}" node v{info.node_version}, core v{info.core_version}'
            )
            return info
        except Exception as exc:
            logger.debug(f'Attach skipped for "{node_name}": {exc}')
            return None

    @staticmethod
    async def _start_or_attach_node(
        pg_node: PasarGuardNode,
        db_node: Node,
        core,
        users: CoreUsers,
        backend_type,
        *,
        force_start: bool = False,
        stop_first: bool = True,
    ):
        if not force_start:
            state = await pg_node.get_lifecycle_state()
            if state is not None and (
                state.observed in (LifecycleStatus.HEALTHY, LifecycleStatus.STARTING)
                or state.desired is LifecycleStatus.HEALTHY
            ):
                attached = await NodeOperation._attach_if_running(pg_node, db_node.name)
                if attached is not None:
                    return attached
                if state.observed is LifecycleStatus.STARTING:
                    # Another worker is already starting this node right now - don't race
                    # it for the lease (that's a guaranteed 409 plus wasted KV round-trips).
                    # Skip; the next retry cycle will check again once it's done.
                    return

        # Healthy attachments and in-flight starts do not need a user snapshot.
        # Resolve it only when the remote backend really needs to be started,
        # inside the node's full-sync fence: Start replaces the core's user set
        # with this snapshot, so deltas must not land between the read and it.
        fence = getattr(pg_node, "full_sync_fence", None)
        async with fence() if callable(fence) else contextlib.nullcontext() as held:
            if callable(users):
                users = await users()
            if held is not None:
                held.check()
            batch_wireguard_users = (
                backend_type == service.BackendType.WIREGUARD and len(users) >= WIREGUARD_BATCHED_START_THRESHOLD
            )
            start_kwargs = {
                "config": core.to_str(),
                "backend_type": backend_type,
                # Starting WireGuard with thousands of peers makes the lifecycle RPC
                # exceed its short timeout. Bring up the interface first, then apply
                # peers through the node's bounded delta-sync path below.
                "users": [] if batch_wireguard_users else users,
                "keep_alive": db_node.keep_alive,
            }
            if core.type == CoreType.xray:
                start_kwargs["exclude_inbounds"] = core.exclude_inbound_tags

            if force_start and stop_first:
                try:
                    await pg_node.stop()
                except Exception as exc:
                    logger.debug(f'Stop before force start of "{db_node.name}" skipped: {exc}')

            log = logger.info if force_start else logger.debug
            log(f'Starting "{db_node.name}" node')
            if batch_wireguard_users:
                try:
                    info = await pg_node.start(**start_kwargs)
                except asyncio.CancelledError:
                    await NodeOperation._cleanup_cancelled_batched_start(db_node.id, pg_node)
                    raise
            else:
                info = await pg_node.start(**start_kwargs)
            if batch_wireguard_users:
                try:
                    synced_node = await node_manager.sync_users_batched(
                        db_node.id, pg_node, users, batch_size=WIREGUARD_START_BATCH_SIZE
                    )
                    if synced_node is None:
                        raise RuntimeError("node connection changed during initial user sync")
                    if held is not None:
                        held.check()
                except asyncio.CancelledError:
                    await NodeOperation._cleanup_cancelled_batched_start(db_node.id, pg_node)
                    raise
                except UserSyncPreemptedError as exc:
                    # A connection change or removal of the node won. That operation decides
                    # whether the old backend is stopped and reconnects the node itself, so this
                    # start neither stops it nor reports an error (-4 makes connect_node skip).
                    raise NodeAPIError(-4, str(exc)) from exc
                except Exception as exc:
                    try:
                        await node_manager.stop_node_if_current(db_node.id, pg_node)
                    except Exception:
                        pass
                    raise NodeAPIError(500, f"Failed to sync users after starting WireGuard: {exc}") from exc
            return info

    @staticmethod
    async def _cleanup_cancelled_batched_start(node_id: int, pg_node: PasarGuardNode) -> None:
        cleanup_task = asyncio.create_task(node_manager.stop_node_if_current(node_id, pg_node))
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # Keep waiting if shutdown requests cancellation again while the
            # backend is being returned to a consistent stopped state.
            try:
                await cleanup_task
            except Exception:
                pass
        except Exception:
            pass

    @staticmethod
    async def connect_node(
        db_node: Node, core, users: CoreUsers, *, force_start: bool = False, stop_first: bool = True
    ) -> dict | None:
        """
        Connect to a node and return status result (does NOT update database).

        Args:
            db_node (Node): Node object from database.
            core: Pre-fetched core config for this node.
            users: Core users or a deferred snapshot loader, used only for Start.
            force_start: If True, push a new Start RPC even when the core is already running.
            stop_first: With force_start, stop the core before Start. False lets the node apply
                a changed config to the running core when it can.

        Returns:
            dict: {node_id, status, message, xray_version, node_version, old_status}
            None: if connection should be skipped
        """
        pg_node: PasarGuardNode | None = await node_manager.get_node(db_node.id)
        if pg_node is None:
            return None
        if core is None:
            return None

        old_status = db_node.status
        if not force_start:
            try:
                if await pg_node.get_health() == Health.HEALTHY:
                    if old_status == NodeStatus.connected:
                        return None
                    node_version, core_version = await pg_node.get_versions()
                    return {
                        "node_id": db_node.id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": core_version,
                        "node_version": node_version,
                        "old_status": old_status,
                    }
            except Exception:
                pass

        type = service.BackendType.WIREGUARD if core.type == CoreType.wg else service.BackendType.XRAY
        NodeOperation._in_flight_connects.add(db_node.id)

        try:
            info = await NodeOperation._start_or_attach_node(
                pg_node, db_node, core, users, type, force_start=force_start, stop_first=stop_first
            )
            if info is None:
                return None

            log = logger.info if force_start or old_status != NodeStatus.connected else logger.debug
            log(f'Connected to "{db_node.name}" node v{info.node_version}, core run on v{info.core_version}')

            return {
                "node_id": db_node.id,
                "status": NodeStatus.connected,
                "message": "",
                "xray_version": info.core_version,
                "node_version": info.node_version,
                "old_status": old_status,
            }
        except NodeAPIError as e:
            if e.code == -4:
                return None
            if e.code == 409:
                # Another worker holds the lifecycle lease; try attach once more.
                attached = await NodeOperation._attach_if_running(pg_node, db_node.name)
                if attached is not None:
                    return {
                        "node_id": db_node.id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": attached.core_version,
                        "node_version": attached.node_version,
                        "old_status": old_status,
                    }

                # A 409 only ever happens while another worker holds a live, unexpired
                # lifecycle lease (a dead worker's lease always expires via TTL/heartbeat),
                # so this is always legitimate concurrent work elsewhere - starting,
                # stopping, or updating the node's core/geofiles - not a fault with the
                # node itself. The attach above simply couldn't catch up mid-operation.
                # Skip silently instead of flagging the node as errored on every other
                # worker; the next retry cycle will reassess once that operation completes.
                logger.debug(f'"{db_node.name}" node lifecycle lease is held by another worker, will retry')
                return None

            if e.code == -1:
                # A timed-out Start has an ambiguous outcome: cancelling the panel-side
                # request does not guarantee that the remote node stopped starting. Probe
                # it before reporting an error so a late success is attached instead of
                # being torn down by the next health-check reconnect.
                attached = await NodeOperation._attach_if_running(pg_node, db_node.name)
                if attached is not None:
                    logger.debug(f'Attached to "{db_node.name}" after its Start request timed out')
                    return {
                        "node_id": db_node.id,
                        "status": NodeStatus.connected,
                        "message": "",
                        "xray_version": attached.core_version,
                        "node_version": attached.node_version,
                        "old_status": old_status,
                    }

            detail = e.detail[:1020] + "..." if len(e.detail) > 1024 else e.detail

            logger.error(f"Failed to connect node {db_node.name} with id {db_node.id}, Error: {detail}")

            return {
                "node_id": db_node.id,
                "status": NodeStatus.error,
                "message": detail,
                "xray_version": "",
                "node_version": "",
                "old_status": old_status,
            }
        finally:
            NodeOperation._in_flight_connects.discard(db_node.id)

    async def _connect_single_node_background(self, node_id: int, *, force_start: bool = False) -> None:
        try:
            async with GetDB() as db:
                await self._connect_single_impl(db, node_id, force_start=force_start)
        except Exception as exc:
            logger.error(f"Background node connection failed for node {node_id}: {exc}")

    @staticmethod
    def _warn_short_keep_alive(node_name: str, keep_alive: int) -> None:
        # Values that work today stay valid; this only explains a stopped core later.
        if keep_alive_too_short(keep_alive):
            logger.warning(
                'Node "%s" keep_alive %ss is short: the panel sends a heartbeat every %ss, and %s stop its '
                "core. Use at least %ss (120-300s on unstable links), or 0 to never stop it.",
                node_name,
                keep_alive,
                f"{heartbeat_interval(keep_alive):g}",
                "two lost in a row or a job leader change" if needs_job_leader() else "two lost in a row",
                shortest_safe_keep_alive(),
            )

    async def create_node(self, db: AsyncSession, new_node: NodeCreate, admin: AdminDetails) -> NodeResponse:
        await self.get_validated_core_config(db, new_node.core_config_id)
        try:
            db_node = await create_node(db, new_node)
        except IntegrityError:
            await self.raise_error(message=f'Node "{new_node.name}" already exists', code=409, db=db)
        self._warn_short_keep_alive(db_node.name, db_node.keep_alive)

        try:
            await self._update_node_impl(db_node)
            asyncio.create_task(self._connect_single_node_background(db_node.id))
        except NodeAPIError as e:
            await self._update_single_node_status(db, db_node.id, NodeStatus.error, message=e.detail)

        logger.info(f'New node "{db_node.name}" with id "{db_node.id}" added by admin "{admin.username}"')

        node = NodeResponse.model_validate(db_node)
        asyncio.create_task(notification.create_node(node, admin.username))

        return node

    async def modify_node(self, db: AsyncSession, node_id: int, modified_node: NodeModify, admin: AdminDetails) -> Node:
        db_node = await self.get_validated_node(db=db, node_id=node_id)
        if modified_node.core_config_id is not None:
            await self.get_validated_core_config(db, modified_node.core_config_id)

        updates = modified_node.model_dump(exclude_none=True)
        current = {field: getattr(db_node, field) for field in NODE_RESTART_FIELDS}
        # A node without a core runs the default core; sending it is not a core change.
        current["core_config_id"] = current["core_config_id"] or 1
        force_start = any(field in updates and updates[field] != current[field] for field in NODE_RESTART_FIELDS)

        try:
            db_node = await modify_node(db, db_node, modified_node)
        except IntegrityError:
            await self.raise_error(message=f'Node "{db_node.name}" already exists', code=409, db=db)
        if "keep_alive" in updates and updates["keep_alive"] != current["keep_alive"]:
            self._warn_short_keep_alive(db_node.name, db_node.keep_alive)

        if db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            await self.disconnect_single_node(db_node.id)
        else:
            try:
                await self._update_node_impl(db_node)
                asyncio.create_task(self._connect_single_node_background(db_node.id, force_start=force_start))
            except NodeAPIError as e:
                await self._update_single_node_status(db, db_node.id, NodeStatus.error, message=e.detail)

        logger.info(f'Node "{db_node.name}" with id "{db_node.id}" modified by admin "{admin.username}"')

        node = NodeResponse.model_validate(db_node)
        asyncio.create_task(notification.modify_node(node, admin.username))

        return node

    async def remove_node(self, db: AsyncSession, node_id: int, admin: AdminDetails) -> None:
        db_node: Node = await self.get_validated_node(db=db, node_id=node_id)
        node_response = NodeResponse.model_validate(db_node)

        await self._remove_node_impl(db_node.id)
        await remove_node(db=db, db_node=db_node)

        logger.info(f'Node "{node_response.name}" with id "{node_response.id}" deleted by admin "{admin.username}"')

        asyncio.create_task(notification.remove_node(node_response, admin.username))

    async def reset_node_usage(self, db: AsyncSession, node_id: int, admin: AdminDetails) -> NodeResponse:
        """
        Reset a node's traffic usage (uplink and downlink to 0) and create a log entry.

        Args:
            db: Database session
            node_id: ID of the node to reset
            admin: Admin performing the action

        Returns:
            NodeResponse: Updated node object
        """
        db_node = await self.get_validated_node(db=db, node_id=node_id)
        was_limited = db_node.status == NodeStatus.limited

        # Store old values for notification
        old_uplink = db_node.uplink
        old_downlink = db_node.downlink

        # Reset usage (creates log entry and sets uplink/downlink to 0)
        db_node = await reset_node_usage(db, db_node)

        if was_limited:
            await self.connect_single_node(db, db_node.id)
            db_node = await self.get_validated_node(db=db, node_id=node_id)

        # Create response
        node = NodeResponse.model_validate(db_node)

        # Send notification
        asyncio.create_task(notification.reset_node_usage(node, admin.username, old_uplink, old_downlink))

        logger.info(f'Node "{db_node.name}" (ID: {db_node.id}) usage reset by admin "{admin.username}"')

        return node

    async def connect_nodes_bulk(
        self,
        db: AsyncSession,
        nodes: list[Node],
        *,
        force_start: bool = False,
        stop_first: bool = True,
    ) -> None:
        """
        Connect multiple nodes and bulk update their statuses.

        Args:
            db (AsyncSession): Database session.
            nodes (list[Node]): List of nodes to connect.
            force_start: Push a new Start RPC (admin restart / core apply).
            stop_first: With force_start, stop each core before Start.
        """
        await self._connect_bulk_impl(db, nodes, force_start=force_start, stop_first=stop_first)

    async def connect_single_node(
        self, db: AsyncSession, node_id: int, *, force_start: bool = False, health_check: bool = False
    ) -> None:
        """
        Connect a single node and update its status (optimized for single-node operations).

        Uses simple UPDATE statement instead of bulk update to avoid deadlock risks
        and unnecessary complexity.

        Args:
            db (AsyncSession): Database session.
            node_id (int): ID of the node to connect.
            force_start: Push a new Start RPC (admin restart / core apply).
            health_check: Defer automatic recovery status until probes confirm it.
        """
        if health_check:
            return await self.recover_node(db, node_id)
        return await self._connect_single_impl(db, node_id, force_start=force_start)

    async def disconnect_single_node(self, node_id: int) -> None:
        """
        Disconnect a single node from the node manager (stop it from running).

        Used when a node needs to be stopped (e.g., when limited or disabled).

        Args:
            node_id (int): ID of the node to disconnect.
        """
        await self._disconnect_single_impl(node_id)
        logger.info(f'Node "{node_id}" disconnected')

    async def restart_node(self, db: AsyncSession, node_id: int, admin: AdminDetails) -> None:
        await self.connect_single_node(db, node_id, force_start=True)
        logger.info(f'Node "{node_id}" restarted by admin "{admin.username}"')

    async def restart_all_node(
        self, db: AsyncSession, admin: AdminDetails, core_id: int | None = None, *, stop_first: bool = True
    ) -> None:
        await self._restart_all_impl(db, admin, core_id, stop_first=stop_first)
        logger.info(f'All nodes restarted by admin "{admin.username}"')

    async def get_usage(
        self,
        db: AsyncSession,
        query: NodeUsageQuery,
    ) -> NodeUsageStatsList:
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        return await get_nodes_usage(
            db,
            start,
            end,
            period=query.period,
            node_id=query.node_id,
            group_by_node=query.group_by_node,
        )

    async def get_outbound_usage(
        self,
        db: AsyncSession,
        query: NodeOutboundUsageQuery,
    ) -> NodeOutboundUsageStatsList:
        # Outbound rows share the 10 minute bucket of node usage history
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        return await get_nodes_outbound_usage(db, start, end, period=query.period, node_id=query.node_id)

    async def get_user_count_metric(
        self,
        db: AsyncSession,
        metric: UserCountMetric,
        query: NodeUsageQuery,
    ) -> UserCountMetricStatsList:
        start, end = await self.validate_dates(
            query.start, query.end, True, period=query.period, granularity=USAGE_RECORD_GRANULARITY
        )
        try:
            validate_user_count_metric_scope(metric, node_id=query.node_id, group_by_node=query.group_by_node)
        except ValueError as exc:
            await self.raise_error(message=str(exc), code=400)

        return await get_user_count_metric_stats(
            db,
            admins=None,
            start=start,
            end=end,
            period=query.period,
            metric=metric,
            node_id=query.node_id,
            group_by_node=query.group_by_node,
        )

    async def get_logs(self, node_id: int) -> Callable[[], AsyncIterator[asyncio.Queue]]:
        return await self._get_logs_impl(node_id)

    async def get_node_stats_periodic(
        self, db: AsyncSession, node_id: int, query: NodeStatsPeriodQuery
    ) -> NodeStatsList:
        start, end = await self.validate_dates(query.start, query.end, True, period=query.period)

        return await get_node_stats(db, node_id, start, end, period=query.period)

    async def get_node_system_stats(self, node_id: int) -> NodeRealtimeStats:
        return await self._get_node_stats_impl(node_id)

    async def get_nodes_system_stats(self) -> dict[int, NodeRealtimeStats | None]:
        return await self._get_nodes_stats_impl()

    async def get_outbounds_latency(
        self, node_id: int, name: str = "", timeout: int | None = None
    ) -> NodeOutboundsLatencyResponse:
        return await self._get_outbounds_latency_impl(node_id, name, timeout)

    async def _get_node_stats_safe(self, node_id: int) -> NodeRealtimeStats | None:
        """Wrapper method that returns None instead of raising exceptions"""
        try:
            return await self.get_node_system_stats(node_id)
        except Exception as e:
            logger.error(f"Error getting system stats for node {node_id}: {e}")
            return None

    async def get_user_online_stats_by_node(self, db: AsyncSession, node_id: int, user_id: int) -> dict[int, int]:
        return await self._get_user_online_stats_impl(db, node_id, user_id)

    async def get_user_ip_list_by_node(self, db: AsyncSession, node_id: int, user_id: int) -> UserIPList:
        return await self._get_user_ip_list_impl(db, node_id, user_id)

    async def get_user_ip_list_all_nodes(self, db: AsyncSession, user_id: int) -> UserIPListAll:
        return await self._get_user_ip_list_all_impl(db, user_id)

    async def _get_node_user_ip_list_safe(
        self, node_id: int, email: str, server_ips: set[str] | None = None
    ) -> dict[str, int] | None:
        """Wrapper method that returns None instead of raising exceptions, filtering loopback and server IPs."""
        try:
            node = await node_manager.get_node(node_id)
            if node is None:
                return None

            stats = await node.get_user_online_ip_list(email=email)
            if stats is None:
                return None

            loopback_ips = {"127.0.0.1", "::1", "localhost"}
            server_ips = server_ips or set()
            raw_ips = getattr(stats, "ips", None) or {}
            filtered_ips: dict[str, int] = {}
            for ip, ts in dict(raw_ips).items():
                clean_ip = normalize_client_ip(str(ip), server_ips)
                if clean_ip and clean_ip.lower() not in loopback_ips:
                    filtered_ips[clean_ip] = int(ts)
            return filtered_ips
        except NodeAPIError as e:
            if e.code != 404:
                logger.error(f"Error getting IP list for user {email} on node {node_id}: {e}")
            return None
        except Exception as e:
            logger.debug(f"Error reading IP list for user {email} on node {node_id}: {e}")
            return None

    async def _get_node_user_online_count_safe(self, node_id: int, email: str) -> int | None:
        """Wrapper method that returns active socket count or None on communication error."""
        try:
            node = await node_manager.get_node(node_id)
            if node is None:
                return None

            stats = await node.get_user_online_stats(email=email)
            if stats is not None and hasattr(stats, "value"):
                return max(0, int(stats.value))
            return None
        except Exception as e:
            logger.debug(f"Error checking online stats for user {email} on node {node_id}: {e}")
            return None

    async def sync_node_users(self, db: AsyncSession, node_id: int, flush_users: bool = False) -> NodeResponse:
        return await self._sync_node_users_impl(db, node_id, flush_users)

    async def clear_usage_data(self, db: AsyncSession, table: UsageTable, query: NodeClearUsageQuery):
        if query.start and query.end and query.start >= query.end:
            await self.raise_error(code=400, message="Start time must be before end time.")

        try:
            await clear_usage_data(db, table, query.start, query.end)
            return {"detail": f"All data from '{table}' has been deleted successfully."}
        except Exception as e:
            await self.raise_error(code=400, message=f"Deletion failed due to server error: {e!s}")

    async def update_node(self, db: AsyncSession, node_id: int) -> dict:
        await self.get_validated_node(db, node_id, load_usage_logs=False)
        return await self._update_node_api_impl(db, node_id)

    async def update_core(self, db: AsyncSession, node_id: int, node_core_update: NodeCoreUpdate) -> dict:
        await self.get_validated_node(db, node_id, load_usage_logs=False)
        return await self._update_core_impl(db, node_id, node_core_update)

    async def update_geofiles(self, db: AsyncSession, node_id: int, node_geofiles_update: NodeGeoFilesUpdate) -> dict:
        await self.get_validated_node(db, node_id, load_usage_logs=False)
        return await self._update_geofiles_impl(db, node_id, node_geofiles_update)

    async def _update_node_local(self, db_node: Node) -> None:
        await node_manager.update_node(db_node)

    async def _update_node_sync(self, db_node: Node) -> None:
        await self._update_node_local(db_node)
        await publish_node_sync("upsert", db_node.id)

    async def _update_node_remote(self, db_node: Node) -> None:
        await node_nats_client.publish("update_node", {"node_id": db_node.id})

    async def _remove_node_local(self, node_id: int) -> None:
        live_ip_tracker.stop_watching(node_id)
        await node_manager.remove_node(node_id)
        await clear_bridge_memory_for_node(node_id)

    async def _remove_node_sync(self, node_id: int) -> None:
        await self._remove_node_local(node_id)
        await publish_node_sync("remove", node_id)

    async def _remove_node_remote(self, node_id: int) -> None:
        await node_nats_client.publish("remove_node", {"node_id": node_id})

    async def _connect_nodes_bulk_local(
        self, db: AsyncSession, nodes: list[Node], *, force_start: bool = False, stop_first: bool = True
    ) -> None:
        if not nodes:
            return

        core_ids = {node.core_config_id or 1 for node in nodes}
        cores_by_id, users_by_core = await self._get_core_users_map(db, core_ids, lazy=True)
        sem = asyncio.Semaphore(CONNECT_CONCURRENCY)

        async def connect_single(node: Node) -> dict | None:
            if node is None or node.status in (NodeStatus.disabled, NodeStatus.limited):
                return

            async with sem:
                try:
                    await node_manager.update_node(node)
                except NodeAPIError as e:
                    return {
                        "node_id": node.id,
                        "status": NodeStatus.error,
                        "message": e.detail,
                        "xray_version": "",
                        "node_version": "",
                        "old_status": node.status,
                    }

                core_id = node.core_config_id or 1
                return await self.connect_node(
                    node,
                    cores_by_id.get(core_id),
                    users_by_core.get(core_id, []),
                    force_start=force_start,
                    stop_first=stop_first,
                )

        results = await asyncio.gather(*[connect_single(node) for node in nodes])

        # Filter out None results
        valid_results = [r for r in results if r is not None]

        nodes_dict = {node.id: node for node in nodes}

        notifications_to_send = []
        for result in valid_results:
            node = nodes_dict.get(result["node_id"])
            if not node:
                continue

            # Create lightweight notification object
            node_notif = NodeNotification(
                id=result["node_id"],
                name=node.name,
                xray_version=result.get("xray_version"),
                node_version=result.get("node_version"),
                message=result.get("message"),
            )

            notifications_to_send.append(
                {
                    "node": node_notif,
                    "status": result["status"],
                    "old_status": result["old_status"],
                }
            )

        # Bulk update all statuses in ONE query
        await bulk_update_node_status(db, valid_results)

        # Send notifications using pre-built objects
        for notif in notifications_to_send:
            if notif["status"] == NodeStatus.connected and notif["old_status"] != NodeStatus.connected:
                asyncio.create_task(notification.connect_node(notif["node"]))
            elif notif["status"] == NodeStatus.error and notif["old_status"] != NodeStatus.error:
                asyncio.create_task(notification.error_node(notif["node"]))

    async def _connect_nodes_bulk_sync(
        self, db: AsyncSession, nodes: list[Node], *, force_start: bool = False, stop_first: bool = True
    ) -> None:
        await self._connect_nodes_bulk_local(db, nodes, force_start=force_start, stop_first=stop_first)
        for node in nodes:
            if node is not None and node.status not in (NodeStatus.disabled, NodeStatus.limited):
                await publish_node_sync("connect", node.id)

    async def _connect_nodes_bulk_remote(
        self, db: AsyncSession, nodes: list[Node], *, force_start: bool = False, stop_first: bool = True
    ) -> None:
        if not nodes:
            return
        await node_nats_client.publish(
            "connect_nodes_bulk",
            {"node_ids": [node.id for node in nodes], "force_start": force_start, "stop_first": stop_first},
        )

    async def recover_node(self, db: AsyncSession, node_id: int) -> None:
        """Repair a node, leaving status/notifications to consecutive health probes."""
        if (
            await self._connect_single_node_local(db, node_id, defer_health_status=True)
            and needs_shared_bridge_memory()
        ):
            await publish_node_sync("connect", node_id)

    async def _connect_single_node_local(
        self, db: AsyncSession, node_id: int, *, force_start: bool = False, defer_health_status: bool = False
    ) -> bool:
        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            return False

        core_id = db_node.core_config_id or 1
        cores_by_id, users_by_core = await self._get_core_users_map(db, {core_id}, lazy=True)
        core = cores_by_id.get(core_id)
        users = users_by_core.get(core_id, [])

        # Update node manager
        old_status = db_node.status
        try:
            await node_manager.update_node(db_node)
        except NodeAPIError as e:
            if defer_health_status:
                logger.warning("Node recovery failed for %s: %s", node_id, e.detail)
                return False
            # Update status to error using simple CRUD
            await update_node_status(
                db=db,
                db_node=db_node,
                status=NodeStatus.error,
                message=e.detail,
            )

            if old_status != NodeStatus.error:
                node_notif = NodeNotification(
                    id=db_node.id,
                    name=db_node.name,
                    message=e.detail,
                )
                asyncio.create_task(notification.error_node(node_notif))
            return False

        # Connect the node
        result = await NodeOperation.connect_node(db_node, core, users, force_start=force_start)

        if not result:
            return False
        if defer_health_status:
            # A successful Start/attach is not yet a sustained health recovery.
            # A failed repair must not bypass the health failure threshold either.
            return result["status"] == NodeStatus.connected

        # Update status using simple CRUD (NOT bulk!)
        await update_node_status(
            db=db,
            db_node=db_node,
            status=result["status"],
            message=result.get("message", ""),
            xray_version=result.get("xray_version", ""),
            node_version=result.get("node_version", ""),
        )

        # Send appropriate notification
        if result["status"] == NodeStatus.connected and result["old_status"] != NodeStatus.connected:
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                xray_version=result.get("xray_version"),
                node_version=result.get("node_version"),
            )
            asyncio.create_task(notification.connect_node(node_notif))
        elif result["status"] == NodeStatus.error and result["old_status"] != NodeStatus.error:
            node_notif = NodeNotification(
                id=db_node.id,
                name=db_node.name,
                message=result.get("message"),
            )
            asyncio.create_task(notification.error_node(node_notif))

        return True

    async def _connect_single_node_sync(self, db: AsyncSession, node_id: int, *, force_start: bool = False) -> None:
        if await self._connect_single_node_local(db, node_id, force_start=force_start):
            await publish_node_sync("connect", node_id)

    async def _connect_single_node_remote(self, db: AsyncSession, node_id: int, *, force_start: bool = False) -> None:
        await node_nats_client.publish("connect_node", {"node_id": node_id, "force_start": force_start})

    async def _disconnect_single_node_local(self, node_id: int) -> None:
        live_ip_tracker.stop_watching(node_id)
        await node_manager.remove_node(node_id)

    async def _disconnect_single_node_sync(self, node_id: int) -> None:
        await self._disconnect_single_node_local(node_id)
        await publish_node_sync("disconnect", node_id)

    async def _disconnect_single_node_remote(self, node_id: int) -> None:
        await node_nats_client.publish("disconnect_node", {"node_id": node_id})

    async def _restart_all_nodes_local(
        self, db: AsyncSession, admin: AdminDetails, core_id: int | None, *, stop_first: bool = True
    ) -> None:
        nodes, _ = await get_nodes(
            db,
            query=NodeListQuery(
                core_id=core_id,
                status=[NodeStatus.connected, NodeStatus.connecting, NodeStatus.error],
            ),
            load_usage_logs=False,
        )
        await self.connect_nodes_bulk(db, nodes, force_start=True, stop_first=stop_first)

    async def _restart_all_nodes_remote(
        self, db: AsyncSession, admin: AdminDetails, core_id: int | None, *, stop_first: bool = True
    ) -> None:
        await node_nats_client.publish(
            "connect_nodes_bulk", {"core_id": core_id, "force_start": True, "stop_first": stop_first}
        )

    async def _get_logs_local(self, node_id: int) -> Callable[[], AsyncIterator[asyncio.Queue]]:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        return node.stream_logs

    async def _get_logs_remote(self, node_id: int) -> Callable[[], AsyncIterator[asyncio.Queue]]:
        await self.raise_error(message="Node logs are only available via node-worker", code=409)

    async def _get_node_system_stats_local(self, node_id: int) -> NodeRealtimeStats:
        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            stats = await node.get_system_stats()
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)

        if stats is None:
            await self.raise_error(message="Stats not found", code=404)

        return NodeRealtimeStats(
            mem_total=stats.mem_total,
            mem_used=stats.mem_used,
            cpu_cores=stats.cpu_cores,
            cpu_usage=stats.cpu_usage,
            incoming_bandwidth_speed=stats.incoming_bandwidth_speed,
            outgoing_bandwidth_speed=stats.outgoing_bandwidth_speed,
            uptime=stats.uptime,
        )

    async def _get_node_system_stats_remote(self, node_id: int) -> NodeRealtimeStats:
        try:
            data = await node_nats_client.request("get_node_system_stats", {"node_id": node_id})
            return NodeRealtimeStats.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_nodes_system_stats_local(self) -> dict[int, NodeRealtimeStats | None]:
        nodes = await node_manager.get_healthy_nodes()
        stats_tasks = {id: asyncio.create_task(self._get_node_stats_safe(id)) for id, _ in nodes}

        await asyncio.gather(*stats_tasks.values(), return_exceptions=True)

        results = {}
        for node_id, task in stats_tasks.items():
            if task.exception():
                results[node_id] = None
            else:
                results[node_id] = task.result()

        return results

    async def _get_nodes_system_stats_remote(self) -> dict[int, NodeRealtimeStats | None]:
        try:
            data = await node_nats_client.request("get_nodes_system_stats", {})
            return {
                int(node_id): (NodeRealtimeStats.model_validate(value) if value else None)
                for node_id, value in data.items()
            }
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_outbounds_latency_local(
        self, node_id: int, name: str = "", timeout: int | None = None
    ) -> NodeOutboundsLatencyResponse:
        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            latency = await node.get_outbounds_latency(name=name, timeout=timeout)
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)

        if latency is None:
            await self.raise_error(message="Latency not found", code=404)

        return NodeOutboundsLatencyResponse(
            latencies=[
                {
                    "name": item.name,
                    "alive": item.alive,
                    "delay": item.delay,
                    "link": item.link,
                    "last_seen_time": item.last_seen_time,
                    "last_try_time": item.last_try_time,
                    "source": item.source,
                }
                for item in latency.latencies
            ]
        )

    async def _get_outbounds_latency_remote(
        self, node_id: int, name: str = "", timeout: int | None = None
    ) -> NodeOutboundsLatencyResponse:
        try:
            data = await node_nats_client.request(
                "get_outbounds_latency",
                {"node_id": node_id, "name": name, "timeout": timeout},
                timeout=timeout,
            )
            return NodeOutboundsLatencyResponse.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_user_online_stats_local(self, db: AsyncSession, node_id: int, user_id: int) -> dict[int, int]:
        db_user = await get_user_by_id(db, user_id)
        if db_user is None:
            await self.raise_error(message="User not found", code=404)

        node = await node_manager.get_node(node_id)

        if node is None:
            await self.raise_error(message="Node not found", code=404)

        try:
            stats = await node.get_user_online_stats(email=f"{db_user.id}")
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)

        if stats is None:
            await self.raise_error(message="Stats not found", code=404)

        return {node_id: stats.value}

    async def _get_user_online_stats_remote(self, db: AsyncSession, node_id: int, user_id: int) -> dict[int, int]:
        try:
            return await node_nats_client.request("get_user_online_stats", {"node_id": node_id, "user_id": user_id})
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    @staticmethod
    async def _get_known_server_ips(db: AsyncSession) -> set[str]:
        """Collect loopback, local interfaces, node, and proxy host IPs to distinguish server/host from client."""
        server_ips = {"127.0.0.1", "::1", "localhost", "0.0.0.0"}

        # Local system hostname IPs
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None):
                ip = info[4][0]
                if ip:
                    server_ips.add(str(ip).strip().lower())
        except Exception:
            pass

        # All local network interface IPs (ensures VPS public IP is caught even if hostname -> 127.0.1.1)
        try:
            for addrs in psutil.net_if_addrs().values():
                for addr in addrs:
                    if addr.family in (socket.AF_INET, socket.AF_INET6) and addr.address:
                        clean_iface_ip = addr.address.split("%", 1)[0].strip().lower()
                        if clean_iface_ip:
                            server_ips.add(clean_iface_ip)
        except Exception:
            pass

        def _add_addr(raw: str):
            if not raw:
                return
            cleaned = str(raw).strip().lower()
            if not cleaned:
                return
            server_ips.add(cleaned)
            if not re.match(r"^[\d\.:]+$", cleaned):
                try:
                    for res in socket.getaddrinfo(cleaned, None):
                        resolved_ip = res[4][0]
                        if resolved_ip:
                            server_ips.add(str(resolved_ip).strip().lower())
                except Exception:
                    pass

        try:
            n_res = await db.execute(select(Node.address))
            for addr in n_res.scalars().all():
                _add_addr(addr)
        except Exception:
            pass

        try:
            h_res = await db.execute(select(ProxyHost.address, ProxyHost.host))
            for addr_row, host_row in h_res.all():
                if isinstance(addr_row, (list, set, tuple)):
                    for a in addr_row:
                        _add_addr(a)
                elif addr_row:
                    _add_addr(addr_row)

                if isinstance(host_row, (list, set, tuple)):
                    for h in host_row:
                        _add_addr(h)
                elif host_row:
                    _add_addr(host_row)
        except Exception:
            pass

        return server_ips

    @staticmethod
    async def _resolve_user_devices(
        db: AsyncSession, db_user: User, server_ips: set[str]
    ) -> tuple[dict[str, dict[str, str]], list[dict]]:
        """
        Resolve known user device profiles from UserHWID and recent UserSubscriptionUpdate rows.
        Returns:
          - ip_to_details: mapping of valid client_ip -> parsed device details dict
          - distinct_sessions: ordered list of distinct device profiles (most recent first)
            each dict: {"ip": client_ip, "details": dict[str, str], "created_at": datetime | None}
        """
        try:
            from app.subscription.sub_update_buffer import flush_user_sub_updates

            await flush_user_sub_updates()
        except Exception:
            pass

        hwid_details: dict[str, dict] = {}
        try:
            hw_res = await db.execute(
                select(UserHWID.hwid, UserHWID.device_os, UserHWID.os_version, UserHWID.device_model, UserHWID.last_used_at)
                .where(UserHWID.user_id == db_user.id)
                .order_by(UserHWID.last_used_at.desc())
            )
            for row in hw_res.all():
                if row[0]:
                    hwid_details[row[0]] = {
                        "device_os": row[1],
                        "os_version": row[2],
                        "device_model": row[3],
                        "last_used_at": row[4],
                    }
        except Exception as e:
            logger.debug(f"Error reading UserHWID for user {db_user.id}: {e}")

        sub_records = []
        try:
            sub_stmt = (
                select(
                    UserSubscriptionUpdate.ip,
                    UserSubscriptionUpdate.user_agent,
                    UserSubscriptionUpdate.hwid,
                    UserSubscriptionUpdate.created_at,
                )
                .where(UserSubscriptionUpdate.user_id == db_user.id)
                .order_by(UserSubscriptionUpdate.created_at.desc())
                .limit(30)
            )
            sub_res = await db.execute(sub_stmt)
            sub_records = sub_res.all()
        except Exception as e:
            logger.debug(f"Error reading UserSubscriptionUpdate for user {db_user.id}: {e}")

        ip_desktop_hwid: dict[str, dict] = {}
        for s_ip, _s_ua, s_hw, _s_created in sub_records:
            client_ip = normalize_client_ip(s_ip, server_ips)
            if not client_ip or not s_hw or client_ip in ip_desktop_hwid:
                continue
            hw_data = hwid_details.get(s_hw)
            if not hw_data:
                continue
            hw_os = (hw_data.get("device_os") or "").lower()
            hw_model = (hw_data.get("device_model") or "").lower()
            if any(k in hw_os for k in ("windows", "mac", "darwin", "linux")) or any(
                k in hw_model for k in ("x86_64", "amd64")
            ):
                ip_desktop_hwid[client_ip] = hw_data

        ip_to_details: dict[str, dict[str, str]] = {}
        distinct_sessions: list[dict] = []
        seen_device_keys: dict[tuple[str, str], int] = {}

        for s_ip, s_ua, s_hw, s_created in sub_records:
            client_ip = normalize_client_ip(s_ip, server_ips)
            hw_data = hwid_details.get(s_hw, {})
            if not s_hw and client_ip and client_ip in ip_desktop_hwid:
                ua_only = parse_device_details(user_agent=s_ua)
                ua_os_lower = (ua_only.get("os_info") or "").lower()
                is_mobile_ua = any(k in ua_os_lower for k in ("android", "ios", "iphone", "ipad", "ipod"))
                if not is_mobile_ua and (ua_only.get("icon") == "💻" or not ua_os_lower):
                    hw_data = ip_desktop_hwid[client_ip]
            details = parse_device_details(
                user_agent=s_ua,
                hwid=s_hw,
                device_os=hw_data.get("device_os"),
                os_version=hw_data.get("os_version"),
                device_model=hw_data.get("device_model"),
            )

            if client_ip and client_ip not in ip_to_details:
                ip_to_details[client_ip] = details

            device_identity = (
                (details.get("raw_model") or details.get("marketing_name") or "").lower(),
                (details.get("client_name") or "").lower(),
            )
            if device_identity not in seen_device_keys:
                seen_device_keys[device_identity] = len(distinct_sessions)
                distinct_sessions.append(
                    {
                        "ip": client_ip,
                        "details": details,
                        "created_at": s_created,
                    }
                )
            elif client_ip and not distinct_sessions[seen_device_keys[device_identity]]["ip"]:
                distinct_sessions[seen_device_keys[device_identity]]["ip"] = client_ip

        for hw_hwid, hw_data in hwid_details.items():
            details = parse_device_details(
                hwid=hw_hwid,
                device_os=hw_data.get("device_os"),
                os_version=hw_data.get("os_version"),
                device_model=hw_data.get("device_model"),
            )
            model_key = (details.get("raw_model") or details.get("marketing_name") or "").lower()
            existing_idx = next(
                (i for i, (m_k, _) in enumerate(seen_device_keys.keys()) if m_k and m_k == model_key),
                None,
            )
            if existing_idx is None:
                seen_device_keys[(model_key, "")] = len(distinct_sessions)
                distinct_sessions.append(
                    {
                        "ip": "",
                        "details": details,
                        "created_at": hw_data.get("last_used_at"),
                    }
                )

        return ip_to_details, distinct_sessions

    @staticmethod
    def _format_ip_entries(
        live_ips: dict[str, int],
        online_count: int | None,
        ip_to_details: dict[str, dict[str, str]],
        distinct_sessions: list[dict],
        now_ts: int,
    ) -> dict[str, int]:
        used_session_indices: set[int] = set()
        formatted_ips: dict[str, int] = {}

        def _insert_entry(ip_val: str, details: dict[str, str], ts_val: int) -> None:
            key = format_device_ip_key(ip_val, details)
            if key in formatted_ips:
                slot = 2
                while True:
                    d_copy = dict(details)
                    d_copy["marketing_name"] = f"{details.get('marketing_name') or 'Connected Device'} ({slot})"
                    candidate = format_device_ip_key(ip_val, d_copy)
                    if candidate not in formatted_ips:
                        key = candidate
                        break
                    slot += 1
            formatted_ips[key] = ts_val

        def _match_session_for_ip(ip_val: str) -> dict[str, str]:
            if ip_val in ip_to_details:
                matched_details = ip_to_details[ip_val]
                for idx, sess in enumerate(distinct_sessions):
                    if idx not in used_session_indices and (sess.get("ip") == ip_val or sess["details"] == matched_details):
                        used_session_indices.add(idx)
                        break
                return matched_details

            for idx, sess in enumerate(distinct_sessions):
                if idx not in used_session_indices:
                    used_session_indices.add(idx)
                    return sess["details"]

            return {"icon": "📱", "marketing_name": "Connected Device", "raw_model": "", "meta": ""}

        for ip_val, ts_val in sorted(live_ips.items(), key=lambda item: item[1], reverse=True):
            details = _match_session_for_ip(ip_val)
            _insert_entry(ip_val, details, ts_val)

        if online_count is not None and online_count > len(formatted_ips):
            for idx_extra in range(len(formatted_ips), online_count):
                extra_details = None
                for s_idx, sess in enumerate(distinct_sessions):
                    if s_idx not in used_session_indices:
                        used_session_indices.add(s_idx)
                        extra_details = sess["details"]
                        break
                if extra_details is None:
                    extra_details = {
                        "icon": "📱",
                        "marketing_name": f"Connected Device #{idx_extra + 1}",
                        "raw_model": "",
                        "meta": "",
                    }
                _insert_entry("Active", extra_details, now_ts)

        return formatted_ips

    @staticmethod
    def _build_node_user_ips(
        node_id: int,
        email: str,
        raw_ips: dict[str, int] | None,
        online_count: int | None,
        server_ips: set[str],
        ip_to_details: dict[str, dict[str, str]],
        distinct_sessions: list[dict],
        now_utc: dt,
    ) -> dict[str, int]:
        """Build authoritative per-node formatted IP+device entries without cross-user leakage."""
        live_ip_tracker.ensure_watching(node_id)
        now_ts = int(now_utc.timestamp())

        # Strict offline guarantee when node confirms 0 active sockets and no raw Xray IPs
        if online_count == 0 and not raw_ips:
            live_ip_tracker.clear_user(node_id, email)
            return {}

        live_ips: dict[str, int] = dict(raw_ips or {})
        tracked_ips = live_ip_tracker.get_user_ips(node_id, email, server_ips, now=now_ts)
        for t_ip, t_ts in tracked_ips.items():
            live_ips[t_ip] = max(live_ips.get(t_ip, 0), t_ts)

        if live_ips:
            return NodeOperation._format_ip_entries(
                live_ips=live_ips,
                online_count=online_count,
                ip_to_details=ip_to_details,
                distinct_sessions=distinct_sessions,
                now_ts=now_ts,
            )

        # Node reports online_count > 0 even though Xray hasn't flushed raw IPs or log lines yet
        if online_count is not None and online_count > 0:
            formatted_ips: dict[str, int] = {}
            used_fallback_ips: set[str] = set()
            for idx in range(online_count):
                if idx < len(distinct_sessions):
                    sess = distinct_sessions[idx]
                    details = sess["details"]
                    s_ip = ""
                    cand_ip = sess.get("ip") or ""
                    s_created = sess.get("created_at")
                    if cand_ip and cand_ip not in used_fallback_ips and s_created is not None:
                        if s_created.tzinfo is None:
                            s_created = s_created.replace(tzinfo=UTC)
                        if (now_utc - s_created).total_seconds() <= 86400:
                            used_fallback_ips.add(cand_ip)
                            s_ip = cand_ip
                    key = format_device_ip_key(s_ip or "Active", details)
                else:
                    fallback_details = {
                        "icon": "📱",
                        "marketing_name": f"Connected Device #{idx + 1}",
                        "raw_model": "",
                        "meta": "",
                    }
                    key = format_device_ip_key("Active", fallback_details)
                if key in formatted_ips:
                    key = f"{key} ({idx + 1})"
                formatted_ips[key] = now_ts
            return formatted_ips

        return {}

    async def _get_user_ip_list_local(self, db: AsyncSession, node_id: int, user_id: int) -> UserIPList:
        db_user = await get_user_by_id(db, user_id)
        if db_user is None:
            await self.raise_error(message="User not found", code=404)

        server_ips = await self._get_known_server_ips(db)
        email = f"{db_user.id}"
        raw_ips = await self._get_node_user_ip_list_safe(node_id, email, server_ips)
        online_count = await self._get_node_user_online_count_safe(node_id, email)

        now_utc = dt.now(UTC)
        now_ts = int(now_utc.timestamp())
        ip_to_details, distinct_sessions = await self._resolve_user_devices(db, db_user, server_ips)
        formatted_ips = self._build_node_user_ips(
            node_id=node_id,
            email=email,
            raw_ips=raw_ips,
            online_count=online_count,
            server_ips=server_ips,
            ip_to_details=ip_to_details,
            distinct_sessions=distinct_sessions,
            now_utc=now_utc,
        )
        if not formatted_ips:
            external_ips = live_ip_tracker.get_external_user_ips(db_user.id, server_ips, now=now_ts)
            if external_ips:
                formatted_ips = self._format_ip_entries(
                    live_ips=external_ips,
                    online_count=None,
                    ip_to_details=ip_to_details,
                    distinct_sessions=distinct_sessions,
                    now_ts=now_ts,
                )
        return UserIPList(ips=formatted_ips)

    async def _get_user_ip_list_remote(self, db: AsyncSession, node_id: int, user_id: int) -> UserIPList:
        try:
            data = await node_nats_client.request("get_user_ip_list", {"node_id": node_id, "user_id": user_id})
            return UserIPList.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _get_user_ip_list_all_local(self, db: AsyncSession, user_id: int) -> UserIPListAll:
        db_user = await get_user_by_id(db, user_id)
        if db_user is None:
            await self.raise_error(message="User not found", code=404)

        server_ips = await self._get_known_server_ips(db)
        nodes = await node_manager.get_healthy_nodes()
        email = f"{db_user.id}"

        ip_list_tasks = {
            id: asyncio.create_task(self._get_node_user_ip_list_safe(id, email, server_ips))
            for id, _ in nodes
        }
        online_stats_tasks = {
            id: asyncio.create_task(self._get_node_user_online_count_safe(id, email))
            for id, _ in nodes
        }

        await asyncio.gather(*ip_list_tasks.values(), *online_stats_tasks.values(), return_exceptions=True)

        node_raw_ips: dict[int, dict[str, int]] = {}
        for node_id, task in ip_list_tasks.items():
            if not task.exception() and task.result():
                node_raw_ips[node_id] = task.result()

        node_online_counts: dict[int, int | None] = {}
        for node_id, task in online_stats_tasks.items():
            if not task.exception():
                node_online_counts[node_id] = task.result()
            else:
                node_online_counts[node_id] = None

        now_utc = dt.now(UTC)
        now_ts = int(now_utc.timestamp())
        ip_to_details, distinct_sessions = await self._resolve_user_devices(db, db_user, server_ips)

        results: dict[int, UserIPList] = {}
        for node_id, _ in nodes:
            node_ips = self._build_node_user_ips(
                node_id=node_id,
                email=email,
                raw_ips=node_raw_ips.get(node_id),
                online_count=node_online_counts.get(node_id),
                server_ips=server_ips,
                ip_to_details=ip_to_details,
                distinct_sessions=distinct_sessions,
                now_utc=now_utc,
            )
            if node_ips:
                results[node_id] = UserIPList(ips=node_ips)

        external_ips = live_ip_tracker.get_external_user_ips(db_user.id, server_ips, now=now_ts)
        if external_ips:
            ext_formatted = self._format_ip_entries(
                live_ips=external_ips,
                online_count=None,
                ip_to_details=ip_to_details,
                distinct_sessions=distinct_sessions,
                now_ts=now_ts,
            )
            if ext_formatted:
                target_node_id = next(iter(results), nodes[0][0] if nodes else 0)
                if target_node_id in results and results[target_node_id] is not None:
                    merged_ips = dict(results[target_node_id].ips)
                    for k, v in ext_formatted.items():
                        merged_ips[k] = max(merged_ips.get(k, 0), v)
                    results[target_node_id] = UserIPList(ips=merged_ips)
                else:
                    results[target_node_id] = UserIPList(ips=ext_formatted)

        return UserIPListAll(nodes=results)

    async def _get_user_ip_list_all_remote(self, db: AsyncSession, user_id: int) -> UserIPListAll:
        try:
            data = await node_nats_client.request("get_user_ip_list_all", {"user_id": user_id})
            return UserIPListAll.model_validate(data)
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _sync_node_users_local(self, db: AsyncSession, node_id: int, flush_users: bool) -> NodeResponse:
        db_node = await self.get_validated_node(db, node_id=node_id)

        if db_node.status != NodeStatus.connected:
            await self.raise_error(message="Node is not connected", code=406)

        pg_node = await node_manager.get_node(node_id)
        if pg_node is None:
            await self.raise_error(message="Node is not connected", code=409)

        try:
            core_id = db_node.core_config_id or 1
            # Defer the snapshot read: sync_full takes it inside the node's
            # fence, after any queued deltas were drained, so nothing created
            # between the read and the flush can be lost.
            _, users_by_core = await self._get_core_users_map(db, {core_id}, lazy=True)
            users = users_by_core.get(core_id, [])
            if await node_manager.sync_full(node_id, users, flush_pending=flush_users) is None:
                await self.raise_error(message="Node is not connected", code=409)
        except UserSyncPreemptedError:
            # An edit of the node's connection or its removal won; this is not a node fault,
            # so the node status is left alone and the admin can simply retry.
            await self.raise_error(
                message="User sync was interrupted by a change to the node's connection or its removal, retry",
                code=409,
            )
        except FullSyncConflictError as e:
            # Another snapshot (a Start, a repair) holds the node's fence (409), or deliveries are
            # still in flight past their lease (503); nothing reached the node.
            await self.raise_error(message=e.detail, code=e.code)
        except NodeAPIError as e:
            await update_node_status(db=db, db_node=db_node, status=NodeStatus.error, message=e.detail)
            await self.raise_error(message=e.detail, code=e.code)

        return NodeResponse.model_validate(db_node)

    async def _sync_node_users_remote(self, db: AsyncSession, node_id: int, flush_users: bool) -> NodeResponse:
        await node_nats_client.publish(
            "sync_node_users",
            {"node_id": node_id, "flush_users": flush_users},
        )
        return NodeResponse.model_validate(await self.get_validated_node(db, node_id))

    @staticmethod
    async def refresh_node_versions(
        db: AsyncSession,
        node_id: int,
        node: PasarGuardNode,
        timeout: int | None = None,
        *,
        persist: bool = True,
    ) -> bool:
        """Read live versions and persist them only for the current connected node."""
        info = await node.info(timeout=timeout)
        if info is None or not info.started or not info.node_version or not info.core_version:
            return False
        if await node_manager.get_node(node_id) is not node:
            return False

        if not persist:
            await node.set_reported_versions(info.node_version, info.core_version)
            return True

        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status != NodeStatus.connected:
            return False
        if db_node.node_version != info.node_version or db_node.xray_version != info.core_version:
            db_node.node_version = info.node_version
            db_node.xray_version = info.core_version
            await db.commit()
        await node.set_reported_versions(info.node_version, info.core_version)
        return True

    @staticmethod
    async def _mark_node_reconnecting_after_update(db: AsyncSession, node_id: int, node: PasarGuardNode) -> None:
        """Leave a restarted node for the health job to attach or start."""
        db_node = await get_node_by_id(db, node_id, load_usage_logs=False)
        if db_node is None or db_node.status in (NodeStatus.disabled, NodeStatus.limited):
            return
        await update_node_status(
            db,
            db_node,
            NodeStatus.connecting,
            message="",
            xray_version="",
            node_version="",
        )
        await node.set_health(Health.NOT_CONNECTED)

    async def _update_node_api_local(self, db: AsyncSession, node_id: int) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.update_node()
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _update_node_api_remote(self, db: AsyncSession, node_id: int) -> dict:
        try:
            return await node_nats_client.request(
                "update_node_api", {"node_id": node_id}, timeout=_MAINTENANCE_RPC_TIMEOUT
            )
        except RuntimeError as exc:
            await self.handle_rpc_error(exc)

    async def _update_core_local(self, db: AsyncSession, node_id: int, node_core_update: NodeCoreUpdate) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.update_core(node_core_update.model_dump(mode="json"))
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _update_core_remote(self, db: AsyncSession, node_id: int, node_core_update: NodeCoreUpdate) -> dict:
        return await node_nats_client.request(
            "update_core",
            {"node_id": node_id, "core_update": node_core_update.model_dump(mode="json")},
            timeout=_MAINTENANCE_RPC_TIMEOUT,
        )

    async def _update_geofiles_local(
        self, db: AsyncSession, node_id: int, node_geofiles_update: NodeGeoFilesUpdate
    ) -> dict:
        node = await node_manager.get_node(node_id)
        if node is None:
            await self.raise_error(message="Node not found", code=404)
        try:
            response = await node.update_geofiles(node_geofiles_update.model_dump(mode="json"))
        except NodeAPIError as e:
            await self.raise_error(message=e.detail, code=e.code)
        await self._mark_node_reconnecting_after_update(db, node_id, node)
        return response.json()

    async def _update_geofiles_remote(
        self, db: AsyncSession, node_id: int, node_geofiles_update: NodeGeoFilesUpdate
    ) -> dict:
        return await node_nats_client.request(
            "update_geofiles",
            {"node_id": node_id, "geofiles_update": node_geofiles_update.model_dump(mode="json")},
            timeout=_MAINTENANCE_RPC_TIMEOUT,
        )

    async def bulk_remove_nodes(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> RemoveNodesResponse:
        """Remove multiple nodes by ID"""
        db_nodes = []
        for node_id in bulk_nodes.ids:
            db_node = await self.get_validated_node(db, node_id)
            db_nodes.append(db_node)

        node_ids = [n.id for n in db_nodes]
        node_names = [n.name for n in db_nodes]
        node_responses = [NodeResponse.model_validate(n) for n in db_nodes]

        # Remove nodes from RPC first
        for node_id in node_ids:
            await self._remove_node_impl(node_id)

        # Batch delete using CRUD function
        await remove_nodes(db, node_ids)

        # Notify
        for node_response in node_responses:
            logger.info(f'Node "{node_response.name}" with id "{node_response.id}" deleted by admin "{admin.username}"')
            asyncio.create_task(notification.remove_node(node_response, admin.username))

        return RemoveNodesResponse(nodes=node_names, count=len(db_nodes))

    async def _get_validated_nodes(self, db: AsyncSession, node_ids: list[int] | set[int]) -> list[Node]:
        if not node_ids:
            return []

        ids_list = list(node_ids)
        db_nodes, _ = await get_nodes(db, NodeListQuery(ids=ids_list, limit=len(ids_list)), load_usage_logs=False)

        found_ids = {n.id for n in db_nodes}
        missing = set(ids_list) - found_ids
        if missing:
            await self.raise_error(message="Node not found", code=404)

        return list(db_nodes)

    @staticmethod
    def _build_bulk_action_response(nodes: list[Node | NodeResponse]) -> BulkNodesActionResponse:
        names = [node.name for node in nodes]
        return BulkNodesActionResponse(nodes=names, count=len(names))

    @staticmethod
    def _build_node_modify_payload(node: Node) -> NodeModify:
        return NodeModify(
            name=node.name,
            address=node.address,
            port=node.port,
            api_port=node.api_port,
            usage_coefficient=node.usage_coefficient,
            connection_type=node.connection_type,
            server_ca=node.server_ca,
            keep_alive=node.keep_alive,
            core_config_id=node.core_config_id,
            api_key=node.api_key,
            data_limit=node.data_limit,
            data_limit_reset_strategy=node.data_limit_reset_strategy,
            reset_time=node.reset_time,
            default_timeout=node.default_timeout,
            internal_timeout=node.internal_timeout,
        )

    async def bulk_set_nodes_status(
        self,
        db: AsyncSession,
        bulk_nodes: BulkNodeSelection,
        admin: AdminDetails,
        *,
        status: NodeStatus,
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)
        nodes_to_update = [db_node for db_node in db_nodes if db_node.status != status]

        for db_node in nodes_to_update:
            payload = self._build_node_modify_payload(db_node)
            payload.status = status
            await self.modify_node(db, node_id=db_node.id, modified_node=payload, admin=admin)

        action = "enabled" if status != NodeStatus.disabled else "disabled"
        for db_node in nodes_to_update:
            logger.info(f'Node "{db_node.name}" bulk {action} by admin "{admin.username}"')

        return self._build_bulk_action_response(nodes_to_update)

    async def bulk_reset_nodes_usage(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)
        old_usages = {node.id: (node.uplink, node.downlink) for node in db_nodes}
        limited_node_ids = {node.id for node in db_nodes if node.status == NodeStatus.limited}

        db_nodes = await bulk_reset_node_usage(db, db_nodes)

        for db_node in db_nodes:
            if db_node.id in limited_node_ids:
                await self.connect_single_node(db, db_node.id)
                db_node = await self.get_validated_node(db=db, node_id=db_node.id)

            node = NodeResponse.model_validate(db_node)
            old_uplink, old_downlink = old_usages[db_node.id]
            asyncio.create_task(notification.reset_node_usage(node, admin.username, old_uplink, old_downlink))
            logger.info(f'Node "{db_node.name}" usage reset by admin "{admin.username}"')

        return self._build_bulk_action_response(db_nodes)

    async def bulk_restart_nodes(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)

        await self.connect_nodes_bulk(db, db_nodes, force_start=True)

        for db_node in db_nodes:
            logger.info(f'Node "{db_node.name}" restarted by admin "{admin.username}"')

        return self._build_bulk_action_response(db_nodes)

    async def bulk_update_nodes(
        self, db: AsyncSession, bulk_nodes: BulkNodeSelection, admin: AdminDetails
    ) -> BulkNodesActionResponse:
        db_nodes = await self._get_validated_nodes(db, bulk_nodes.ids)

        updated_nodes = []
        errors = []
        for db_node in db_nodes:
            try:
                await self.update_node(db, db_node.id)
            except HTTPException as exc:
                errors.append(exc)
                logger.warning(f'Node "{db_node.name}" bulk update failed by admin "{admin.username}": {exc}')
                continue

            updated_nodes.append(db_node)
            logger.info(f'Node "{db_node.name}" updated by admin "{admin.username}"')

        if not updated_nodes and errors:
            raise errors[0]

        return self._build_bulk_action_response(updated_nodes)
