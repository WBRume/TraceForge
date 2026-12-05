import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { describe, expect, it, vi } from 'vitest'
import zh from '@/locales/zh.json'
import OpsQueueDetailView from './OpsQueueDetailView.vue'

const fetchQueueJob = vi.hoisted(() => vi.fn())

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { source: 'provision', jobId: 'create-job' } }),
  useRouter: () => ({}),
}))
vi.mock('@/stores/provisioning', () => ({ useProvisioningStore: () => ({}) }))
vi.mock('@/stores/workspace', () => ({
  useWorkspaceStore: () => ({ workspaces: [], fetchWorkspaces: async () => undefined }),
}))
vi.mock('@/composables/queue/queueJobOperations', () => ({ fetchQueueJob }))
vi.mock('@/utils/api', () => ({ default: { get: async () => ({ data: { revision: '', lines: null } }) } }))

describe('workspace creation diagnostics', () => {
  it('keeps the current cards visible during a transient poll failure', async () => {
    vi.useFakeTimers()
    const snapshot = {
      source: 'provision', job_type: 'CREATE_WORKSPACE', job_id: 'create-job', status: 'RUNNING',
      stage: 'MATERIALIZE_REPOS', progress: 40, version: 1, actions: { can_stop: true },
    }
    fetchQueueJob.mockResolvedValueOnce(snapshot)
      .mockRejectedValueOnce({ isAxiosError: true, response: { status: 503 } })
      .mockResolvedValueOnce({ ...snapshot, progress: 75, version: 2 })
      .mockRejectedValueOnce({ isAxiosError: true, response: { status: 403 } })
    const wrapper = mount(OpsQueueDetailView, {
      global: { plugins: [createI18n({ legacy: false, locale: 'zh', messages: { zh } })] },
    })
    try {
      await flushPromises()
      const card = wrapper.get('.hero-card').element
      await vi.advanceTimersByTimeAsync(1500)
      expect(wrapper.get('.hero-card').element).toBe(card)
      expect(wrapper.get('.progress-text').text()).toBe('40%')
      await vi.advanceTimersByTimeAsync(1500)
      expect(wrapper.get('.progress-text').text()).toBe('75%')
      await vi.advanceTimersByTimeAsync(1500)
      expect(wrapper.find('.hero-card').exists()).toBe(false)
      expect(wrapper.get('.error-panel').isVisible()).toBe(true)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it.each([
    ['WORKSPACE_AGENT_REPLY_TIMEOUT', '等待执行节点回执超时', '结果待确认', '继续此操作', 285, 'status'],
    ['GIT_CLONE_TIMEOUT', 'Git 克隆超时', '已失败', '重试', 900, 'alert'],
    ['GIT_AUTH_FAILED', 'Git 仓库认证失败', '已失败', '重试', null, 'alert'],
    ['GIT_REF_NOT_FOUND', '找不到所选分支或标签', '已失败', '重试', null, 'alert'],
  ])('presents %s in the original preparation stage', async (code, title, status, action, seconds, role) => {
    fetchQueueJob.mockResolvedValue({
      source: 'provision', job_type: 'CREATE_WORKSPACE', job_id: 'create-job', status: 'FAILED', stage: 'FAILED',
      progress: 40, error_message: 'Old raw error string', actions: { can_retry: true },
      failure: {
        code, stage: 'MATERIALIZE_REPOS', timeout_seconds: seconds,
        repository: 'dsh', branch: 'master', operation_id: 'original-operation',
      },
    })
    const wrapper = mount(OpsQueueDetailView, {
      global: { plugins: [createI18n({ legacy: false, locale: 'zh', messages: { zh } })] },
    })
    try {
      await flushPromises()
      const notice = wrapper.get(`.hero-message[role="${role}"]`)
      expect(notice.text()).toContain(title)
      expect(notice.text()).toContain('仓库 dsh · 分支或标签 master')
      if (seconds !== null) expect(notice.text()).toContain(`时限 ${seconds} 秒`)
      expect(wrapper.get('.hero-stage').text()).toBe('准备工作区仓库')
      expect(wrapper.get('.queue-status-hero').text()).toBe(status)
      expect(wrapper.get('button.btn-warning').text()).toBe(action)
      expect(wrapper.get('.trace-card').text()).toContain('original-operation')
      expect(wrapper.text()).not.toContain('Old raw error string')
    } finally {
      wrapper.unmount()
    }
  })
})
