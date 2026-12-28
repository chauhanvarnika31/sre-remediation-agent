# SRE Remediation Agent

A durable, observable, human-in-the-loop (HITL) incident remediation microservice built with **FastAPI**, **LangGraph**, **PostgreSQL**, **Ollama (`llama3.2`)**, and **OpenTelemetry / Logfire**.

Instead of blocking HTTP workers or running autonomous infrastructure mutations, it operates as a **two-phase saga**: diagnoses incidents against runbooks, pauses at a persisted checkpoint (`202 Accepted`), and executes remediation only after explicit human approval (`200 OK`).

```mermaid
flowchart LR
    A[Alert] -->|POST /triage| B[FastAPI]
    B --> C[planner_node<br/>llama3.2 + instructor]
    C -->|search_docs| D[search_node]
    D --> C
    C -->|Allowlisted| E[approval_gate_node<br/>interrupt]
    E -->|Checkpoint| PG[(PostgreSQL<br/>AsyncPostgresSaver)]
    E -->|202 Accepted| A
    A -->|POST /approve| B
    B -->|Resume + 409 Guard| PG
    PG --> F[execute_remediation_node]
    F -->|200 OK| A
    B -.->|OTel Spans| LF[Logfire]
```

## Key Engineering Highlights
* **Non-blocking HITL (`202 Accepted`):** LangGraph `interrupt()` and `Command(resume=...)` decouple diagnosis from execution so workers never wait on human approvals.
* **Crash-Recoverable State:** `AsyncPostgresSaver` + `AsyncConnectionPool` persist mid-flight incident threads across pod restarts and multi-replica deploys.
* **Guardrails & Idempotency:** Strict `ALLOWED_TARGETS` allowlist, step budget cap (`max_step`), and `snapshot.next` pre-resume validation returning `409 Conflict` on duplicate approvals (`404` on unknown threads).
* **OpenTelemetry Observability:** Full request-to-LLM tracing via Logfire correlated by `thread_id` (portable to Datadog/Tempo via OTLP).
* **CI-Safe Testing:** Mocked-LLM `pytest` + `httpx.AsyncClient` suite covering approval, rejection, guardrail blocks, and replay protection without requiring Ollama or Postgres.

## Tech Stack
`Python 3.12+` · `FastAPI` · `LangGraph` · `PostgreSQL 16` · `psycopg[pool]` · `instructor` · `Pydantic V2` · `Ollama (llama3.2)` · `Logfire (OTel)` · `pytest` · `uv`

## Quick Start
```bash
uv sync
cp .env.example .env                    # Set DATABASE_URL (optional: LOGFIRE_TOKEN)
uv run uvicorn app.main:app --port 8000 # Start API
uv run pytest -v                        # Run CI-safe unit tests
```