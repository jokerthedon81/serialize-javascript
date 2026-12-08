import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, settings
from app.database import SessionLocal, engine
from app.models import AuditEvent, Base, Deployment, Execution
from app.security import payload_digest, verify_github_signature, verify_timestamp


class ExecutionInput(BaseModel):
    repository: str = Field(min_length=1, max_length=255)
    branch: str = Field(min_length=1, max_length=255)
    commit_sha: str = Field(min_length=7, max_length=64, pattern=r"^[0-9a-fA-F]+$")


class DeploymentInput(BaseModel):
    environment: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class ApprovalInput(BaseModel):
    decision: str = Field(pattern=r"^(approve|reject)$")
    reason: str = Field(default="", max_length=1000)


def _execution_response(item: Execution) -> dict[str, Any]:
    return {
        "id": item.id,
        "repository": item.repository,
        "branch": item.branch,
        "commit_sha": item.commit_sha,
        "status": item.status,
        "created_at": item.created_at,
    }


def _audit(session: AsyncSession, action: str, subject_id: str, actor: str, details: dict[str, Any]) -> None:
    session.add(AuditEvent(action=action, subject_id=subject_id, actor=actor, details=json.dumps(details, sort_keys=True)))


def create_app(
    *,
    app_settings: Settings | None = None,
    session_factory: async_sessionmaker | None = None,
    redis_client: Any | None = None,
    create_schema: bool = True,
) -> FastAPI:
    config = app_settings or settings
    factory = session_factory or SessionLocal

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if create_schema:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        app.state.redis = redis_client or Redis.from_url(config.redis_url, decode_responses=True)
        app.state.session_factory = factory
        yield
        if redis_client is None:
            await app.state.redis.aclose()

    app = FastAPI(title="JOKER CI/CD Engine", version="0.2.0", lifespan=lifespan)

    async def db_session(request: Request):
        async with request.app.state.session_factory() as session:
            yield session

    async def redis_dependency(request: Request):
        return request.app.state.redis

    @app.get("/health/live")
    async def live():
        return {"status": "alive"}

    @app.get("/health/ready")
    async def ready(db: AsyncSession = Depends(db_session), redis: Redis = Depends(redis_dependency)):
        try:
            await db.execute(text("SELECT 1"))
            await redis.ping()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="dependency unavailable") from exc
        return {"status": "ready"}

    async def enqueue_execution(db: AsyncSession, redis: Redis, data: ExecutionInput, delivery_id: str | None, digest: str | None, actor: str):
        if delivery_id:
            existing = await db.scalar(select(Execution).where(Execution.delivery_id == delivery_id))
            if existing:
                if existing.payload_sha256 != digest:
                    raise HTTPException(status_code=409, detail="delivery ID already used with different payload")
                return existing, False
        item = Execution(
            id=str(uuid.uuid4()), delivery_id=delivery_id, payload_sha256=digest,
            repository=data.repository, branch=data.branch, commit_sha=data.commit_sha, status="queued",
        )
        db.add(item)
        _audit(db, "execution.created", item.id, actor, {"repository": data.repository, "branch": data.branch})
        await db.commit()
        await db.refresh(item)
        try:
            await redis.rpush("joker:jobs", json.dumps({"execution_id": item.id, "type": "validate"}))
        except Exception as exc:
            item.status = "queue_error"
            _audit(db, "execution.queue_failed", item.id, "system", {"error": type(exc).__name__})
            await db.commit()
            raise HTTPException(status_code=503, detail="job queue unavailable") from exc
        return item, True

    @app.post("/executions", status_code=status.HTTP_202_ACCEPTED)
    async def create_execution(
        body: ExecutionInput,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        db: AsyncSession = Depends(db_session),
        redis: Redis = Depends(redis_dependency),
    ):
        key = idempotency_key
        if key and (len(key) > 255 or not key.isascii()):
            raise HTTPException(status_code=422, detail="invalid idempotency key")
        payload = body.model_dump_json().encode()
        item, created = await enqueue_execution(db, redis, body, key, payload_digest(payload) if key else None, "api")
        return {**_execution_response(item), "idempotent_replay": not created}

    @app.post("/webhooks/github", status_code=status.HTTP_202_ACCEPTED)
    async def github_webhook(
        request: Request,
        signature: str | None = Header(default=None, alias="X-Hub-Signature-256"),
        timestamp: str | None = Header(default=None, alias="X-Joker-Timestamp"),
        delivery_id: str | None = Header(default=None, alias="X-GitHub-Delivery"),
        db: AsyncSession = Depends(db_session),
        redis: Redis = Depends(redis_dependency),
    ):
        if not config.github_webhook_secret:
            raise HTTPException(status_code=503, detail="webhook secret is not configured")
        raw = await request.body()
        if len(raw) > config.max_webhook_bytes:
            raise HTTPException(status_code=413, detail="payload too large")
        if not verify_github_signature(config.github_webhook_secret, raw, signature):
            raise HTTPException(status_code=401, detail="invalid webhook signature")
        if not verify_timestamp(timestamp, max_age_seconds=config.webhook_max_age_seconds):
            raise HTTPException(status_code=401, detail="stale or invalid webhook timestamp")
        if not delivery_id or len(delivery_id) > 255:
            raise HTTPException(status_code=400, detail="missing or invalid delivery ID")
        digest = payload_digest(raw)
        existing = await db.scalar(select(Execution).where(Execution.delivery_id == delivery_id))
        if existing:
            if existing.payload_sha256 != digest:
                raise HTTPException(status_code=409, detail="delivery ID already used with different payload")
            return {**_execution_response(existing), "idempotent_replay": True}
        replay_key = f"joker:webhook:seen:{delivery_id}"
        accepted = await redis.set(replay_key, digest, ex=config.webhook_max_age_seconds * 2, nx=True)
        if not accepted:
            raise HTTPException(status_code=409, detail="replayed webhook delivery")
        try:
            payload = json.loads(raw)
            pr = payload.get("pull_request") or {}
            repo = payload.get("repository") or {}
            data = ExecutionInput(
                repository=repo.get("full_name", ""),
                branch=(pr.get("head") or {}).get("ref") or (payload.get("ref", "").split("refs/heads/")[-1]),
                commit_sha=(pr.get("head") or {}).get("sha") or payload.get("after", ""),
            )
        except Exception as exc:
            await redis.delete(replay_key)
            raise HTTPException(status_code=422, detail="invalid GitHub event payload") from exc
        item, _ = await enqueue_execution(db, redis, data, delivery_id, digest, "github")
        return {**_execution_response(item), "idempotent_replay": False}

    @app.get("/executions/{execution_id}")
    async def get_execution(execution_id: str, db: AsyncSession = Depends(db_session)):
        item = await db.get(Execution, execution_id)
        if not item:
            raise HTTPException(status_code=404, detail="execution not found")
        return _execution_response(item)

    @app.get("/executions/{execution_id}/tasks")
    async def get_tasks(execution_id: str, db: AsyncSession = Depends(db_session)):
        item = await db.get(Execution, execution_id)
        if not item:
            raise HTTPException(status_code=404, detail="execution not found")
        return {"execution_id": execution_id, "status": item.status, "queue": "joker:jobs"}

    @app.post("/executions/{execution_id}/deployments", status_code=status.HTTP_202_ACCEPTED)
    async def request_deployment(
        execution_id: str,
        body: DeploymentInput,
        db: AsyncSession = Depends(db_session),
    ):
        execution = await db.get(Execution, execution_id)
        if not execution:
            raise HTTPException(status_code=404, detail="execution not found")
        if execution.status != "succeeded":
            raise HTTPException(status_code=409, detail="deployment requires a succeeded execution")
        deployment = Deployment(execution_id=execution_id, environment=body.environment, status="pending_approval")
        db.add(deployment)
        await db.flush()
        _audit(db, "deployment.approval_requested", deployment.id, "api", {"environment": body.environment})
        await db.commit()
        await db.refresh(deployment)
        return {"id": deployment.id, "status": deployment.status, "environment": deployment.environment}

    @app.post("/deployments/{deployment_id}/approval")
    async def decide_deployment(
        deployment_id: str,
        body: ApprovalInput,
        x_approval_token: str | None = Header(default=None, alias="X-Approval-Token"),
        db: AsyncSession = Depends(db_session),
    ):
        if not config.approval_token or not x_approval_token:
            raise HTTPException(status_code=503, detail="approval credentials are not configured")
        import hmac
        if not hmac.compare_digest(config.approval_token, x_approval_token):
            raise HTTPException(status_code=401, detail="invalid approval credential")
        deployment = await db.get(Deployment, deployment_id)
        if not deployment:
            raise HTTPException(status_code=404, detail="deployment not found")
        if deployment.status != "pending_approval":
            raise HTTPException(status_code=409, detail="deployment already decided")
        deployment.status = "approved" if body.decision == "approve" else "rejected"
        deployment.decided_at = datetime.now(timezone.utc)
        _audit(db, f"deployment.{deployment.status}", deployment.id, "human-approver", {"reason": body.reason})
        await db.commit()
        return {"id": deployment.id, "status": deployment.status, "decided_at": deployment.decided_at}

    @app.get("/audit/{subject_id}")
    async def audit_events(subject_id: str, db: AsyncSession = Depends(db_session)):
        rows = (await db.scalars(select(AuditEvent).where(AuditEvent.subject_id == subject_id).order_by(AuditEvent.created_at))).all()
        return [{"id": row.id, "action": row.action, "actor": row.actor, "details": json.loads(row.details), "created_at": row.created_at} for row in rows]

    return app


app = create_app()
