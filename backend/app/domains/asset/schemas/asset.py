"""
Shared API schemas (assets, dashboard, workspaces).
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.domains.task.services.plan_doc_paths import normalize_plan_doc_roots


class AssetResponse(BaseModel):
    id: str
    task_id: str
    workspace_id: str
    asset_type: str
    name: str
    content_text: str | None = None
    content_json: Any | None = None
    source_ext: str | None = None
    source_mime: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class AssetListResponse(BaseModel):
    items: list[AssetResponse]
    total: int


class AssetVersionResponse(BaseModel):
    id: str
    asset_id: str
    version_no: int
    base_version_id: str | None = None
    original_ext: str | None = None
    original_mime: str | None = None
    normalized_markdown: str | None = None
    blocks_json: Any | None = None
    render_json: Any | None = None
    change_note: str | None = None
    created_by: str
    created_at: datetime

    model_config = {"from_attributes": True}


class AssetVersionListResponse(BaseModel):
    items: list[AssetVersionResponse]
    total: int
    current_version_id: str | None = None


class AssetThreadMarkerResponse(BaseModel):
    thread_id: str
    block_id: str
    selected_text: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    status: str
    creator_id: str
    created_at: datetime
    message_count: int = 0


class AssetDocumentCapabilities(BaseModel):
    can_view: bool
    can_comment: bool
    can_ai_reply: bool
    can_apply_resolution: bool
    can_manual_edit: bool
    inline_review_enabled: bool
    ai_available: bool = True
    ai_unavailable_reason: str | None = None


class AssetDocumentResponse(BaseModel):
    asset: AssetResponse
    active_version: AssetVersionResponse | None = None
    source_text: str | None = None
    blocks: list[Any] = Field(default_factory=list)
    thread_markers: list[AssetThreadMarkerResponse] = Field(default_factory=list)
    capabilities: AssetDocumentCapabilities


class AssetDraftState(BaseModel):
    base_version_id: str = Field(min_length=1, max_length=36)
    revision: int = Field(ge=0)


class AssetDraftSave(AssetDraftState):
    text: str | None = Field(default=None, max_length=2_000_000)
    docx_edits: dict[str, str] = Field(default_factory=dict, max_length=1000)


class AssetDraftResponse(AssetDraftSave):
    blocks: list[Any] | None = None


class AssetThreadMessageResponse(BaseModel):
    id: str
    thread_id: str
    role: str
    content: str
    creator_id: str | None = None
    creator_display_name: str | None = None
    creator_avatar_svg: str | None = None
    creator_avatar_url: str | None = None
    metadata_json: Any | None = None
    created_at: datetime


class AssetResolutionProposalResponse(BaseModel):
    id: str
    thread_id: str
    base_version_id: str
    proposed_patch_json: Any | None = None
    diff_text: str | None = None
    status: str
    creator_id: str
    created_at: datetime
    updated_at: datetime | None = None


class AssetThreadResponse(BaseModel):
    id: str
    asset_id: str
    version_id: str
    task_id: str
    workspace_id: str
    block_id: str
    selected_text: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    status: str
    creator_id: str
    creator_display_name: str | None = None
    creator_avatar_svg: str | None = None
    creator_avatar_url: str | None = None
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    resolved_version_id: str | None = None
    close_hint_state: str = "none"
    close_hint_reason: str | None = None
    close_hint_version_id: str | None = None
    anchor_status: str = "valid"
    effective_anchor: Any | None = None
    created_at: datetime
    updated_at: datetime | None = None
    messages: list[AssetThreadMessageResponse] = Field(default_factory=list)
    proposals: list[AssetResolutionProposalResponse] = Field(default_factory=list)


class AssetThreadListResponse(BaseModel):
    items: list[AssetThreadResponse]
    total: int


class AssetThreadCreateRequest(BaseModel):
    version_id: str | None = None
    block_id: str = Field(..., min_length=1, max_length=120)
    body: str = Field(..., min_length=1, max_length=5000)
    selected_text: str | None = None
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)

    @field_validator("body")
    @classmethod
    def validate_body(cls, value: str) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("body is required")
        return normalized


class AssetThreadMessageCreateRequest(BaseModel):
    content: str = Field(..., min_length=1)


class AssetResolutionDecisionRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    body: str | None = None
    impact_scope: str | None = Field(default=None, max_length=300)
    requirement_id: str | None = None
    promote_candidate: bool = False


class AssetResolutionApplyRequest(BaseModel):
    proposal_id: str = Field(..., min_length=1)
    final_block_ast: Any | None = None
    final_blocks_ast: list[Any] | None = None
    accepted_change_ids: list[str] | None = Field(default=None, max_length=10_000)
    revision_id: str | None = Field(default=None, max_length=36)
    final_source_text: str | None = Field(default=None, max_length=1_000_000)
    change_note: str | None = None
    decision: AssetResolutionDecisionRequest | None = None


class AssetManualEditBlockRequest(BaseModel):
    new_text: str = Field(..., min_length=1, max_length=50000)
    context_version_id: str | None = None
    change_note: str | None = Field(default=None, max_length=500)

    @field_validator("new_text")
    @classmethod
    def validate_new_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("new_text is required")
        return value


class AssetJointProposalCreateRequest(BaseModel):
    thread_ids: list[str] = Field(min_length=1)
    context_version_id: str = Field(min_length=1)
    overwrite_existing_draft: bool = False


class AssetResolutionProposalRewriteRequest(BaseModel):
    proposal_text: str = Field(..., min_length=1, max_length=50000)
    rewrite_scope: Literal["anchor", "document"] = "anchor"
    context_version_id: str | None = None
    relocated_anchor: dict[str, Any] | None = None


class AssetThreadStateUpdateRequest(BaseModel):
    status: Literal["open", "resolved", "closed"]


class AssetThreadCloseHintActionRequest(BaseModel):
    action: Literal["mark_no_close_needed", "reset_pending"]


class AssetResolutionAnchorPrecheckRequest(BaseModel):
    rewrite_scope: Literal["anchor", "document"] = "anchor"
    context_version_id: str | None = None


class AssetResolutionAnchorPrecheckResponse(BaseModel):
    ok: bool
    requires_relocation: bool
    reason: str | None = None
    anchor_status: str = "valid"
    effective_anchor: Any | None = None


class DashboardOverview(BaseModel):
    total_tasks: int
    success_rate: float
    active_tasks: int
    time_saved_hours: float
    total_cost_usd: float


class SuccessRateData(BaseModel):
    status: str
    count: int


class PhaseDurationData(BaseModel):
    phase: str
    avg_minutes: float


class RetryHeatmapData(BaseModel):
    date: str
    retry_count: int
    failure_count: int
    task_count: int


class TestResultResponse(BaseModel):
    id: str
    task_id: str
    test_type: str
    test_name: str
    status: str
    duration_ms: int | None = None
    error_detail: str | None = None
    report_json: Any | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class WorkspacePermissionFlags(BaseModel):
    create_task: bool = False
    start_task: bool = False
    manage_task_status: bool = False
    delete_task: bool = False
    upload_task_spec: bool = False
    manage_skills: bool = False
    manage_members: bool = False
    view_dashboard: bool = True
    view_assets: bool = True
    manage_requirements: bool = False
    export_task: bool = False
    share_task_session: bool = False
    view_api_mock: bool = False
    manage_api_mock: bool = False
    publish_api_mock: bool = False


class WorkspaceRepositoryCreate(BaseModel):
    repository_id: str = Field(..., min_length=1)
    branch_name: str | None = Field(default=None, min_length=1, max_length=255)
    ref_type: Literal["BRANCH", "TAG"] = "BRANCH"


class WorkspaceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    project_path: str | None = None
    git_repo_url: str | None = None
    project_id: str | None = None
    product_ids: list[str] | None = None
    repositories: list[WorkspaceRepositoryCreate] | None = None
    # 独立模式（未关联管理项目）下手动填写的项目/产品名称，不与项目管理/产品管理数据绑定
    project_name: str | None = Field(default=None, min_length=1, max_length=200)
    product_name: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _validate_single_product_selection(self):
        if self.product_ids and len(self.product_ids) > 1:
            raise ValueError("workspace can only select one product")
        return self


class WorkspacePreflight(BaseModel):
    """创建工作区前的冲突预检入参：重名 / 目录已被其他工作区引用。"""

    name: str = Field(..., min_length=1, max_length=200)
    project_path: str | None = None


class WorkspaceRepositoryResponse(BaseModel):
    id: str
    workspace_id: str
    repository_id: str | None = None
    repo_url: str
    repo_name: str
    repo_slug: str
    branch_name: str
    base_dir: str | None = None
    state: str
    base_commit_sha: str | None = None
    error_message: str | None = None
    created_at: datetime


class WorkspaceProjectSummary(BaseModel):
    id: str
    name: str
    code: str


class WorkspaceProductSummary(BaseModel):
    id: str
    name: str
    code: str
    version_no: str | None = None


class WorkspaceOwnerSummary(BaseModel):
    id: str
    display_name: str
    email: str
    avatar_svg: str | None = None
    avatar_url: str | None = None


class WorkspaceAvatarUpdate(BaseModel):
    avatar_svg: str | None = Field(..., min_length=1, max_length=20000)


class WorkspaceAvatarResponse(BaseModel):
    avatar_url: str | None = None
    avatar_svg: str | None = None


class WorkspaceResponse(WorkspaceAvatarResponse):
    id: str
    name: str
    description: str | None = None
    project_path: str | None = None
    git_repo_url: str | None = None
    project_id: str | None = None
    owner_id: str
    agent_backend: str | None = None
    custom_project_name: str | None = None
    custom_product_name: str | None = None
    created_at: datetime
    my_role: str | None = None
    my_is_expert: bool | None = None
    can_delete_workspace: bool | None = None
    can_edit_avatar: bool = False
    project: WorkspaceProjectSummary | None = None
    products: list[WorkspaceProductSummary] = Field(default_factory=list)
    owner: WorkspaceOwnerSummary | None = None
    repositories: list[WorkspaceRepositoryResponse] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class WorkspaceAgentBackendOption(BaseModel):
    value: str
    label: str
    supports_resume: bool
    supports_fork: bool = False
    supports_tool_binding: bool = False
    preferred_mode: str


class WorkspaceAgentBackendResponse(BaseModel):
    agent_backend: str | None = None
    effective_agent_backend: str
    default_agent_backend: str
    options: list[WorkspaceAgentBackendOption] = Field(default_factory=list)


class WorkspacePlanDocUpdate(BaseModel):
    roots: list[str] = Field(max_length=32)

    @field_validator("roots")
    @classmethod
    def validate_roots(cls, value: list[str]) -> list[str]:
        return normalize_plan_doc_roots(value)


class WorkspaceAgentBackendUpdate(BaseModel):
    # None/空字符串表示清除工作区覆盖，回退全局 .env 默认
    agent_backend: str | None = None


class WorkspaceAgentBackendTestRequest(BaseModel):
    backend: str


class WorkspaceAgentBackendTestResponse(BaseModel):
    backend: str
    success: bool
    message: str
    duration_ms: int = 0


class WorkspaceMemberAdd(BaseModel):
    user_email: EmailStr
    role: str = Field(default="DEVELOPER", pattern="^(DEVELOPER|VIEWER)$")
    permissions: WorkspacePermissionFlags | None = None
    is_expert: bool = False


class WorkspaceMemberUpdate(BaseModel):
    role: str | None = Field(default=None, pattern="^(DEVELOPER|VIEWER)$")
    permissions: WorkspacePermissionFlags | None = None
    is_expert: bool | None = None


class WorkspaceMemberResponse(BaseModel):
    id: str
    workspace_id: str
    user_id: str
    email: str
    display_name: str
    avatar_url: str | None = None
    avatar_svg: str | None = None
    role: str
    joined_at: datetime
    permissions: WorkspacePermissionFlags
    is_owner: bool
    is_expert: bool


class WorkspaceMemberListResponse(BaseModel):
    owner: WorkspaceMemberResponse | None = None
    items: list[WorkspaceMemberResponse]
    total: int
    page: int
    page_size: int


class WorkspaceMyPermissionsResponse(BaseModel):
    workspace_id: str
    role: str
    permissions: WorkspacePermissionFlags
    is_expert: bool = False
    can_delete_workspace: bool


class WorkspaceInviteLinkCreate(BaseModel):
    role: str = Field(default="DEVELOPER", pattern="^(DEVELOPER|VIEWER)$")
    permissions: WorkspacePermissionFlags | None = None
    is_expert: bool = False
    valid_days: int | None = Field(default=None, ge=1, le=365)
    max_uses: int | None = Field(default=None, ge=1, le=1000)


class WorkspaceInviteLinkResponse(BaseModel):
    id: str
    workspace_id: str
    token: str
    role: str
    permissions: WorkspacePermissionFlags
    is_expert: bool
    max_uses: int | None = None
    used_count: int
    remaining_uses: int | None = None
    expires_at: datetime | None = None
    created_at: datetime
    status: str
    created_by_name: str = ""


class WorkspaceInviteLinkListResponse(BaseModel):
    items: list[WorkspaceInviteLinkResponse]
    total: int


class WorkspaceInvitePreviewResponse(BaseModel):
    token: str
    workspace_id: str
    workspace_name: str
    role: str
    permissions: WorkspacePermissionFlags
    is_expert: bool
    expires_at: datetime | None = None
    status: str
    created_by_name: str = ""


class WorkspaceInviteAcceptResponse(BaseModel):
    workspace_id: str
    workspace_name: str
    role: str
    is_expert: bool
    already_member: bool
