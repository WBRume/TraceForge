<h1 align="center">Tolfane</h1>

<p align="center">
  <strong>用 AI 开发功能、排查故障，并在同一个任务里协作、审查和接手代码。</strong>
</p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&amp;logoColor=white">
  <img alt="FastAPI 0.115.6" src="https://img.shields.io/badge/FastAPI-0.115.6-009688?logo=fastapi&amp;logoColor=white">
  <img alt="Vue 3.5" src="https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vuedotjs&amp;logoColor=white">
  <img alt="TypeScript 5.9" src="https://img.shields.io/badge/TypeScript-5.9-3178C6?logo=typescript&amp;logoColor=white">
  <img alt="Node.js 22.12+" src="https://img.shields.io/badge/Node.js-22.12%2B-5FA04E?logo=nodedotjs&amp;logoColor=white">
  <img alt="PostgreSQL 18" src="https://img.shields.io/badge/PostgreSQL-18-4169E1?logo=postgresql&amp;logoColor=white">
</p>

<p align="center">
  <img alt="Status: internal preview" src="https://img.shields.io/badge/status-internal%20preview-yellow">
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/License-Apache%202.0-blue"></a>
</p>

<p align="center">
  <a href="#用它做什么">功能介绍</a> ·
  <a href="#开始使用">开始使用</a> ·
  <a href="#文档导航">文档导航</a> ·
  <a href="#当前边界">当前边界</a>
</p>

---

## 项目简介

Tolfane 是一个围绕**研发协作与过程可追溯**构建的 AI 工程平台，将需求文档、资产白板、多人任务会话、本地 IDE 协同、代码差异审阅与排障经验整合在同一套工作流中。团队可以在服务器或本机调度 Agent 推进任务，并在需求评审、会话协作、代码接手与任务收尾的每个关键节点保留完整记录。

支持 **Web、Electron、Tauri 2**；统一接入 **Claude Code、OpenCode、DSH**（支持通过 Adapter 契约扩展新 Agent）。

> **项目状态**：当前为开发中的内部预览项目，适合小团队试用与功能验证，尚不保证生产环境的完整性和稳定性。
>
> **Agentic 实现说明**：当前很多功能直接调用 Claude Code、OpenCode、DSH 等底层编码 Agent，主要通过提示词和流程串联验证业务流程，尚未按完整的 Agent 架构建设。面向真实业务场景，应按业务职责设计独立的专用 Agent，分别管理上下文、工具权限、执行状态与结果验证，按需调用底层编码 Agent 的执行能力。当前实现不代表生产级 Agent 架构或最佳实践。

## 核心亮点

- **多人任务会话协作与人在回路（HITL）**：支持**协作预输入**（多人按序接续补充需求片段并保留各自归属，合并后统一送交 Agent）、历史消息与代码 Diff 批注、运行中追加引导、持久化确认回执（支持断流恢复与会话续接）、对话图片附件及未发送草稿保留；可生成免登录**只读 / 邀请输入**分享链接，外部协作者的建议可一键采纳进会话。
- **DOCX / Markdown 原文画布审阅与联合修订**：需求规格直接按原版 Word（`.docx`）或原生 Markdown 画布渲染，支持跨段落与表格单元格精确选区、右侧审阅人头像栏及同位置串联讨论；多条已解决讨论可在后台队列生成**文档级联合修订提案**，支持逐项审阅差异、原位修订原文并发布新版本，完整保留原文档格式。
- **双桌面运行时与纯 IPC 本地协同**：同一套界面运行于 Web、Electron 与 Tauri 2，客户端内置文件、Git、快照与文档能力，无需额外宿主程序或 IDE 插件。开启**本地协同**后，Agent 在服务器执行研发任务，开发者继续在本地 IDE 改代码，按需交接本地修改、接收云端结果、按文件备份后再处理冲突，并支持在 Diff 视图一键跳转 **VS Code / IntelliJ IDEA / PyCharm** 指定行。
- **需求验收闭环、资产白板与工作负载**：支持 `.docx` / `.md` / `.txt` 需求文档归档、AI 辅助拆分评审、前置依赖绑定及**负责人 / 复核人 / 验收人**责任闭环；工作区资产支持**列表工作台与无限画布白板**切换，按财年季度增量投影需求、文档、任务与案例关系并支持便签、分组与在线状态同步；内置跨工作区**成员工作负载**视图与并发限额管理。
- **便携桌面体验与可视洞察**：提供多仓 **2.5D 等距代码沙盘**、**3D 近期任务剧场**（兼容无代码仓库工作区）、浏览器式工作区多标签与跨窗口漫游、可拖出主窗口并置顶桌面的**任务浮窗**，以及支持全局快捷键呼出与手绘草图识别的**独立绘图板**。
- **可托管工作区存储与远程执行节点**：支持 `inproc` 同机与独立 `workspace-agent` 远程执行节点两种部署形态，提供标准 Git worktree 与 Linux XFS Reflink（含代际裸库重建与任务休眠）存储策略，实现业务 API 与仓库/执行负载解耦。

## 用它做什么

### 需求协作与功能开发

1. **需求归档与原文审阅**：创建多仓库或无仓库工作区，上传 `.docx` / `.md` / `.txt` 需求文档；团队在原文画布上划词讨论并应用联合修订，完成需求拆分评审与负责人 / 复核人 / 验收人指派。
2. **边执行边协作**：关联需求创建任务，按需选择 Skills、Agent 和模型。执行期间可查看流式回复、工具调用与多仓代码差异；通过协作预输入、运行中引导、确认回执和分享链接让团队成员共同推进。
3. **本机 IDE 协同接手**：需要亲自修改代码时，在桌面端开启**本地协同**——服务器继续托管任务，本机编辑器直接改代码并按需交接或接收更新，冲突按文件备份确认。[使用条件与操作](frontend/README.md#本地协同)
4. **审阅、归因与收尾**：查看计划文档、人机差异对比（Delta）、在线多格式成果预览与 ZIP 导出，上传结项证据附件并回写关联需求完成验收。

### 问题定位与经验沉淀

1. **描述现象与匹配规程**：新建问题定位任务，提供日志、堆栈或异常现象；已有历史经验时，平台推荐匹配的**分析指引型诊断规程（`ANALYSIS_GUIDE`）**。
2. **分阶段引导排查**：绑定规程后在普通 Agent 会话中按阶段（探针采证 → 假说与实验 → 症状复现 → 补丁与回归）推进；Agent 在自身执行环境中开展分析并提交观察与证据引用，平台记录阶段报告与人工审批，证据不足时暂停。
3. **案例归档与规程晋升**：将现象、调用链、证据、根因与修复方案沉淀为结构化案例，并通过后台作业提炼诊断规程草案，经人工确认后纳入规程库持续复用。[诊断规程说明](backend/app/domains/diagnosis_playbook/README.md)

## 更多实用能力

| 场景 | 对应能力 |
| --- | --- |
| 复用团队工程规范与方法 | Skills 仓库导入、目录编辑、版本 Diff 对比、风险分析评审，以及任务内运行时临时微调 |
| 检索历史任务与排障经验 | 默认基于 PostgreSQL 全文（`pg_jieba`）与向量（`pgvector`）混合检索任务、消息、案例与规程，可选 Elasticsearch |
| 追踪任务文档与交付产物 | 按工作区配置计划文档目录，展示相对初始快照新增/修改的 Markdown，支持 PDF / 幻灯片 / 表格等成果在线预览与 ZIP 导出 |
| 团队协作与外部集成 | 工作区角色与精细权限、邀请链接（`/join`）、OAuth 登录、站内通知、桌面提醒与 Webhook 联动 |
| 语音补充任务说明 | 聊天框内置语音转文字；构建时可选在线 API 供应商（百炼实时流式 / OpenAI 兼容）或桌面端离线识别（Sherpa-ONNX + SenseVoice-Small） |
| 作业队列与平台治理 | 统一持久化后台作业队列（支持租约、恢复与重跑）、配置中心动态管理 Agent / 搜索 / 语音连接与状态检测 |

## 开始使用

### 本机开发

准备 **Python 3.10+、Node.js 22.12+、PostgreSQL 18（`pg_jieba`、`pgvector`）、Redis 和 Git**。执行 AI 任务还需要配置至少一个可用 Agent（Claude Code / OpenCode / DSH）。

1. 按[后端启动指南](backend/README.md#首次启动)创建虚拟环境、配置数据库与 Redis、执行迁移并启动单进程 API。
2. 在新的终端启动前端：

   ```powershell
   cd frontend
   npm ci
   npm run dev
   ```

3. 打开 [本地页面](http://localhost:5173)，注册并登录。首个注册账号自动成为管理员；在系统配置中完成 Agent 连接校验后，即可创建工作区与第一个任务。

使用本机 Agent 资源、本地协同、任务浮窗或独立绘图板时，将 `npm run dev` 换为 `npm run dev:electron`。Tauri 2 开发、Windows 安装包构建与语音模式配置见[前端与桌面指南](frontend/README.md)。

### Docker 部署

按 [Docker 部署指南](deploy/docker/README.md)配置并启动 PostgreSQL 18、Redis、单进程 API 与 Nginx Web。默认访问 [本地 Web 服务](http://localhost:8080)；Agent 授权或远端服务连接需单独配置。

## 文档导航

| 文档 | 什么时候看 |
| --- | --- |
| [后端启动与开发](backend/README.md) | 首次安装、Agent 配置与扩展、托管工作区存储、远程节点、队列与排错 |
| [前端与桌面客户端](frontend/README.md) | Web / Electron / Tauri 2 开发、标签窗口、本地协同、打包与语音输入 |
| [Docker 部署](deploy/docker/README.md) | 启动整套容器服务、配置 Agent 连接、持久化卷与更新排错 |
| [全局搜索部署](deploy/search/README.md) | 配置 PostgreSQL 全文与向量混合检索、Elasticsearch、回填与恢复 |
| [诊断规程](backend/app/domains/diagnosis_playbook/README.md) | 案例晋升、分析指引（`ANALYSIS_GUIDE`）、分阶段审批流程与验证 |
| [OpenCode 真实恢复验收](backend/tests/live_opencode/README.md) | 验证 SSE 断流、进程重启与完整 HTTP 后端恢复（会调用真实服务） |
| [数据库迁移](backend/alembic/README.md) | 升级数据库结构或新增 Alembic 迁移脚本 |

## 当前边界

- **本机资源与本地协同依赖桌面端**：浏览器可使用服务器资源任务与云端差异审阅；使用本机 Agent 资源需通过桌面端并启用内网访问配置，见[本机 Agent 资源说明](backend/README.md#本机-agent-资源)。
- **本地协同适用范围**：仅支持 Agent 在服务器执行的研发任务，问题定位任务不支持；首次绑定需核对各仓库的初始提交且本地工作区无未提交改动。
- **诊断规程仅保留分析指引**：平台当前仅支持 `ANALYSIS_GUIDE` 分析指引与分阶段人工审批，由 Agent 在自身执行环境中开展分析并提交观察结果，不提供独立物理实验执行器。
- **部分知识模块仍在建设**：工作区资产中的「知识库」分区，以及知识中心下的业务知识、框架规范与运维百科为占位页面；成员工作负载、案例中心与诊断规程均已独立可用。
- **API 按单进程运行**：当前 API 仍存在进程内会话状态，不应直接增加 uvicorn worker 或容器副本；需要分离仓库与执行负载时，可按[服务端工作区存储](backend/README.md#服务端工作区存储)部署独立的 `workspace-agent` 节点。

技术栈：FastAPI / SQLAlchemy / Alembic、Vue 3 / TypeScript / Pinia、Electron / Tauri 2、PostgreSQL 18 / Redis。

许可证：[Apache License 2.0](LICENSE)。
