import os
import instructor
from openai import AsyncOpenAI
from uuid import uuid4
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, status, HTTPException
import logfire
from psycopg_pool import AsyncConnectionPool
from langgraph.types import Command
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from app.graph import build_remediation_graph
from app.schemas import TriageRequest, IncidentResponse, HumanResponse, GraphState

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/remediation_agent")
@asynccontextmanager
async def lifespan(app: FastAPI):
    llama_model = AsyncOpenAI(base_url = "http://localhost:11434/v1", api_key = 'ollama')
    logfire.instrument_openai(llama_model)
    llm = instructor.from_openai(llama_model, mode = instructor.Mode.JSON)
    pool = AsyncConnectionPool(
        conninfo = DATABASE_URL,
        max_size = 10,
        kwargs = {"autocommit": True, "prepare_threshold": 0},
        open = False
    )
    await pool.open()
    try:
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()
        app.state.graph = build_remediation_graph(llm, checkpointer)
        app.state.db_pool = pool
        yield
    finally:
        await llama_model.close()
        await pool.close()

app = FastAPI(title = "SRE Remediation Agent API", lifespan = lifespan)

logfire.configure(service_name = "sre-remediation-agent", send_to_logfire='if-token-present')
logfire.instrument_fastapi(app)
logfire.instrument_pydantic()


@app.post("/incidents/triage", response_model = IncidentResponse)
async def start_incident_triage(payload: TriageRequest, request : Request, response: Response):
    thread_id = payload.thread_id or f"inc-{uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}
    graph = request.app.state.graph
    with logfire.span("triage_request", thread_id = thread_id):
        result = await graph.ainvoke(
            GraphState(incident_description = payload.incident_description), config = config
        )

    if '__interrupt__' in result:
        response.status_code = status.HTTP_202_ACCEPTED
        return IncidentResponse(
            thread_id = thread_id,
            status = 'AWAITING_APPROVAL',
            interrupt_payload = result['__interrupt__'][0].value
        )
    
    response.status_code = status.HTTP_200_OK
    return IncidentResponse(
        thread_id = thread_id,
        status = 'COMPLETED',
        final_answer = result.get('final_answer')
    )

@app.post("/incidents/threads/{thread_id}/approve", response_model = IncidentResponse)
async def approve_incident(thread_id: str, request: Request, decision: HumanResponse):
    config = {"configurable": {"thread_id": thread_id}}
    graph = request.app.state.graph

    snapshot = await graph.aget_state(config)
    if not snapshot.values:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Incident thread '{thread_id}' not found.",
        )
    if 'approval_gate_node' not in snapshot.next:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Thread '{thread_id}' is not awaiting approval "
                f"(next nodes: {snapshot.next})."
            )
        )
    with logfire.span("approve_request", thread_id = thread_id):
        result = await graph.ainvoke(
            Command(resume = decision.model_dump()), config=config
        )
    return IncidentResponse(
        thread_id=thread_id,
        status="COMPLETED",
        final_answer=result.get("final_answer"),
    )

@app.get("/incidents/threads/{thread_id}")
async def get_incident_state(thread_id: str, request: Request):
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = await request.app.state.graph.aget_state(config)
    if not snapshot.values:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Incident thread '{thread_id}' not found.",
        )
    return {
        "thread_id": thread_id,
        "next_nodes": snapshot.next,
        "step_count": snapshot.values.get("step_count"),
        "final_answer": snapshot.values.get("final_answer")
    }  
    