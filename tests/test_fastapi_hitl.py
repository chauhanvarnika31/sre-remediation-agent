import pytest
from httpx import AsyncClient, ASGITransport
from app.graph import build_remediation_graph
from app.schemas import PlannerDecision
from app.main import app
from uuid import uuid4
from unittest.mock import AsyncMock, MagicMock
from langgraph.checkpoint.memory import MemorySaver

def make_mock_llm(decision: PlannerDecision) -> MagicMock:
    mock_llm = MagicMock()
    mock_llm.chat.completions.create = AsyncMock(side_effect = decision)
    return mock_llm

@pytest.fixture
def make_test_client():
    def _create(decisions: list[PlannerDecision]) -> AsyncClient:
        fake_llm = make_mock_llm(decisions)
        app.state.graph = build_remediation_graph(fake_llm, MemorySaver())
        return AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        )

    return _create

@pytest.mark.asyncio
async def test_hitl_approval_and_replay_guard(make_test_client):
    thread_id = f"inc-approve-{uuid4().hex[:8]}"
    decisions = [
        PlannerDecision(
            thoughts="Search runbooks for ERR_PG_53300.",
            action="search_docs",
            search_query="ERR_PG_53300",
        ),
        PlannerDecision(
            thoughts="Runbook prescribes restarting pgbouncer-prod.",
            action="propose_remediation",
            target_deployment="pgbouncer-prod",
            justification="Reset pooled connections",
        ),
    ]

    async with make_test_client(decisions) as client:
        # 1. Start triage -> 202 Accepted & paused at approval_gate_node
        triage_resp = await client.post(
            "/incidents/triage",
            json={
                "incident_description": "Payments API failing with ERR_PG_53300.",
                "thread_id": thread_id,
            },
        )
        assert triage_resp.status_code == 202
        body = triage_resp.json()
        assert body["status"] == "AWAITING_APPROVAL"
        assert body["interrupt_payload"]["target"] == "pgbouncer-prod"

        # 2. Verify paused state
        state_resp = await client.get(f"/incidents/threads/{thread_id}")
        assert state_resp.status_code == 200
        assert "approval_gate_node" in state_resp.json()["next_nodes"]

        # 3. Approve -> 200 OK & executed
        approve_resp = await client.post(
            f"/incidents/threads/{thread_id}/approve",
            json={"approved": True, "reviewer": "pytest-sre", "comment": "Looks good"},
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["status"] == "COMPLETED"
        assert "EXECUTED_WITH_APPROVAL" in approve_resp.json()["final_answer"]

        # 4. Replay -> 409 Conflict
        replay_resp = await client.post(
            f"/incidents/threads/{thread_id}/approve",
            json={"approved": True, "reviewer": "pytest-sre"},
        )
        assert replay_resp.status_code == 409

        # 5. Unknown thread -> 404 Not Found
        missing_resp = await client.post(
            "/incidents/threads/does-not-exist/approve",
            json={"approved": True, "reviewer": "pytest-sre"},
        )
        assert missing_resp.status_code == 404


@pytest.mark.asyncio
async def test_hitl_rejection_path(make_test_client):
    thread_id = f"inc-reject-{uuid4().hex[:8]}"
    decisions = [
        PlannerDecision(
            thoughts="Search runbooks for ERR_PG_53300.",
            action="search_docs",
            search_query="ERR_PG_53300",
        ),
        PlannerDecision(
            thoughts="Propose pgbouncer-prod restart.",
            action="propose_remediation",
            target_deployment="pgbouncer-prod",
            justification="Reset pooled connections",
        ),
    ]

    async with make_test_client(decisions) as client:
        triage_resp = await client.post(
            "/incidents/triage",
            json={
                "incident_description": "Payments API failing with ERR_PG_53300.",
                "thread_id": thread_id,
            },
        )
        assert triage_resp.status_code == 202

        reject_resp = await client.post(
            f"/incidents/threads/{thread_id}/approve",
            json={
                "approved": False,
                "reviewer": "pytest-sre",
                "comment": "Spike already subsiding",
            },
        )
        assert reject_resp.status_code == 200
        body = reject_resp.json()
        assert body["status"] == "COMPLETED"
        assert "ABORTED_BY_OPERATOR" in body["final_answer"]
        assert "pgbouncer-prod" in body["final_answer"]


@pytest.mark.asyncio
async def test_guardrail_blocks_disallowed_target(make_test_client):
    thread_id = f"inc-guard-{uuid4().hex[:8]}"
    decisions = [
        PlannerDecision(
            thoughts="Propose restarting a database pod directly.",
            action="propose_remediation",
            target_deployment="postgres-primary-prod",  # Not in ALLOWED_TARGETS
            justification="Attempt unauthorized restart",
        ),
    ]

    async with make_test_client(decisions) as client:
        triage_resp = await client.post(
            "/incidents/triage",
            json={
                "incident_description": "Database is slow.",
                "thread_id": thread_id,
            },
        )
        # Should NOT pause at HITL gate; must finish immediately with 200 OK
        assert triage_resp.status_code == 200
        body = triage_resp.json()
        assert body["status"] == "COMPLETED"
        assert "GUARDRAIL_BLOCKED" in body["final_answer"]
        assert "postgres-primary-prod" in body["final_answer"]