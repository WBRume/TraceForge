import { effectScope, ref } from 'vue'
import { ElMessage } from 'element-plus'
import type { Router } from 'vue-router'
import { expect, it, vi } from 'vitest'
import api from '@/utils/api'
import { useDiagnosis } from '../diagnosis/useDiagnosis'
import { useChatJobs } from '../jobs/useChatJobs'

vi.mock('vue-i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }))
vi.mock('element-plus', () => ({ ElMessage: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/utils/api', () => ({ default: { post: vi.fn(), get: vi.fn() } }))
vi.mock('@/composables/useMarkdownExport', () => ({ useMarkdownExport: () => ({}) }))

it('stops waiting for an interrupted summary and applies its REST version after a WebSocket update', async () => {
  vi.useFakeTimers()
  const scope = effectScope()
  try {
    vi.mocked(api.post).mockResolvedValueOnce({ data: { job_id: 'summary' } })
    vi.mocked(api.get)
      .mockResolvedValueOnce({ data: { status: 'INTERRUPTED', version: 7, error_message: 'Worker closed' } })
      .mockResolvedValueOnce({ data: null })
      .mockResolvedValueOnce({ data: { items: [] } })

    const { diagnosis, jobs } = scope.run(() => {
      const jobs = useChatJobs({
        getWorkspaceId: () => 'workspace', getTaskId: () => 'task',
        getSignal: () => undefined, onLoaded: () => true,
      })
      const diagnosis = useDiagnosis({
        getWorkspaceId: () => 'workspace',
        currentTask: ref({ id: 'task', task_type: 'DIAGNOSIS' }),
        currentWorkspace: ref(null),
        activeChatJobs: jobs.activeChatJobs,
        ingestJob: (job) => { if (jobs.upsert(job)) diagnosis.onJobUpdate(job) },
        findMessage: () => undefined,
        router: {} as Router,
      })
      return { diagnosis, jobs }
    })!

    const summary = diagnosis.generateDiagnosisSummary()
    await vi.advanceTimersByTimeAsync(0)
    jobs.upsert({
      ...jobs.activeChatJobs.value.summary!, version: 6, status: 'ORPHANED',
    })
    expect(diagnosis.diagnosisSummarizing.value).toBe(true)

    await vi.advanceTimersByTimeAsync(2000)
    await expect(summary).resolves.toBe(true)
    expect(jobs.activeChatJobs.value.summary).toBeUndefined()
    expect(diagnosis.diagnosisSummarizing.value).toBe(false)
    expect(ElMessage.error).toHaveBeenCalledWith('diagnosis.summary_interrupted Worker closed')

    await vi.advanceTimersByTimeAsync(8000)
    const statusRequests = vi.mocked(api.get).mock.calls.filter(([url]) => url.endsWith('/diagnosis-summary/summary'))
    expect(statusRequests).toHaveLength(1)
  } finally {
    scope.stop()
    vi.useRealTimers()
  }
})
