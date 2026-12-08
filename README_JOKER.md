# JOKER CI/CD Engine MVP

Minimalny, działający od gałęzi `feature/joker-cicd-mvp` szkielet API dla systemu CI/CD.

## Uruchomienie

```bash
cp .env.example .env
docker compose up --build
```

API będzie dostępne pod `http://localhost:8000`.

## Endpointy

- `GET /health/live`
- `GET /health/ready`
- `POST /webhooks/github`
- `POST /executions`
- `GET /executions/{id}`
- `GET /executions/{id}/tasks`

> MVP: walidacja webhooków, identyfikatory wykonania i PostgreSQL. Pełny orchestrator, Security Engine i Self-Healing zostaną dodane etapami.
