import { ref, watch, type Ref } from 'vue'
import api from '@/utils/api'

type Output = { revision: string; lines: string[] | null }

export function useWorkspaceGitOutput(jobId: Ref<string>, active: Ref<boolean>, expanded: Ref<boolean>) {
  const lines = ref<string[]>([])
  const failed = ref(false)
  let currentId = ''
  let revision = ''
  let readFinal = false

  watch([jobId, active, expanded], ([id, running, open], _previous, onCleanup) => {
    if (id !== currentId) {
      currentId = id
      revision = ''
      readFinal = false
      lines.value = []
      failed.value = false
    }
    if (!id || (running && !open) || (!running && readFinal)) return

    const controller = new AbortController()
    let loading = false
    const load = async () => {
      if (loading) return
      loading = true
      try {
        const { data } = await api.get<Output>(`/queue/jobs/provision/${encodeURIComponent(id)}/output`, {
          params: { after: revision },
          signal: controller.signal,
          timeout: 6500,
        })
        if (controller.signal.aborted) return
        if (data.lines) lines.value = data.lines
        revision = data.revision || revision
        failed.value = false
        if (!running) readFinal = true
      } catch {
        if (!controller.signal.aborted) failed.value = true
      } finally {
        loading = false
      }
    }

    void load()
    const timer = running ? window.setInterval(() => { void load() }, 1500) : undefined
    onCleanup(() => {
      controller.abort()
      if (timer !== undefined) window.clearInterval(timer)
    })
  }, { immediate: true })

  return { lines, failed }
}
