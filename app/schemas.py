from pydantic import BaseModel, model_validator, Field
from typing import Annotated, Literal

def append_items(existing: list[str], new_list: list[str]) -> list[str]:
    return existing + new_list

# Add GraphState
class HumanResponse(BaseModel):
    approved: bool
    reviewer: str = "oncall-sre"
    comment : str | None = None

class RemediationProposal(BaseModel):
    operation : Literal['restart_deployment'] = 'restart_deployment'
    target_deployment: str
    name_space: str = "payments"
    justification: str

class GraphState(BaseModel):
    incident_description: str
    step_count : int = 0
    max_step: int = 5
    tried_queries: Annotated[list[str], append_items] = Field(default_factory = list)
    pending_query : str | None = None
    final_answer: str | None = None
    human_response : HumanResponse | None = None
    next_action : Literal['search_docs', 'propose_remediation', 'finish'] = 'search_docs'
    observations: Annotated[list[str], append_items] = Field(default_factory = list)
    proposed_remediation: RemediationProposal | None = None

class PlannerDecision(BaseModel):
    thoughts: str
    action : Literal['search_docs', 'propose_remediation', 'finish'] = 'search_docs'
    final_output: str | None = None
    justification: str | None = None
    search_query: str | None = None
    target_deployment: str | None = None

    @model_validator(mode = "after")
    def validate_actions(self) -> "PlannerDecision":
        if self.action == 'search_docs' and not (self.search_query and self.search_query.strip()):
            raise ValueError("'search_query' should be supplied when action == 'search_docs'.")
        if self.action == 'propose_remediation' and not(self.target_deployment and self.target_deployment.strip()):
            raise ValueError("'target_deployment' must be supplied when action == 'propose_remediation'.")
        return self
    
class TriageRequest(BaseModel):
    incident_description: str
    thread_id: str | None = None

class IncidentResponse(BaseModel):
    thread_id: str
    final_answer: str | None = None
    status : Literal['AWAITING_APPROVAL', 'COMPLETED']
    interrupt_payload : dict | None = None