"""
TraceForge Platform - Global Configuration
使用 Pydantic Settings 管理环境变量和配置
"""

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

_BACKEND_ROOT = Path(__file__).resolve().parents[1]
_ENV_FILE = _BACKEND_ROOT / ".env"
_DEFAULT_TASK_EVIDENCE_ATTACHMENT_ROOT = "storage/task-evidence-attachments"


def _resolve_backend_path(raw_value: str | None, *, fallback: str) -> str:
    raw = str(raw_value or "").strip()
    candidate = raw or str(fallback or "").strip()
    if not candidate:
        candidate = "logs"
    if os.path.isabs(candidate):
        return os.path.abspath(candidate)
    return os.path.abspath(os.path.join(_BACKEND_ROOT, candidate))


class Settings(BaseSettings):
    """应用全局配置"""

    # Infrastructure key: never configurable through the API. If empty, use a
    # purpose-separated key derived from the existing deployment JWT secret.
    FEATURE_CONFIG_MASTER_KEY: SecretStr = SecretStr("")
    SPEECH_MODE: Literal["api", "offline", "off"] | None = None
    SPEECH_API_ENABLED: bool = False
    SPEECH_PROVIDER: str = "bailian"
    SPEECH_TRANSPORT: Literal["auto", "http", "websocket"] = "auto"
    SPEECH_API_ENDPOINT: str = ""
    SPEECH_API_MODEL: str = ""
    SPEECH_API_KEY: SecretStr = SecretStr("")
    SPEECH_API_REGION: Literal["beijing", "singapore"] = "beijing"
    SPEECH_TOKEN_TTL_SECONDS: int = Field(default=120, ge=60, le=300)
    SPEECH_TOKEN_REQUESTS_PER_MINUTE: int = Field(default=6, ge=1, le=60)

    LOCAL_RESOURCES_MODE: Literal["disabled", "intranet"] = "disabled"
    LOCAL_RESOURCES_ENCRYPTION_KEY: str = ""
    LOCAL_RESOURCES_ALLOWED_NETWORKS: str = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128"

    DIAGNOSIS_PLAYBOOK_WORKER_ENABLED: bool = False
    DIAGNOSIS_PLAYBOOK_ENFORCEMENT_LEVEL: Literal["ADVISORY_GUARD", "WORKTREE_BROKER", "CONTAINER_SANDBOX"] = (
        "ADVISORY_GUARD"
    )
    DIAGNOSIS_PLAYBOOK_EVIDENCE_ROOT: str = str(_BACKEND_ROOT / "tmp" / "playbook_evidence")
    DIAGNOSIS_PLAYBOOK_PROMOTION_ROOT: str = str(_BACKEND_ROOT / "data" / "playbook-promotion")
    DIAGNOSIS_PLAYBOOK_TOOL_URL: str = "http://127.0.0.1:8000/api/playbook-tools"
    # Trusted deployment modules only; never populated from an API/spec input.
    DIAGNOSIS_PLAYBOOK_BUNDLE_FACTORIES: list[str] = Field(default_factory=list)
    DIAGNOSIS_PLAYBOOK_MYSQL_ENVIRONMENTS_FILE: str = ""

    # PostgreSQL provides lexical search and optional semantic retrieval.
    SEARCH_ENABLED: bool = True
    SEARCH_WORKERS_ENABLED: bool = True
    SEARCH_BACKEND: Literal["auto", "elasticsearch", "postgresql", "postgresql_lexical"] = "postgresql"
    SEARCH_ES_URL: str = ""
    SEARCH_READ_ALIAS: str = "traceforge-search-read"
    SEARCH_ES_USERNAME: str = "elastic"
    SEARCH_ES_PASSWORD: str = ""
    SEARCH_ES_CA_CERTS: str = ""
    SEARCH_CURSOR_SECRET: str = ""
    SEARCH_CONFIG_ENCRYPTION_KEY: str = ""
    SEARCH_EMBEDDING_API_KEY: str = ""
    SEARCH_EMBEDDING_PROTOCOL: str = "openai_compatible"
    SEARCH_EMBEDDING_ENDPOINT: str = "https://api.siliconflow.cn/v1/embeddings"
    SEARCH_EMBEDDING_MODEL: str = "BAAI/bge-m3"
    SEARCH_SESSION_NAMESPACE: str = "traceforge:search"
    SEARCH_EMBEDDING_TIMEOUT: float = 10.0
    SEARCH_QUERY_EMBEDDING_TIMEOUT: float = 0.8
    SEARCH_WORKER_POLL_SECONDS: float = 1.0
    SEARCH_QUERY_RPS: int = 16
    SEARCH_DOCUMENT_RPS: int = 2

    # ── App ──
    APP_NAME: str = "TraceForge Platform"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = True

    # ── Database ──
    DB_HOST: str = "localhost"
    DB_PORT: int = 5432
    DB_USER: str = "traceforge"
    DB_PASSWORD: str = Field(..., min_length=1)
    DB_NAME: str = "sdd_platform"
    # SQLAlchemy echo（打印每条 SQL 及参数）：默认关闭，避免 DEBUG 启动时日志刷屏；排查 SQL 时置 true
    SQL_ECHO: bool = False
    DB_CONNECT_TIMEOUT: int = Field(default=10, ge=1)
    DB_STATEMENT_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    DB_POOL_RECYCLE_SECONDS: int = 3600
    # 同步 DB offload 线程池（app.core.offload）：db 专用 4 起步，压测后调整；git/文件独立池避免互相拖死
    DB_OFFLOAD_WORKERS: int = 4
    GIT_OFFLOAD_WORKERS: int = 4
    FILE_OFFLOAD_WORKERS: int = 2
    # 在飞任务上限（信号量背压）：提交方事件循环等待而非无限排队；默认 worker+排队额度
    DB_OFFLOAD_MAX_INFLIGHT: int | None = None
    GIT_OFFLOAD_MAX_INFLIGHT: int | None = None
    FILE_OFFLOAD_MAX_INFLIGHT: int | None = None
    # 本地 git 命令硬超时（秒）：subprocess_runner 统一注入，超时整组回收，防止 offload 线程被挂死 git 永久占用
    GIT_COMMAND_TIMEOUT_SECONDS: int = 180
    # 工作区完整克隆可包含大量历史对象，独立于短 Git 命令设置超时。
    GIT_CLONE_TIMEOUT_SECONDS: int = Field(default=900, ge=1)

    @property
    def DATABASE_URL(self) -> str:
        return URL.create(
            "postgresql+psycopg",
            username=self.DB_USER,
            password=self.DB_PASSWORD,
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME,
        ).render_as_string(hide_password=False)

    # ── JWT Authentication ──
    JWT_SECRET_KEY: str = Field(..., min_length=16)
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 30  # 30 days for debug
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # ── OAuth 三方登录 ──
    # 命名约定：OAUTH_{PROVIDER_UPPER}_ 前缀；provider 适配类通过 name.upper() 拼 key 读取
    # （providers/base.oauth_setting）→ 新增 provider 只需在 .env 加键，无需改本文件（NFR-M1）。
    # GitHub（首批唯一 provider，拍板 #2）；CLIENT_ID 留空 = 该 provider 不启用（NFR-M2）
    OAUTH_GITHUB_CLIENT_ID: str = ""
    # 🔴 仅服务端使用，绝不下发前端
    OAUTH_GITHUB_CLIENT_SECRET: str = ""
    # Web 端回调地址，如 https://api.traceforge.internal/api/auth/oauth/github/callback
    OAUTH_GITHUB_REDIRECT_URI_WEB: str = ""
    # Electron 端回调模板；运行时由后端按 loopback_port 替换为 http://127.0.0.1:{port}/callback（RFC 8252）
    OAUTH_GITHUB_REDIRECT_URI_DESKTOP: str = "http://127.0.0.1/callback"
    # 最小权限 Scope（NFR-S8）
    OAUTH_GITHUB_SCOPE: str = "read:user,user:email"
    # ── Stub（本地 Demo，非三方接入）──
    # 真实三方登录需登记回调地址，内网/localhost 无法被回调；Stub 在本地模拟 IdP，
    # 走与 GitHub 完全相同的真实后端链路（state→ticket→三路判定→JWT）供演示验证。
    # 🔴 生产必须保持 false：stub 不校验任何真实身份，等于「任意免密登录」。
    OAUTH_STUB_ENABLED: bool = False
    # 仅演示用的占位凭据（无真实权限；是否启用只看 OAUTH_STUB_ENABLED）
    OAUTH_STUB_CLIENT_ID: str = "stub-demo-client"
    OAUTH_STUB_CLIENT_SECRET: str = "stub-demo-secret"
    # Web 端回调（Demo）：后端不在 127.0.0.1:8000 时请在 .env 覆盖为实际地址
    OAUTH_STUB_REDIRECT_URI_WEB: str = "http://127.0.0.1:8000/api/auth/oauth/stub/callback"
    # Electron 端回调模板（Demo 占位，本演示不使用桌面端）
    OAUTH_STUB_REDIRECT_URI_DESKTOP: str = "http://127.0.0.1/callback"
    # state 有效期 10 min（NFR-S4）
    OAUTH_STATE_TTL_SECONDS: int = 600
    # ticket 有效期 10 min（E-17）
    OAUTH_TICKET_TTL_SECONDS: int = 600
    # 路径 B 最大密码尝试次数（E-18）
    OAUTH_BIND_MAX_ATTEMPTS: int = 5
    # 连续失败后的冷却时长 15 min（E-18 / NFR-S6）
    OAUTH_BIND_COOLDOWN_SECONDS: int = 900
    # 三方 HTTP 超时（K-3 / NFR-P2：connect 5s / read 10s）
    OAUTH_HTTP_CONNECT_TIMEOUT: float = 5.0
    OAUTH_HTTP_READ_TIMEOUT: float = 10.0
    # 仅网络类错误的重试次数（K-3 / NFR-P3）
    OAUTH_HTTP_MAX_RETRIES: int = 1
    # 注册域名白名单：逗号分隔域名后缀（如 corp.com,example.com）；留空 = 不限制（拍板 #4）
    REGISTER_EMAIL_DOMAIN_WHITELIST: str = ""
    # 后端 302 跳转用的前端基址（如 http://localhost:5173）
    FRONTEND_BASE_URL: str = ""

    # ── Agent Backend ──
    AGENT_BACKEND: str = "claude-code"  # claude-code | opencode | dsh | mock
    OPENCODE_SERVER_URL: str = "http://127.0.0.1:4097"
    # 服务端 OpenCode serve 的 HTTP Basic 认证凭据。启动时设置了
    # OPENCODE_SERVER_PASSWORD（例如绑定 0.0.0.0 时）就必须在此同步配置；
    # 密码留空表示服务端未启用认证。
    OPENCODE_SERVER_USERNAME: str = "opencode"
    OPENCODE_SERVER_PASSWORD: str = ""
    # DSH 会话持久化根（空 = 跟随 dsh 默认 ~/.dsh/sessions）；
    # Web Host fork 读取与写入都指向该目录树
    DSH_SESSION_ROOT: str = ""
    # DSH Web Host 服务地址（`dsh web --no-open --port N` 启动）。
    # dsh 仅支持 Web Host server 模式，不再存在 headless CLI 回退。
    DSH_SERVER_URL: str = "http://127.0.0.1:3080"
    # dsh web authenticates every API request with its launch-token exchange.
    # These values are used only by the adapter's private HTTP client and are
    # never copied into task/session metadata.
    DSH_BROWSER_TOKEN: str = ""
    DSH_BROWSER_COOKIE: str = ""

    # ── Claude CLI Bridge ──
    SDD_CLI_MODE: str = "real"  # "mock" or "real"
    CLAUDE_CLI_PATH: str = "claude"
    CLAUDE_CLI_TIMEOUT: int = 300  # legacy compatibility only
    AGENT_STARTUP_TIMEOUT_SECONDS: int = 60
    # Supervisor-side attach timeout for on_process_started (real DB attach).
    # Must not exceed the outer startup watchdog; 0 disables it (legacy).
    AGENT_PROCESS_ATTACH_TIMEOUT_SECONDS: float = 45.0
    # Doc 7.4: when true, readiness fails and local Agent jobs are refused
    # unless the platform provides attempt containment (cgroup provider or
    # /proc run-token discovery fallback).
    AGENT_REQUIRE_PROCESS_CONTAINMENT: bool = False
    AGENT_IDLE_TIMEOUT_MINUTES: float = Field(default=10, gt=0, allow_inf_nan=False)
    AGENT_MAX_RUNTIME_HOURS: float = Field(default=24, gt=0, allow_inf_nan=False)
    OPENCODE_RECONCILE_INTERVAL_SECONDS: float = Field(default=30, gt=0, allow_inf_nan=False)

    @property
    def agent_max_runtime_seconds(self) -> float:
        return self.AGENT_MAX_RUNTIME_HOURS * 3600

    @property
    def agent_idle_timeout_seconds(self) -> float:
        return self.AGENT_IDLE_TIMEOUT_MINUTES * 60

    PLATFORM_API_BASE_URL: str = "http://localhost:8000"

    # Durable AI job ownership.  The lease is intentionally shorter than the
    # reaper's retry horizon so a dead worker cannot hold a queue indefinitely.
    AI_JOB_HEARTBEAT_SECONDS: int = 10
    AI_JOB_LEASE_SECONDS: int = 45
    AI_JOB_REAPER_INTERVAL_SECONDS: int = 10
    AI_JOB_DISPATCH_INTERVAL_SECONDS: int = 2
    # Transactional task-event outbox publisher: wake-driven, this interval is
    # only the idle safety net between wakes.
    TASK_EVENT_PUBLISH_INTERVAL_SECONDS: int = 2
    AI_JOB_WORKER_FAILURE_ALERT_THRESHOLD: int = 3
    AI_JOB_WORKER_MAX_BACKOFF_SECONDS: int = 60
    AI_JOB_WORKER_JITTER_SECONDS: float = 0.5
    # Readiness must fail when a durable worker is alive but has not completed
    # an iteration recently.  The operation timeout is a watchdog only; the
    # underlying sync DB future is allowed to finish before another iteration
    # is started so scans never overlap.
    AI_JOB_REAPER_STALE_SECONDS: float = 60.0
    AI_JOB_DISPATCHER_STALE_SECONDS: float = 60.0
    AI_JOB_WORKER_OPERATION_TIMEOUT_SECONDS: float = 30.0
    WORKER_SERVICE_NAME: str = "traceforge-api"
    WORKER_INDEX: str = "0"
    AGENT_TERMINATION_TIMEOUT_SECONDS: float = 30.0
    # 进程树监控采样运行在独立的小型 executor 中，绝不阻塞主事件循环。
    AGENT_PROCESS_INSPECTION_WORKERS: int = 2
    AGENT_PROCESS_MONITOR_INTERVAL_SECONDS: float = 0.25

    # WebSocket graceful shutdown budget.  A disconnected peer must not hold
    # application shutdown indefinitely.
    WS_SHUTDOWN_TIMEOUT_SECONDS: float = 5.0

    # 空闲引擎回收 TTL：非 running 引擎在注册表中保留的最长时间，
    # 超过后由周期收割器摘除（resume 均可走 DB 重建，内存仅是快路径）
    ENGINE_IDLE_TTL_SECONDS: int = 1800

    # ── Workflow ──
    MAX_RETRY_COUNT: int = 3
    SKILLS_STORAGE_ROOT: str = "storage/skills"
    TASK_EVIDENCE_ATTACHMENT_ROOT: str = _DEFAULT_TASK_EVIDENCE_ATTACHMENT_ROOT
    SKILL_MAX_TEXT_FILE_SIZE_BYTES: int = 10 * 1024 * 1024
    # 工作区根目录默认值（env 层）。留空 = 未启用；
    # 系统配置表（界面保存）非空时覆盖该值，系统配置清空后回退到该 env 默认值。
    WORKSPACE_ROOT_DIR: str = ""
    WORKSPACE_HOST_MODE: Literal["inproc", "remote"] = "inproc"
    WORKSPACE_STORAGE_STRATEGY: Literal["worktree", "xfs_reflink"] = "worktree"
    WORKSPACE_DATA_ROOT: str = ""
    WORKSPACE_TRANSFER_TEMP_DIR: str = "storage/workspace-transfers"
    WORKSPACE_NODE_ID: str = "default"
    WORKSPACE_AGENT_URL: str = ""
    WORKSPACE_AGENT_TOKEN: SecretStr = SecretStr("")
    WORKSPACE_AGENT_TIMEOUT_SECONDS: float = Field(default=300, gt=0)
    WORKSPACE_AGENT_TOOL_URL: str = ""
    WORKSPACE_AGENT_RECEIPT_TTL_HOURS: float = Field(default=168, gt=0)
    WORKSPACE_TEMPLATE_LIMIT: int = Field(default=6, ge=1, le=32)
    WORKSPACE_HIBERNATE_ENABLED: bool = False
    WORKSPACE_HIBERNATE_IDLE_HOURS: float = Field(default=72, ge=0)
    WORKSPACE_MAINTENANCE_INTERVAL_SECONDS: float = Field(default=60, gt=0)
    WORKSPACE_TRASH_TTL_HOURS: float = Field(default=168, gt=0)
    WORKSPACE_UNDO_TTL_HOURS: float = Field(default=168, gt=0)
    WORKSPACE_UPDATE_CANDIDATE_TTL_HOURS: float = Field(default=24, gt=0)
    WORKSPACE_UNUSED_REPO_TTL_HOURS: float = Field(default=168, gt=0)
    WORKSPACE_REPO_GC_INTERVAL_HOURS: float = Field(default=168, ge=0)
    WORKSPACE_REPO_GC_LIGHT_INTERVAL_SECONDS: float = Field(default=60, gt=0)
    WORKSPACE_REPO_GC_LIGHT_SECONDS: float = Field(default=5, gt=0)
    WORKSPACE_REPO_GC_LIGHT_BATCH_MIB: int = Field(default=64, gt=0)
    WORKSPACE_REPO_GC_LIGHT_LOOSE_OBJECTS: int = Field(default=1000, gt=0)
    WORKSPACE_REPO_GC_HEAVY_LOOSE_MIB: int = Field(default=512, gt=0)
    WORKSPACE_REPO_GC_HEAVY_PACKS: int = Field(default=64, gt=0)
    WORKSPACE_REPO_GC_HEAVY_CRUFT_MIB: int = Field(default=512, gt=0)
    WORKSPACE_REPO_GC_HEAVY_SECONDS: float = Field(default=3600, gt=0)
    WORKSPACE_REPO_GC_MIN_FREE_MIB: int = Field(default=1024, ge=0)
    WORKSPACE_REPO_GC_MAX_CPU_PERCENT: float = Field(default=85, gt=0, le=100)
    WORKSPACE_REPO_GC_MAX_IO_PERCENT: float = Field(default=65, gt=0, le=100)

    # ── Task document scanning ──
    # 任务执行时注入上下文的项目规则/文档路径，逗号分隔；目录会递归扫描 .md/.markdown
    TASK_RULE_DOC_SCAN_PATHS: str = "CLAUDE.md,.claude/CLAUDE.md,docs/superpowers,superpowers/docs/superpowers"

    @property
    def SKILLS_STORAGE_ROOT_ABS(self) -> str:
        """Resolve SKILLS_STORAGE_ROOT against the backend root so the skill
        package path does not change when the process CWD changes."""
        return _resolve_backend_path(self.SKILLS_STORAGE_ROOT, fallback="storage/skills")

    API_MOCK_TEMP_ROOT: str = "tmp/api_mock_workspace"
    CLI_STATE_ROOT: str = "tmp/cli_state"
    WORKSPACE_ARCHIVE_ROOT: str = "tmp/workspace_archive"
    # Undo checkpoints live outside task worktrees and are removed after a
    # successful operation.  Keeping this configurable also makes live tests
    # able to assert that no secret-bearing temporary file remains.
    TASK_SESSION_SNAPSHOT_ROOT: str = "tmp/task_session_snapshots"
    # Empty inherits TASK_SESSION_SNAPSHOT_ROOT/collaboration. Existing tasks
    # retain their pinned store when this setting changes.
    COLLABORATION_SNAPSHOT_ROOT: str = ""
    # Directory names pruned at any depth. Tracked files always remain protected.
    # JSON array in environment; an empty array disables directory exclusions.
    TASK_SESSION_SNAPSHOT_EXCLUDED_DIRS: list[str] = [
        "node_modules",
        "dist",
        "build",
        "coverage",
        ".next",
        ".nuxt",
        ".output",
        ".vite",
        ".cache",
        ".turbo",
        ".parcel-cache",
        ".svelte-kit",
        "target",
        ".gradle",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "htmlcov",
    ]
    TASK_SESSION_REVERT_WAIT_SECONDS: float = 30.0
    CLI_BOOTSTRAP_TIMEOUT: int = 1800  # seconds
    CLI_CLEANUP_RETRY_COUNT: int = 5
    CLI_CLEANUP_RETRY_INTERVAL_MS: int = 600
    SKILL_GITHUB_IMPORT_GIT_TIMEOUT_SECONDS: int = 240
    SKILL_GITHUB_IMPORT_STALE_GRACE_SECONDS: int = 60
    TASK_CHANGE_MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024
    TASK_CHANGE_DIFF_EXCERPT_CHARS: int = 12000
    TASK_CHANGE_PROPOSAL_QUEUE_WAIT_TIMEOUT_SECONDS: float = 120.0
    TASK_CHANGE_PROPOSAL_QUEUE_POLL_INTERVAL_SECONDS: float = 0.1

    # ── TaskAgentEngine 事件落库批处理 ──
    # context segment 批量写入：按条数或时间窗触发（结束/异常/HITL 前强制 flush）
    SEGMENT_FLUSH_INTERVAL_SECONDS: float = 0.2
    SEGMENT_FLUSH_MAX_ITEMS: int = 50
    # thinking WS 帧节流：delta 帧按此窗口合并发送，快照帧立即发
    THINKING_WS_INTERVAL_SECONDS: float = 0.2
    # skill runtime trace writer 队列上限：满则丢弃并限频告警，避免无界堆积
    SKILL_TRACE_QUEUE_MAX_SIZE: int = 1000
    # 事件门禁 TTL：缓存 job/task revision 状态，过期后经 DB 重校验一次（周期兜底）
    REVISION_GATE_TTL_SECONDS: float = 1.0

    # ── WebSocket 出站背压 ──
    # 每连接出站队列条数上限 + 未确认字节上限，双重限长；超限断开该慢客户端，只影响其自身
    WS_OUTBOUND_QUEUE_SIZE: int = 256
    WS_OUTBOUND_MAX_BYTES: int = 1024 * 1024
    # 单次 send_text/send_json 超时：防 TCP 缓冲塞满的客户端把 sender 永久挂死
    WS_SEND_TIMEOUT_SECONDS: float = 5.0
    # 单 worker WebSocket 房间 journal / replay 约束
    WS_REPLAY_MAX_EVENTS: int = 1000
    WS_REPLAY_MAX_BYTES: int = 4 * 1024 * 1024
    WS_REPLAY_ROOM_TTL_SECONDS: float = 900.0
    WS_REPLAY_SWEEP_INTERVAL_SECONDS: float = 60.0
    WS_REPLAY_BATCH_SIZE: int = 100
    WS_REPLAY_TIMEOUT_SECONDS: float = 30.0
    WS_DEFERRED_LIVE_MAX_EVENTS: int = 256
    WS_DEFERRED_LIVE_MAX_BYTES: int = 1024 * 1024

    # ── CORS ──
    CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://localhost:5174",
        "http://localhost:5175",
        "http://localhost:5176",
        "http://localhost:5177",
        "http://localhost:5178",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://127.0.0.1:5175",
        "http://127.0.0.1:5176",
        "http://127.0.0.1:5177",
        "http://127.0.0.1:5178",
        "null",
        "http://localhost:3000",
    ]
    CORS_ORIGIN_REGEX: str | None = r"^https?://(localhost|127\.0\.0\.1):\d+$"

    # ── Logging ──
    LOG_LEVEL: str = "INFO"
    LOG_DIR: str = "logs"
    AI_SESSION_LOG_DIR: str = ""
    LOG_JSON_FILES: bool = True
    LOG_ROTATION: str = "50 MB"
    LOG_RETENTION: str = "10 days"
    LOG_ENQUEUE: bool = True

    # ── Redis / Distributed Lock ──
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    REDIS_PASSWORD: str = ""
    REDIS_SOCKET_TIMEOUT_SECONDS: float = 3.0
    REDIS_CONNECT_TIMEOUT_SECONDS: float = 3.0

    DISTRIBUTED_LOCK_BACKEND: str = "local"  # local | redis
    DISTRIBUTED_LOCK_KEY_PREFIX: str = "sdd-native"
    DISTRIBUTED_LOCK_DEFAULT_TTL_SECONDS: int = 60
    DISTRIBUTED_LOCK_BLOCKING_TIMEOUT_SECONDS: float = 5.0
    DISTRIBUTED_LOCK_SLEEP_SECONDS: float = 0.1
    DISTRIBUTED_LOCK_ALLOW_LOCAL_FALLBACK: bool = False

    TASK_LOCK_TTL_SECONDS: int = 120
    TASK_INTERRUPT_LOCK_TTL_SECONDS: int = 12
    SKILL_LOCK_TTL_SECONDS: int = 120
    WORKSPACE_LOCK_TTL_SECONDS: int = 180
    AI_JOB_LOCK_TTL_SECONDS: int = 60
    BOOTSTRAP_LOCK_TTL_SECONDS: int = 300
    CHAT_MESSAGE_IDEMPOTENCY_TTL_SECONDS: int = 86400
    TASK_CREATE_QUEUE_WAIT_TIMEOUT_SECONDS: float = 120.0
    TASK_CREATE_QUEUE_POLL_INTERVAL_SECONDS: float = 0.1
    BACKGROUND_QUEUE_WAIT_TIMEOUT_SECONDS: float = 900.0
    BACKGROUND_QUEUE_POLL_INTERVAL_SECONDS: float = 0.1
    BACKGROUND_QUEUE_TOKEN_TTL_SECONDS: float = 30.0
    BACKGROUND_QUEUE_DEFAULT_MAX_CONCURRENT: int = 2
    PROVISION_QUEUE_MAX_CONCURRENT: int = 2
    API_MOCK_QUEUE_MAX_CONCURRENT: int = 2
    BOOTSTRAP_QUEUE_MAX_CONCURRENT: int = 2

    # ── RAG 适配层 ──
    # 当前只实现适配层：httpx / mock；具体平台（WeKnora / LLMWiki 等）后续按选型结果追加
    RAG_ENABLED: bool = False
    RAG_PROVIDER: str = "mock"
    RAG_API_BASE_URL: str = ""
    RAG_API_KEY: str = ""
    RAG_API_TIMEOUT_SECONDS: int = 10
    RAG_INGEST_BATCH_SIZE: int = 20
    RAG_INGEST_INTERVAL_SECONDS: float = 5.0
    RAG_RETRY_MAX: int = 5
    RAG_RETRY_BACKOFF_BASE_SECONDS: int = 2

    # ── 站内信 / 外部通知 ──
    # 站内信始终落库；NOTIFICATION_PROVIDERS 为额外启用的外部渠道（逗号分隔，当前仅支持 "logging" 占位）
    NOTIFICATION_PROVIDERS: str = ""
    # 预输入超时扫描
    PRE_INPUT_SCAN_INTERVAL_SECONDS: float = 5.0

    # ── 任务会话分享 ──
    # 访客短期凭证有效期（不超过分享有效期）
    TASK_SHARE_ACCESS_TTL_SECONDS: int = 1800
    # 匿名输入长度上限
    TASK_SHARE_SUGGESTION_MAX_CHARS: int = 20000
    # 提交限流：每 (share_id, visitor_id) 窗口期内最多 N 次；0 表示关闭
    TASK_SHARE_SUBMIT_RATE_LIMIT: int = 10
    TASK_SHARE_SUBMIT_RATE_WINDOW_SECONDS: int = 60
    # exchange 限流（按 IP）
    TASK_SHARE_EXCHANGE_RATE_LIMIT: int = 30
    TASK_SHARE_EXCHANGE_RATE_WINDOW_SECONDS: int = 60

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _normalize_path_settings(self):
        self.LOG_DIR = _resolve_backend_path(self.LOG_DIR, fallback="logs")
        self.AI_SESSION_LOG_DIR = _resolve_backend_path(
            self.AI_SESSION_LOG_DIR,
            fallback=os.path.join(self.LOG_DIR, "ai_sessions"),
        )
        self.SKILLS_STORAGE_ROOT = _resolve_backend_path(
            self.SKILLS_STORAGE_ROOT,
            fallback="storage/skills",
        )
        self.TASK_EVIDENCE_ATTACHMENT_ROOT = _resolve_backend_path(
            self.TASK_EVIDENCE_ATTACHMENT_ROOT,
            fallback=_DEFAULT_TASK_EVIDENCE_ATTACHMENT_ROOT,
        )
        self.API_MOCK_TEMP_ROOT = _resolve_backend_path(
            self.API_MOCK_TEMP_ROOT,
            fallback="tmp/api_mock_workspace",
        )
        self.CLI_STATE_ROOT = _resolve_backend_path(
            self.CLI_STATE_ROOT,
            fallback="tmp/cli_state",
        )
        self.WORKSPACE_ARCHIVE_ROOT = _resolve_backend_path(
            self.WORKSPACE_ARCHIVE_ROOT,
            fallback="tmp/workspace_archive",
        )
        self.WORKSPACE_TRANSFER_TEMP_DIR = _resolve_backend_path(
            self.WORKSPACE_TRANSFER_TEMP_DIR, fallback="storage/workspace-transfers"
        )
        self.TASK_SESSION_SNAPSHOT_ROOT = _resolve_backend_path(
            self.TASK_SESSION_SNAPSHOT_ROOT,
            fallback="tmp/task_session_snapshots",
        )
        if self.COLLABORATION_SNAPSHOT_ROOT.strip():
            self.COLLABORATION_SNAPSHOT_ROOT = _resolve_backend_path(
                self.COLLABORATION_SNAPSHOT_ROOT, fallback="tmp/task_session_snapshots/collaboration"
            )
        if str(self.WORKSPACE_ROOT_DIR or "").strip():
            # 相对路径按 backend 根目录解析为绝对路径，避免受进程 CWD 影响
            self.WORKSPACE_ROOT_DIR = _resolve_backend_path(
                self.WORKSPACE_ROOT_DIR,
                fallback=self.WORKSPACE_ROOT_DIR,
            )
        return self


settings = Settings()
