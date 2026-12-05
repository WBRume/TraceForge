<script setup lang="ts">
import { computed, ref, toRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import { useWorkspaceGitOutput } from '@/composables/queue/useWorkspaceGitOutput'
import type { QueueStatus } from '@/types/queue'

const props = defineProps<{ jobId: string; status: QueueStatus }>()
const { t } = useI18n()
const expanded = ref(true)
const terminal = ref<HTMLElement | null>(null)
const follow = ref(true)
const active = computed(() => ['PENDING', 'RUNNING', 'TERMINATING', 'ORPHANED'].includes(props.status))
const { lines, failed } = useWorkspaceGitOutput(toRef(props, 'jobId'), active, expanded)
const output = computed(() => lines.value.join('\n'))
const terminalId = computed(() => `workspace-git-output-${props.jobId}`)

function updateFollow() {
  const node = terminal.value
  if (node) follow.value = node.scrollHeight - node.scrollTop - node.clientHeight < 24
}

watch([terminal, output, failed], () => {
  const node = terminal.value
  if (follow.value && node) node.scrollTop = node.scrollHeight
}, { flush: 'post' })

async function copy() {
  try {
    await navigator.clipboard.writeText(output.value)
    ElMessage.success(t('queue_ops.git_output.copied'))
  } catch {
    ElMessage.error(t('queue_ops.git_output.copy_failed'))
  }
}
</script>

<template>
  <section class="git-output" :aria-label="t('queue_ops.git_output.title')">
    <header class="git-output-header">
      <h2>{{ t('queue_ops.git_output.title') }}</h2>
      <div class="git-output-actions">
        <button type="button" :disabled="!output" @click="copy">{{ t('queue_ops.git_output.copy') }}</button>
        <button type="button" :aria-expanded="expanded" :aria-controls="terminalId" @click="expanded = !expanded">
          {{ t(expanded ? 'queue_ops.git_output.collapse' : 'queue_ops.git_output.expand') }}
        </button>
      </div>
    </header>
    <div v-if="expanded" :id="terminalId" class="git-output-body">
      <p v-if="failed" role="status">{{ t('queue_ops.git_output.load_failed') }}</p>
      <pre v-if="output" ref="terminal" tabindex="0" :aria-label="t('queue_ops.git_output.title')"
        @scroll.passive="updateFollow">{{ output }}</pre>
      <p v-else-if="!failed" role="status">
        {{ t(active ? 'queue_ops.git_output.waiting' : 'queue_ops.git_output.empty') }}
      </p>
    </div>
  </section>
</template>

<style scoped>
.git-output {
  min-width: 0;
  margin-bottom: 24px;
  border: 1px solid #253148;
  border-radius: 16px;
  background: #111827;
  color: #e6edf7;
  box-shadow: 0 8px 22px rgb(15 23 42 / 8%);
}

.git-output-header,
.git-output-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.git-output-header {
  justify-content: space-between;
  padding: 12px 16px;
}

.git-output-header h2 {
  margin: 0;
  font-size: 14px;
  color: inherit;
}

.git-output-actions button {
  padding: 3px 8px;
  border: 1px solid #47556d;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.git-output-actions button:disabled {
  opacity: 0.55;
  cursor: default;
}

.git-output-body {
  display: flex;
  flex-direction: column;
  box-sizing: border-box;
  block-size: min(17.25rem, 40vh);
  border-top: 1px solid #253148;
}

.git-output-body pre,
.git-output-body p {
  margin: 0;
  padding: 12px 16px;
}

.git-output-body pre {
  flex: 1;
  min-height: 0;
  overflow: auto;
  scrollbar-gutter: stable;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: 12px/1.6 var(--app-font-mono, monospace);
}

.git-output-body p {
  flex-shrink: 0;
  color: #bac7d8;
  font-size: 12px;
}
</style>
