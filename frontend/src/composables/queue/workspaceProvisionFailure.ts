import type { WorkspaceProvisionFailure } from '@/types/queue'

type Translate = (key: string, named?: Record<string, unknown>) => string

const failureKeys: Record<string, string> = {
  WORKSPACE_QUEUE_TIMEOUT: 'queue_timeout',
  WORKSPACE_REPO_LOCK_TIMEOUT: 'lock_timeout',
  WORKSPACE_RESOURCE_BUSY: 'busy',
  WORKSPACE_AGENT_REPLY_TIMEOUT: 'receipt_timeout',
  WORKSPACE_OPERATION_UNCONFIRMED: 'unconfirmed',
  WORKSPACE_AGENT_CONNECT_TIMEOUT: 'node_connect_timeout',
  WORKSPACE_AGENT_READ_TIMEOUT: 'node_timeout',
  WORKSPACE_AGENT_UNREACHABLE: 'node_unreachable',
  WORKSPACE_AGENT_INVALID_RESPONSE: 'node_response',
  WORKSPACE_AGENT_AUTH_FAILED: 'node_auth',
  WORKSPACE_AGENT_MISMATCH: 'node_config',
  WORKSPACE_RESULT_INCOMPLETE: 'incomplete',
  WORKSPACE_PATH_CONFLICT: 'path_conflict',
  WORKSPACE_DISK_FULL: 'disk_full',
  WORKSPACE_STORAGE_ACCESS: 'storage_access',
  WORKSPACE_STORAGE_FAILED: 'storage',
  WORKSPACE_INVALID_REQUEST: 'invalid',
  GIT_CLONE_TIMEOUT: 'clone_timeout',
  GIT_FETCH_TIMEOUT: 'fetch_timeout',
  GIT_CHECKOUT_TIMEOUT: 'checkout_timeout',
  GIT_OPERATION_TIMEOUT: 'git_timeout',
  GIT_CLONE_IDLE_TIMEOUT: 'clone_idle',
  GIT_FETCH_IDLE_TIMEOUT: 'fetch_idle',
  GIT_CHECKOUT_IDLE_TIMEOUT: 'checkout_idle',
  GIT_OPERATION_IDLE_TIMEOUT: 'git_idle',
  GIT_AUTH_FAILED: 'git_auth',
  GIT_REPOSITORY_NOT_FOUND: 'git_repository',
  GIT_REF_NOT_FOUND: 'git_ref',
  GIT_REMOTE_UNREACHABLE: 'git_network',
  GIT_REMOTE_MISMATCH: 'git_remote',
  GIT_LFS_UNSUPPORTED: 'git_lfs',
  GIT_SUBMODULE_UNSUPPORTED: 'git_submodule',
  GIT_UNSAFE_SYMLINK: 'git_symlink',
  GIT_UNAVAILABLE: 'git_unavailable',
  GIT_OPERATION_FAILED: 'git_error',
}

const prefix = 'workspaces.queue.workspace_failure'

export function awaitsWorkspaceResult(failure?: WorkspaceProvisionFailure | null): boolean {
  return failure?.code === 'WORKSPACE_AGENT_REPLY_TIMEOUT' || failure?.code === 'WORKSPACE_OPERATION_UNCONFIRMED'
}

export function workspaceFailureText(failure: WorkspaceProvisionFailure, t: Translate) {
  const key = failureKeys[failure.code] || 'unknown'
  const awaiting = awaitsWorkspaceResult(failure)
  return {
    title: t(`${prefix}.reasons.${key}.title`),
    message: key === 'invalid' || key === 'unknown' ? failure.message : t(`${prefix}.reasons.${key}.message`),
    subject: failure.repository && failure.branch
      ? t(`${prefix}.repository_branch`, { repository: failure.repository, branch: failure.branch })
      : failure.repository || '',
    duration: failure.timeout_seconds != null ? t(`${prefix}.duration`, { seconds: failure.timeout_seconds }) : '',
    awaiting,
  }
}
