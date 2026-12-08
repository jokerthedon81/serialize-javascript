# JOKER CI/CD Engine MVP

Existing MVP implementation, extended in place (no second scaffold). It provides a FastAPI API, PostgreSQL persistence, Redis job enqueueing, authenticated GitHub webhooks, idempotency, deployment approval records, and audit events.

## Run locally

```bash
cp .env.example .env
# Set unique random values for all three secrets in .env
docker compose -f compose.yml up --build
```

API docs: `http://localhost:8000/docs`.

## Webhook contract

GitHub's standard webhook signature authenticates the raw body but does not include a timestamp. This MVP additionally requires `X-Joker-Timestamp` (Unix seconds), validates it within `WEBHOOK_MAX_AGE_SECONDS` (default 300), and requires `X-GitHub-Delivery`. Configure a trusted relay to add the timestamp header. Exact redeliveries with the same delivery ID and body are idempotent (return the existing execution without enqueueing again); reusing an ID with a different body is rejected. Redis stores short-lived replay keys and PostgreSQL has a unique delivery-ID constraint.

## API

- `GET /health/live`, `GET /health/ready`
- `POST /executions` (optional `Idempotency-Key`)
- `POST /webhooks/github`
- `GET /executions/{id}`, `GET /executions/{id}/tasks`
- `POST /executions/{id}/deployments` (only succeeded executions)
- `POST /deployments/{id}/approval` (`X-Approval-Token`, approve/reject)
- `GET /audit/{subject_id}`

Queue messages are JSON on Redis list `joker:jobs`. This MVP persists execution and approval state but does not include a build/deployment worker; queue consumers and actual deployment integrations are a follow-up. Approval is a shared-token gate and is not a substitute for SSO/RBAC or organization-level protected environments.

## Tests and security

Run `pytest -q`. GitHub Actions runs tests, Bandit, pip-audit, and Gitleaks on the feature branch and pull requests targeting main. Table creation is automatic for MVP convenience; use versioned migrations and restricted DB roles before production. Audit events are append-only through the API, but database-level immutability/WORM retention must be configured for production.
