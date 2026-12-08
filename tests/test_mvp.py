import os
import pytest
from fastapi.testclient import TestClient
from fakeredis.aioredis import FakeRedis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.main import create_app
from app.models import Base


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        redis_url="redis://localhost",
        github_webhook_secret="test-secret",
        approval_token="test-approval",
    )
    redis = FakeRedis(decode_responses=True)
    application = create_app(app_settings=settings, session_factory=factory, redis_client=redis, create_schema=False)

    @pytest.fixture(autouse=True)
    async def schema():
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    with TestClient(application) as test_client:
        yield test_client
    import asyncio
    asyncio.run(test_engine.dispose())


def test_health_and_execution_idempotency(client):
    assert client.get("/health/live").json() == {"status": "alive"}
    body = {"repository": "owner/repo", "branch": "main", "commit_sha": "abcdef123456"}
    first = client.post("/executions", json=body, headers={"Idempotency-Key": "request-1"})
    second = client.post("/executions", json=body, headers={"Idempotency-Key": "request-1"})
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    assert second.json()["idempotent_replay"] is True


def test_webhook_signature_timestamp_replay_and_idempotency(client):
    import hashlib
    import hmac
    import json
    import time

    payload = json.dumps({"repository": {"full_name": "owner/repo"}, "ref": "refs/heads/main", "after": "abcdef123456"}).encode()
    signature = "sha256=" + hmac.new(b"test-secret", payload, hashlib.sha256).hexdigest()
    headers = {
        "X-Hub-Signature-256": signature,
        "X-Joker-Timestamp": str(int(time.time())),
        "X-GitHub-Delivery": "delivery-123",
        "Content-Type": "application/json",
    }
    first = client.post("/webhooks/github", content=payload, headers=headers)
    duplicate = client.post("/webhooks/github", content=payload, headers=headers)
    assert first.status_code == 202
    assert duplicate.status_code == 202
    assert first.json()["id"] == duplicate.json()["id"]
    assert duplicate.json()["idempotent_replay"] is True
    headers["X-GitHub-Delivery"] = "delivery-456"
    headers["X-Joker-Timestamp"] = str(int(time.time()) - 1000)
    assert client.post("/webhooks/github", content=payload, headers=headers).status_code == 401


def test_invalid_signature_rejected(client):
    response = client.post("/webhooks/github", content=b"{}", headers={
        "X-Hub-Signature-256": "sha256=" + "0" * 64,
        "X-Joker-Timestamp": "1",
        "X-GitHub-Delivery": "delivery",
    })
    assert response.status_code == 401


def test_deployment_requires_success_and_approval_is_audited(client):
    import asyncio
    from sqlalchemy import select
    from app.models import AuditEvent, Execution

    created = client.post("/executions", json={"repository": "owner/repo", "branch": "main", "commit_sha": "abcdef123456"}).json()
    assert client.post(f"/executions/{created['id']}/deployments", json={"environment": "production"}).status_code == 409

    async def mark_succeeded():
        async with client.app.state.session_factory() as session:
            execution = await session.get(Execution, created["id"])
            execution.status = "succeeded"
            await session.commit()
    asyncio.run(mark_succeeded())

    deployment = client.post(f"/executions/{created['id']}/deployments", json={"environment": "production"})
    assert deployment.status_code == 202
    deployment_id = deployment.json()["id"]
    assert client.post(f"/deployments/{deployment_id}/approval", json={"decision": "approve"}).status_code == 503
    response = client.post(f"/deployments/{deployment_id}/approval", json={"decision": "approve"}, headers={"X-Approval-Token": "test-approval"})
    assert response.status_code == 200
    assert response.json()["status"] == "approved"

    async def audit_count():
        async with client.app.state.session_factory() as session:
            return len((await session.scalars(select(AuditEvent))).all())
    assert asyncio.run(audit_count()) >= 3
