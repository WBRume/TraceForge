import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { expect, it, vi } from 'vitest'
import zh from '@/locales/zh.json'
import WorkspaceGitOutput from './WorkspaceGitOutput.vue'

const get = vi.hoisted(() => vi.fn())
vi.mock('@/utils/api', () => ({ default: { get } }))
vi.mock('element-plus', () => ({ ElMessage: { success: vi.fn(), error: vi.fn() } }))

it('updates Git output independently, pauses when collapsed, and holds the final lines after cancellation', async () => {
  vi.useFakeTimers()
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  get.mockResolvedValueOnce({ data: { revision: '1', lines: ['Counting objects: 10%'] } })
  const wrapper = mount(WorkspaceGitOutput, {
    props: { jobId: 'create-job', status: 'RUNNING' },
    global: { plugins: [createI18n({ legacy: false, locale: 'zh', messages: { zh } })] },
  })
  try {
    await flushPromises()
    expect(wrapper.get('pre').text()).toContain('10%')
    get.mockResolvedValueOnce({ data: { revision: '2', lines: ['Receiving objects: 50%'] } })
    await vi.advanceTimersByTimeAsync(1500)
    expect(wrapper.get('pre').text()).toContain('50%')
    expect(get.mock.calls[1][1].params).toEqual({ after: '1' })

    await wrapper.get('button[aria-expanded]').trigger('click')
    await vi.advanceTimersByTimeAsync(3000)
    expect(get).toHaveBeenCalledTimes(2)
    get.mockResolvedValueOnce({ data: { revision: '3', lines: ['Workspace preparation stopped.'] } })
    await wrapper.setProps({ status: 'CANCELLED' })
    await flushPromises()
    await wrapper.get('button[aria-expanded]').trigger('click')
    expect(wrapper.get('pre').text()).toBe('Workspace preparation stopped.')
    await wrapper.findAll('button')[0].trigger('click')
    expect(writeText).toHaveBeenCalledWith('Workspace preparation stopped.')
    await vi.advanceTimersByTimeAsync(3000)
    expect(get).toHaveBeenCalledTimes(3)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  }
})
