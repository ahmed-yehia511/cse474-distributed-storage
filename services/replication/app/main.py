"""Replication Service FastAPI application (T5 planning + T7 recovery & integrity)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, Header, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.common import AppError, create_service_app, get_request_id, success_response
from app.config import Settings, load_settings
from app.db import (
    ReplicationPolicy,
    ReplicationTask,
    check_db_health,
    create_db_engine,
    init_db,
    make_session_factory,
)


class PlanRequest(BaseModel):
    chunk_id: int | str
    size: int = Field(ge=0)
    exclude_nodes: list[str] = Field(default_factory=list)
    factor: int | None = Field(default=None, ge=1, le=10)


class NodeDownRequest(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    base_url: str | None = None


class IntegrityCheckRequest(BaseModel):
    auto_repair: bool = True


def _chunk_object_key(chunk_id: str | int) -> str:
    s = str(chunk_id)
    return s if s.startswith("c-") else f"c-{s}"


def _numeric_chunk_id(chunk_id: str | int) -> int:
    s = str(chunk_id)
    if s.startswith("c-"):
        s = s[2:]
    return int(s)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_service_token(cfg: Settings, provided: str | None) -> None:
    if not cfg.internal_service_token or not provided or not hmac.compare_digest(
        provided, cfg.internal_service_token
    ):
        raise AppError("UNAUTHORIZED_SERVICE", "Invalid or missing service token.", status_code=401)


def _service_headers(cfg: Settings, request_id: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if cfg.internal_service_token:
        headers["X-Service-Token"] = cfg.internal_service_token
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def _fetch_up_nodes(cfg: Settings) -> list[dict[str, Any]]:
    url = f"{cfg.node_registry_url.rstrip('/')}/nodes"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(url, params={"status": "UP"}, headers=_service_headers(cfg))
    except httpx.HTTPError as exc:
        raise AppError(
            "NODE_REGISTRY_UNAVAILABLE",
            f"Failed to contact Node Registry: {exc}",
            status_code=503,
        ) from None
    if resp.status_code != 200:
        raise AppError(
            "NODE_REGISTRY_ERROR",
            f"Node Registry returned HTTP {resp.status_code}.",
            status_code=503,
        )
    return list(resp.json().get("data", {}).get("nodes", []))


def _default_get_node_chunks(cfg: Settings, node_id: str) -> list[dict[str, Any]]:
    url = f"{cfg.metadata_service_url.rstrip('/')}/internal/nodes/{node_id}/chunks"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(url, headers=_service_headers(cfg))
    except httpx.HTTPError as exc:
        raise AppError("METADATA_UNAVAILABLE", f"Metadata unavailable: {exc}", 503) from None
    if resp.status_code != 200:
        raise AppError("METADATA_ERROR", f"Metadata returned HTTP {resp.status_code}.", 503)
    return list(resp.json().get("data", {}).get("chunks", []))


def _default_get_all_chunks(cfg: Settings) -> list[dict[str, Any]]:
    url = f"{cfg.metadata_service_url.rstrip('/')}/internal/chunks"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(url, headers=_service_headers(cfg))
    except httpx.HTTPError as exc:
        raise AppError("METADATA_UNAVAILABLE", f"Metadata unavailable: {exc}", 503) from None
    if resp.status_code != 200:
        raise AppError("METADATA_ERROR", f"Metadata returned HTTP {resp.status_code}.", 503)
    return list(resp.json().get("data", {}).get("chunks", []))


def _default_update_chunk_replicas(
    cfg: Settings,
    chunk_id: int,
    add_nodes: list[str],
    remove_nodes: list[str],
) -> bool:
    url = f"{cfg.metadata_service_url.rstrip('/')}/chunks/{chunk_id}/replicas"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.put(
                url,
                json={"add_nodes": add_nodes, "remove_nodes": remove_nodes},
                headers=_service_headers(cfg),
            )
            return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False


def _default_get_object(cfg: Settings, base_url: str, object_key: str) -> bytes | None:
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.get(
                f"{base_url.rstrip('/')}/objects/{object_key}",
                headers=_service_headers(cfg),
            )
            return resp.content if resp.status_code == 200 else None
    except httpx.HTTPError:
        return None


def _default_put_object(
    cfg: Settings, base_url: str, object_key: str, data: bytes, sha256_hex: str
) -> bool:
    headers = _service_headers(cfg)
    headers["X-Chunk-SHA256"] = sha256_hex
    headers["Content-Type"] = "application/octet-stream"
    try:
        with httpx.Client(timeout=cfg.http_timeout_seconds) as client:
            resp = client.put(
                f"{base_url.rstrip('/')}/objects/{object_key}",
                content=data,
                headers=headers,
            )
            return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False


def _get_default_factor(session_factory: Any, fallback: int) -> int:
    with session_factory() as db:
        policy = db.execute(
            select(ReplicationPolicy).where(ReplicationPolicy.id == 1)
        ).scalar_one_or_none()
        return int(policy.default_factor) if policy is not None else fallback


def _select_target_nodes(
    up_nodes: list[dict[str, Any]],
    factor: int,
    exclude_nodes: set[str],
) -> list[dict[str, Any]]:
    seen_names: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for node in up_nodes:
        name = str(node.get("name", ""))
        if not name or name in exclude_nodes or name in seen_names:
            continue
        seen_names.add(name)
        candidates.append(node)
    candidates.sort(key=lambda n: (int(n.get("used_bytes", 0)), str(n.get("name", ""))))
    return candidates[:factor]


def _serialize_task(task: ReplicationTask) -> dict[str, Any]:
    created = task.created_at
    updated = task.updated_at
    if created and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if updated and updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return {
        "id": task.id,
        "chunk_id": task.chunk_id,
        "source_node": task.source_node,
        "target_node": task.target_node,
        "replace_node": task.replace_node,
        "status": task.status,
        "attempts": int(task.attempts),
        "last_error": task.last_error,
        "created_at": created.isoformat() if created else None,
        "updated_at": updated.isoformat() if updated else None,
    }


def _enqueue_task_idempotent(
    db: Any,
    *,
    chunk_id: str,
    source_node: str,
    target_node: str,
    replace_node: str | None,
    expected_hash: str | None,
) -> ReplicationTask | None:
    existing = db.execute(
        select(ReplicationTask).where(
            ReplicationTask.chunk_id == chunk_id,
            ReplicationTask.target_node == target_node,
            ReplicationTask.status.in_(("PENDING", "IN_PROGRESS")),
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None
    now = datetime.now(UTC)
    task = ReplicationTask(
        chunk_id=chunk_id,
        source_node=source_node,
        target_node=target_node,
        replace_node=replace_node,
        expected_hash=expected_hash,
        status="PENDING",
        attempts=0,
        created_at=now,
        updated_at=now,
    )
    db.add(task)
    db.flush()
    return task


def reclaim_stale_tasks(
    *,
    engine: Any,
    session_factory: Any,
    cfg: Settings,
    logger: Any,
    now: datetime | None = None,
) -> dict[str, int]:
    """Reset IN_PROGRESS tasks older than task_in_progress_timeout_seconds (or fail if maxed)."""
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=cfg.task_in_progress_timeout_seconds)
    counts = {"reclaimed": 0, "failed": 0}

    with session_factory() as db:
        stmt = select(ReplicationTask).where(
            ReplicationTask.status == "IN_PROGRESS",
            ReplicationTask.updated_at < cutoff,
        )
        if engine.dialect.name != "sqlite":
            stmt = stmt.with_for_update(skip_locked=True)
        stale_tasks = list(db.execute(stmt).scalars().all())
        for task in stale_tasks:
            task.updated_at = current
            if int(task.attempts) >= cfg.task_max_attempts:
                task.status = "FAILED"
                task.last_error = "Task timed out while IN_PROGRESS (max attempts reached)."
                counts["failed"] += 1
                logger.error(
                    "Stuck replication task exceeded max attempts; marked FAILED",
                    extra={
                        "event": "replication_task_timeout_failed",
                        "details": {"task_id": task.id, "attempts": int(task.attempts)},
                    },
                )
            else:
                task.status = "PENDING"
                task.last_error = "Reclaimed after IN_PROGRESS timeout."
                counts["reclaimed"] += 1
                logger.warning(
                    "Reclaimed stuck IN_PROGRESS replication task",
                    extra={
                        "event": "replication_task_reclaimed",
                        "details": {"task_id": task.id, "attempts": int(task.attempts)},
                    },
                )
        db.commit()
    return counts


def process_pending_tasks(
    *,
    engine: Any,
    session_factory: Any,
    cfg: Settings,
    up_nodes_provider: Callable[[], list[dict[str, Any]]],
    get_object_fn: Callable[[str, str], bytes | None],
    put_object_fn: Callable[[str, str, bytes, str], bool],
    update_replicas_fn: Callable[[int, list[str], list[str]], bool],
    logger: Any,
    limit: int = 20,
) -> dict[str, int]:
    """Reclaim stale tasks, then claim pending tasks safely (SKIP LOCKED) and execute them."""
    reclaim_counts = reclaim_stale_tasks(
        engine=engine,
        session_factory=session_factory,
        cfg=cfg,
        logger=logger,
    )
    stats = {
        "reclaimed": reclaim_counts["reclaimed"],
        "processed": 0,
        "completed": 0,
        "retried": 0,
        "failed": reclaim_counts["failed"],
    }

    claimed: list[dict[str, Any]] = []
    with session_factory() as db:
        stmt = (
            select(ReplicationTask)
            .where(ReplicationTask.status == "PENDING")
            .order_by(ReplicationTask.id.asc())
            .limit(limit)
        )
        if engine.dialect.name != "sqlite":
            stmt = stmt.with_for_update(skip_locked=True)
        tasks = list(db.execute(stmt).scalars().all())
        now = datetime.now(UTC)
        for task in tasks:
            task.status = "IN_PROGRESS"
            task.attempts = int(task.attempts) + 1
            task.updated_at = now
            claimed.append(
                {
                    "id": task.id,
                    "chunk_id": task.chunk_id,
                    "source_node": task.source_node,
                    "target_node": task.target_node,
                    "replace_node": task.replace_node,
                    "expected_hash": task.expected_hash,
                    "attempts": int(task.attempts),
                }
            )
        db.commit()

    if not claimed:
        return stats

    try:
        up_list = up_nodes_provider()
        up_map = {str(n["name"]): str(n["base_url"]).rstrip("/") for n in up_list}
    except Exception as exc:
        with session_factory() as db:
            for item in claimed:
                t = db.execute(
                    select(ReplicationTask).where(ReplicationTask.id == item["id"])
                ).scalar_one_or_none()
                if t is None:
                    continue
                t.last_error = str(exc)
                t.updated_at = datetime.now(UTC)
                if item["attempts"] >= cfg.task_max_attempts:
                    t.status = "FAILED"
                    stats["failed"] += 1
                else:
                    t.status = "PENDING"
                    stats["retried"] += 1
                stats["processed"] += 1
            db.commit()
        return stats

    for item in claimed:
        stats["processed"] += 1
        err_msg: str | None = None
        object_key = _chunk_object_key(item["chunk_id"])
        source_url = up_map.get(item["source_node"])
        target_url = up_map.get(item["target_node"])

        if not source_url:
            err_msg = f"Source node '{item['source_node']}' is not UP."
        elif not target_url:
            err_msg = f"Target node '{item['target_node']}' is not UP."
        else:
            data = get_object_fn(source_url, object_key)
            if data is None:
                err_msg = f"Failed to read {object_key} from {item['source_node']}."
            else:
                digest = _sha256_hex(data)
                if item["expected_hash"] and digest != item["expected_hash"]:
                    err_msg = (
                        f"Hash mismatch reading {object_key} from {item['source_node']}: "
                        f"expected {item['expected_hash']}, got {digest}."
                    )
                else:
                    ok = put_object_fn(target_url, object_key, data, digest)
                    if not ok:
                        err_msg = f"Failed to write {object_key} to {item['target_node']}."
                    else:
                        remove_nodes = [item["replace_node"]] if item["replace_node"] else []
                        updated = update_replicas_fn(
                            _numeric_chunk_id(item["chunk_id"]),
                            [item["target_node"]],
                            remove_nodes,
                        )
                        if not updated:
                            err_msg = "Copied chunk but failed to update Metadata replica list."

        with session_factory() as db:
            t = db.execute(
                select(ReplicationTask).where(ReplicationTask.id == item["id"])
            ).scalar_one_or_none()
            if t is None:
                continue
            t.updated_at = datetime.now(UTC)
            if err_msg is None:
                t.status = "COMPLETED"
                t.last_error = None
                stats["completed"] += 1
                logger.info(
                    "Replication task completed",
                    extra={
                        "event": "replication_task_completed",
                        "details": {
                            "task_id": t.id,
                            "chunk_id": t.chunk_id,
                            "source": t.source_node,
                            "target": t.target_node,
                        },
                    },
                )
            else:
                t.last_error = err_msg
                if item["attempts"] >= cfg.task_max_attempts:
                    t.status = "FAILED"
                    stats["failed"] += 1
                else:
                    t.status = "PENDING"
                    stats["retried"] += 1
                logger.warning(
                    "Replication task failed",
                    extra={
                        "event": "replication_task_failed",
                        "details": {
                            "task_id": t.id,
                            "chunk_id": t.chunk_id,
                            "attempt": item["attempts"],
                            "error": err_msg,
                        },
                    },
                )
            db.commit()

    return stats


def create_app(
    settings: Settings | None = None,
    *,
    fetch_up_nodes_fn: Callable[[], list[dict[str, Any]]] | None = None,
    get_node_chunks_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    get_all_chunks_fn: Callable[[], list[dict[str, Any]]] | None = None,
    update_replicas_fn: Callable[[int, list[str], list[str]], bool] | None = None,
    get_object_fn: Callable[[str, str], bytes | None] | None = None,
    put_object_fn: Callable[[str, str, bytes, str], bool] | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    engine = create_db_engine(cfg.database_url)
    session_factory = make_session_factory(engine)

    up_nodes_provider = fetch_up_nodes_fn or (lambda: _fetch_up_nodes(cfg))
    node_chunks_provider = get_node_chunks_fn or (lambda nid: _default_get_node_chunks(cfg, nid))
    all_chunks_provider = get_all_chunks_fn or (lambda: _default_get_all_chunks(cfg))
    replicas_updater = update_replicas_fn or (
        lambda cid, add, rem: _default_update_chunk_replicas(cfg, cid, add, rem)
    )
    obj_getter = get_object_fn or (lambda url, key: _default_get_object(cfg, url, key))
    obj_putter = put_object_fn or (lambda url, key, d, h: _default_put_object(cfg, url, key, d, h))

    app = create_service_app(
        service_name=cfg.service_name,
        version=cfg.version,
        log_level=cfg.log_level,
        readiness_checks={"database": lambda: check_db_health(engine)},
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory

    def _custom_metrics() -> list[str]:
        counts = {"PENDING": 0, "IN_PROGRESS": 0, "COMPLETED": 0, "FAILED": 0}
        try:
            with session_factory() as db:
                rows = db.execute(
                    select(ReplicationTask.status, func.count()).group_by(ReplicationTask.status)
                ).all()
                for st, cnt in rows:
                    counts[str(st)] = int(cnt)
        except Exception:
            pass
        lines = [
            "# HELP replication_tasks_total Number of replication tasks by status.",
            "# TYPE replication_tasks_total gauge",
        ]
        for st, cnt in counts.items():
            lines.append(
                f'replication_tasks_total{{service="{cfg.service_name}",status="{st}"}} {cnt}'
            )
        return lines

    app.state.metrics.add_provider(_custom_metrics)

    def _run_worker_once() -> dict[str, int]:
        return process_pending_tasks(
            engine=engine,
            session_factory=session_factory,
            cfg=cfg,
            up_nodes_provider=up_nodes_provider,
            get_object_fn=obj_getter,
            put_object_fn=obj_putter,
            update_replicas_fn=replicas_updater,
            logger=app.state.logger,
        )

    app.state.run_worker_once = _run_worker_once

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.internal_service_token or not cfg.internal_service_token.strip():
            raise RuntimeError("INTERNAL_SERVICE_TOKEN must be set and non-empty.")
        init_db(engine, default_factor=cfg.default_replication_factor)
        stop_event = asyncio.Event()
        worker_task: asyncio.Task[None] | None = None

        async def _worker_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.to_thread(_run_worker_once)
                except Exception:
                    app.state.logger.exception("Error in replication worker loop")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=cfg.worker_interval_seconds)
                except TimeoutError:
                    pass

        if cfg.enable_background_worker:
            worker_task = asyncio.create_task(_worker_loop())
        try:
            yield
        finally:
            stop_event.set()
            if worker_task is not None:
                try:
                    await asyncio.wait_for(worker_task, timeout=2.0)
                except TimeoutError:
                    worker_task.cancel()
            engine.dispose()

    app.router.lifespan_context = lifespan

    @app.post("/replication/plan", tags=["replication"])
    def plan_replication(
        payload: PlanRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        factor = payload.factor or _get_default_factor(
            session_factory, cfg.default_replication_factor
        )
        up_nodes = up_nodes_provider()
        chosen = _select_target_nodes(
            up_nodes=up_nodes,
            factor=factor,
            exclude_nodes={n.strip() for n in payload.exclude_nodes if n.strip()},
        )
        if len(chosen) < factor:
            raise AppError(
                "INSUFFICIENT_STORAGE_NODES",
                f"Need {factor} distinct UP storage nodes, found {len(chosen)}.",
                status_code=503,
                details={"required": factor, "available": len(chosen)},
            )
        target_nodes = [str(n["name"]) for n in chosen]
        target_urls = {str(n["name"]): str(n["base_url"]) for n in chosen}
        return success_response(
            cfg.service_name,
            {
                "chunk_id": payload.chunk_id,
                "target_nodes": target_nodes,
                "target_urls": target_urls,
            },
            get_request_id(request),
            status_code=200,
        )

    @app.post("/replication/node-down", tags=["replication"])
    def handle_node_down(
        payload: NodeDownRequest,
        request: Request,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        dead_node = payload.node_id.strip()
        factor = _get_default_factor(session_factory, cfg.default_replication_factor)
        affected = node_chunks_provider(dead_node)
        up_nodes = [n for n in up_nodes_provider() if str(n.get("name")) != dead_node]
        up_names = {str(n["name"]) for n in up_nodes}

        # Track virtual load additions so recovery distributes evenly across surviving nodes.
        virtual_load = {str(n["name"]): int(n.get("used_bytes", 0)) for n in up_nodes}
        created_ids: list[int] = []
        skipped = 0
        unrecoverable: list[str] = []

        with session_factory() as db:
            for chunk in affected:
                cid = str(chunk["chunk_id"])
                replicas = [str(r) for r in chunk.get("replicas", [])]
                surviving = [r for r in replicas if r != dead_node and r in up_names]
                if not surviving:
                    unrecoverable.append(cid)
                    continue
                if len(surviving) >= factor:
                    # Already has enough healthy replicas; just drop dead node reference.
                    replicas_updater(_numeric_chunk_id(cid), [], [dead_node])
                    skipped += 1
                    continue

                needed = factor - len(surviving)
                excluded = set(surviving) | {dead_node}
                candidates = [n for n in up_nodes if str(n["name"]) not in excluded]
                candidates.sort(key=lambda n: (virtual_load[str(n["name"])], str(n["name"])))
                if not candidates:
                    unrecoverable.append(cid)
                    continue

                for idx, target in enumerate(candidates[:needed]):
                    target_name = str(target["name"])
                    replace_name = dead_node if idx == 0 else None
                    task = _enqueue_task_idempotent(
                        db,
                        chunk_id=cid,
                        source_node=surviving[0],
                        target_node=target_name,
                        replace_node=replace_name,
                        expected_hash=chunk.get("hash"),
                    )
                    if task is not None:
                        created_ids.append(int(task.id))
                        virtual_load[target_name] += int(chunk.get("size", 0))
                    else:
                        skipped += 1
            db.commit()

        return success_response(
            cfg.service_name,
            {
                "node_id": dead_node,
                "affected_chunks": len(affected),
                "tasks_created": len(created_ids),
                "task_ids": created_ids,
                "skipped": skipped,
                "unrecoverable": unrecoverable,
            },
            get_request_id(request),
            status_code=200,
        )

    @app.get("/replication/tasks", tags=["replication"])
    def list_tasks(
        request: Request,
        status: str | None = Query(default=None),
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        stmt = select(ReplicationTask).order_by(ReplicationTask.id.desc()).limit(200)
        if status is not None:
            normalized = status.strip().upper()
            if normalized not in ("PENDING", "IN_PROGRESS", "COMPLETED", "FAILED"):
                raise AppError("INVALID_STATUS", "Invalid task status filter.", status_code=422)
            stmt = stmt.where(ReplicationTask.status == normalized)

        with session_factory() as db:
            tasks = [_serialize_task(t) for t in db.execute(stmt).scalars().all()]

        return success_response(
            cfg.service_name,
            {"tasks": tasks, "count": len(tasks)},
            get_request_id(request),
            status_code=200,
        )

    @app.post("/integrity/check", tags=["replication"])
    def integrity_check(
        request: Request,
        payload: IntegrityCheckRequest | None = None,
        x_service_token: str | None = Header(default=None),
    ):
        _require_service_token(cfg, x_service_token)
        auto_repair = payload.auto_repair if payload is not None else True
        factor = _get_default_factor(session_factory, cfg.default_replication_factor)
        chunks = all_chunks_provider()
        up_nodes = up_nodes_provider()
        up_map = {str(n["name"]): str(n["base_url"]).rstrip("/") for n in up_nodes}

        healthy_chunks = 0
        under_replicated = 0
        corrupt_replicas = 0
        missing_replicas = 0
        repair_tasks_created = 0
        issues: list[dict[str, Any]] = []

        with session_factory() as db:
            for chunk in chunks:
                cid = str(chunk["chunk_id"])
                key = _chunk_object_key(cid)
                expected_hash = str(chunk.get("hash", ""))
                replicas = [str(r) for r in chunk.get("replicas", [])]
                good_nodes: list[str] = []
                bad_nodes: list[str] = []

                for node_name in replicas:
                    base_url = up_map.get(node_name)
                    if not base_url:
                        missing_replicas += 1
                        bad_nodes.append(node_name)
                        continue
                    data = obj_getter(base_url, key)
                    if data is None:
                        missing_replicas += 1
                        bad_nodes.append(node_name)
                    elif _sha256_hex(data) != expected_hash:
                        corrupt_replicas += 1
                        bad_nodes.append(node_name)
                    else:
                        good_nodes.append(node_name)

                if len(good_nodes) >= factor:
                    healthy_chunks += 1
                    continue

                under_replicated += 1
                issues.append(
                    {
                        "chunk_id": cid,
                        "expected_replicas": factor,
                        "healthy_nodes": good_nodes,
                        "unhealthy_nodes": bad_nodes,
                    }
                )
                if auto_repair and good_nodes:
                    candidates = _select_target_nodes(
                        up_nodes=up_nodes,
                        factor=factor - len(good_nodes),
                        exclude_nodes=set(good_nodes) | set(bad_nodes),
                    )
                    for idx, target in enumerate(candidates):
                        replace_node = bad_nodes[idx] if idx < len(bad_nodes) else None
                        task = _enqueue_task_idempotent(
                            db,
                            chunk_id=cid,
                            source_node=good_nodes[0],
                            target_node=str(target["name"]),
                            replace_node=replace_node,
                            expected_hash=expected_hash,
                        )
                        if task is not None:
                            repair_tasks_created += 1
            db.commit()

        return success_response(
            cfg.service_name,
            {
                "checked_chunks": len(chunks),
                "healthy_chunks": healthy_chunks,
                "under_replicated_chunks": under_replicated,
                "corrupt_replicas": corrupt_replicas,
                "missing_replicas": missing_replicas,
                "repair_tasks_created": repair_tasks_created,
                "issues": issues,
            },
            get_request_id(request),
            status_code=200,
        )

    return app


app = create_app()
