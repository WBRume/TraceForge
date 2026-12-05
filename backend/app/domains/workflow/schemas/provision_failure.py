from pydantic import BaseModel


class WorkspaceProvisionFailure(BaseModel):
    code: str
    stage: str | None = None
    repository: str | None = None
    branch: str | None = None
    operation_id: str | None = None
    timeout_seconds: float | None = None
    message: str
