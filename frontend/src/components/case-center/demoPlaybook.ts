export const DEMO_PLAYBOOK_YAML = `apiVersion: troubleshooting/v1
kind: TroubleshootingPlaybook
metadata:
  id: service_error_guide
  version: '1.0.0'
  title: 服务异常排查规程
  taskType: DIAGNOSIS
match:
  symptoms: [请求失败, 响应超时]
execution:
  mode: ANALYSIS_GUIDE
stages:
  - id: probe
    objective: 采集本次异常的日志、请求标识和时间线，记录可追溯的证据。
  - id: hypothesize
    objective: 沿当前调用链提出多个可证伪的根因假说，列明支持证据和反证。
  - id: reproduce
    objective: 在 Agent 可用的环境中复现已确认的根因，保留执行输出和复现条件。
  - id: patch
    objective: 由 Agent 验证修复并运行相关回归，提交修复前后的结果供审核。
`
