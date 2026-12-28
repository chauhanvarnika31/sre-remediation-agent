from typing import Literal
from app.schemas import GraphState, PlannerDecision, HumanResponse, RemediationProposal
from langgraph.graph import START, END, StateGraph
from langgraph.types import interrupt
import logfire

RUNBOOKS = {
    "pgbouncer_saturation": (
        "When PostgreSQL throws ERR_PG_53300 (too_many_connections), bounce the "
        "deployment 'pgbouncer-prod' in namespace 'payments' to reset pooled connections."
    ),
}
ALLOWED_TARGETS = {"pgbouncer-prod", "checkout-worker"}

def build_remediation_graph(llm, checkpointer):
    async def planner_node(state: GraphState) -> dict:
        next_step = state.step_count+1
        
        if next_step > state.max_step:
            return {
                "step_count": next_step,
                "next_action": "finish",
                "final_answer": "HALTED_BUDGET: executed max_steps"
            }
        
        history = "\n".join(state.observations) if state.observations else "None (First Step)"
        with logfire.span("planner_node", step = next_step, max_steps = state.max_step):
            decision : PlannerDecision = await llm.chat.completions.create(
            response_model = PlannerDecision,
            model="llama3.2",
            temperature=0.0,
            max_retries=3,
            messages=[
                {
                    "role":"system",
                    "content":(
                        "You are an SRE incident responder. Search runbooks first. "
                        "If a runbook prescribes bouncing/restarting a deployment, choose 'propose_remediation'."
                    )
                },
                {
                    "role": "user",
                    "content": (
                        f"Incident: {state.incident_description}\n"
                        f"Observations: {history}\n"
                        "RULES:\n"
                        "- Empty observations -> choose 'search_docs'\n"
                        "- MATCHING_RUNBOOK_FOUND -> choose 'propose_remediation' with target_deployment.\n"
                        "- Otherwise -> choose 'finish'."
                    )
                }
            ]
        )
            logfire.info("planner_decision", action = decision.action)
        
            if decision.action == 'search_docs':
                return {
                    "step_count": next_step,
                    "next_action": "search_docs",
                    "pending_query": decision.search_query or ""
                }
            if decision.action == 'finish':
                return {
                    "step_count": next_step,
                    "next_action": 'finish',
                    "final_answer": decision.final_output or ""
                }
            if decision.action == "propose_remediation":
                target = decision.target_deployment or ""
                if target not in ALLOWED_TARGETS:
                    return {
                        "step_count": next_step,
                        "next_action": 'finish',
                        "final_answer": f"GUARDRAIL_BLOCKED: Target {target} is not in ALLOW LIST."
                    }
                return {
                    "step_count": next_step,
                    "next_action": 'propose_remediation',
                    "proposed_remediation": RemediationProposal(
                        target_deployment = target,
                        justification =  decision.justification or "Runbook remediation"
                    )
                }

    def search_node(state: GraphState) -> dict:
        query = (state.pending_query or "").strip().lower()
        with logfire.span("search_node", query = query):
            cleaned = "".join(ch if ch.isalnum() or ch == '_' else " " for ch in query)
            q_words = {w for w in cleaned.split() if len(w) >= 3}
            matches = [f"[{doc_id}]: {text}"
                    for doc_id, text in RUNBOOKS.items() if any(word in text.lower() for word in q_words)]
            
            logfire.info("search_result", match_count = len(matches))
            obs = ("MATCHING_RUNBOOK_FOUND (Do NOT search again — propose remediation now):\n"
                + "\n".join(matches)
                if matches
                else f"NO_RESULTS_FOUND for '{query}'.")
            
        return {"tried_queries":[query], "observations": [obs]}
    
    def approval_gate_node(state: GraphState) -> dict:
        proposal = state.proposed_remediation
        assert proposal is not None

        with logfire.span("approval_gate_node", target = proposal.target_deployment):
            raw_decision = interrupt({
                "warning": "MUTATING_PROD_ACTION_REQUIRES_APPROVAL",
                "operation": proposal.operation,
                "name_space": proposal.name_space,
                "target": proposal.target_deployment,
                "justification": proposal.justification
            })

            validated = HumanResponse.model_validate(raw_decision)
            logfire.info("Human decision received", reviewer = validated.reviewer, approved = validated.approved)
            return {"human_response": validated}
    
    def execute_remediation_node(state: GraphState) -> dict:
        decision = state.human_response
        proposal = state.proposed_remediation
        assert decision is not None and proposal is not None

        with logfire.span("execute_remediation_node",target=proposal.target_deployment,approved=decision.approved,reviewer=decision.reviewer):
            if not decision.approved:
                return {
                    "final_answer": (
                        f"ABORTED_BY_OPERATOR: {decision.reviewer}\n"
                        f"Rejected {proposal.operation}' on '{proposal.target_deployment}"
                    )
                }
            cmd = f"kubectl rollout restart deployment/{proposal.target_deployment} -n {proposal.name_space}"
            return {
                "final_answer": f"EXECUTED_WITH_APPROVAL from {decision.reviewer}. Ran: {cmd}"
            }
    
    def route_after_planner(state: GraphState) -> Literal['search_node', 'approval_gate_node', '__end__']:
        if state.next_action == 'search_docs':
            return 'search_node'
        if state.next_action == 'propose_remediation':
            return 'approval_gate_node'
        return END
    
    builder = StateGraph(GraphState)
    builder.add_node('planner_node', planner_node)
    builder.add_node('search_node', search_node)
    builder.add_node('approval_gate_node', approval_gate_node)
    builder.add_node('execute_remediation_node', execute_remediation_node)

    builder.add_edge(START, 'planner_node')
    builder.add_conditional_edges('planner_node', route_after_planner)
    builder.add_edge("search_node", 'planner_node')
    builder.add_edge('approval_gate_node', 'execute_remediation_node')
    builder.add_edge('execute_remediation_node', END)

    return builder.compile(checkpointer = checkpointer)