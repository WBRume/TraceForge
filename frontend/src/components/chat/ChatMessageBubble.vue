<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  BookmarkIcon,
  Copy,
  Check,
  Undo2,
  Loader2,
} from '@/components/icons'
import DecisionMarkPopover from './DecisionMarkPopover.vue'
import DiagnosisResultCard from './DiagnosisResultCard.vue'
import ChatMessageContent from './ChatMessageContent.vue'
import { injectContextAnnotations } from '@/composables/chat/annotations/useContextAnnotations'
import { readMessageSelection } from '@/composables/chat/annotations/messageSelection'
import { diagnosisPayloadFromMessage } from '@/types/diagnosis'
import type { ChatDecisionPayload } from '@/composables/useChatDecision'
import { confirmationHistoryRecord, confirmationHistoryText } from '@/composables/chat/message/confirmationHistory'
import { steeringStatus } from '@/composables/chat/shared/messageIdentity'

const props = defineProps<{
  msg: Record<string, any>
  vm: any
}>()

const emit = defineEmits<{
  (event: 'undo-request', message: Record<string, any>): void
}>()

const { t } = useI18n()
const annotations = injectContextAnnotations()
function selectForAnnotation(event: MouseEvent | KeyboardEvent) {
  if (!annotations || msgRole.value !== 'assistant' || props.msg.streaming) return
  if (event instanceof KeyboardEvent && event.key === 'Escape') return
  const selection = readMessageSelection(event.currentTarget as HTMLElement, String(props.msg.id || ''))
  if (selection) annotations.select(selection, selection)
  else annotations.dismiss()
}

const isPopoverOpen = ref(false)

const isDiagnosisResult = computed(() => String(props.msg?.message_type || props.msg?.type || '') === 'diagnosis_result')
const imageScope = computed(() => ({
  workspaceId: String(props.vm.route?.params?.wsId ?? ''),
  taskId: String(props.vm.currentTask?.id || props.msg.task_id || ''),
}))

const diagnosisPayload = computed(() => {
  if (!isDiagnosisResult.value) return null
  return diagnosisPayloadFromMessage(props.msg)
})

const diagnosisStatus = computed(() => {
  const status = props.vm?.diagnosisResult?.status
  return status ? String(status) : 'DRAFT'
})

const diagnosisExtractedFromAi = computed(() => {
  const flag = props.vm?.diagnosisResult?.extracted_from_ai
  return flag === undefined ? true : Boolean(flag)
})

const msgRole = computed(() => String(props.msg?.role || '').toLowerCase())
const needsConfirmationContext = computed(() => {
  const meta = props.msg?.metadata
  if (!meta) return false
  const role = msgRole.value
  const question = role === 'assistant' ? meta.confirmation : undefined
  const resolution = role === 'assistant' ? meta.confirmation_resolution : undefined
  const interactionId = question?.interaction_id || resolution?.interaction_id || meta.interaction_id
  return Boolean(interactionId && (question || resolution || role === 'user'))
})
const relatedMessages = computed(() => (
  needsConfirmationContext.value ? (props.vm?.confirmationMessages ?? props.vm?.messages) : undefined
))
const displayContent = computed(() => {
  const content = String(props.msg?.content || '')
  return msgRole.value === 'assistant' && props.vm.currentTask?.task_meta_json?.diagnosis_playbook_guide
    ? content.replace(/```traceforge-sop[\s\S]*?(?:```|$)/g, '').trim() : content
})

function handleOpenPopover() {
  isPopoverOpen.value = true
}

// 气泡复制：AI / 人工消息均可一键复制会话内容
const canCopyMessage = computed(() => {
  if (isDiagnosisResult.value) return false
  if (msgRole.value !== 'user' && msgRole.value !== 'assistant') return false
  return Boolean(String(props.msg?.content || '').trim())
})

const canUndoMessage = computed(() => Boolean(props.vm?.canUndoMessage?.(props.msg)))
const isUndoingMessage = computed(() => String(props.vm?.undoingMessageId || '') === String(props.msg?.id || ''))
const showUndoAction = computed(() => !steeringStatus(props.msg) && (canUndoMessage.value || isUndoingMessage.value))
const canMarkDecision = computed(() => Boolean(props.vm?.canMarkMessageAsDecision?.(props.msg)))
const hasActionButtons = computed(() => Boolean(canCopyMessage.value || showUndoAction.value || canMarkDecision.value))
const actionSide = computed<'left' | 'right'>(() => (msgRole.value === 'user' ? 'left' : 'right'))
const isButtonsVisible = computed(() => (
  isPopoverOpen.value || copyState.value !== 'idle' || isUndoingMessage.value
))
const isActionsVisible = computed(() => (
  isButtonsVisible.value || Boolean(props.msg?.decision_id)
))

function handleUndoMessage() {
  if (!canUndoMessage.value || isUndoingMessage.value || Boolean(props.vm?.isUndoing)) return
  emit('undo-request', props.msg)
}

const copyState = ref<'idle' | 'done' | 'failed'>('idle')
let copyResetTimer: number | undefined

const copyTitle = computed(() => {
  if (copyState.value === 'done') return t('chat.copied')
  if (copyState.value === 'failed') return t('chat.copy_failed')
  return t('chat.copy')
})

async function writeClipboardText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 剪贴板 API 不可用时退回旧式复制
  }
  try {
    const textarea = document.createElement('textarea')
    textarea.value = text
    textarea.setAttribute('readonly', '')
    textarea.style.position = 'fixed'
    textarea.style.opacity = '0'
    document.body.appendChild(textarea)
    textarea.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(textarea)
    return ok
  } catch {
    return false
  }
}

async function handleCopyMessage() {
  if (!canCopyMessage.value || copyState.value === 'done') return
  const confirmation = confirmationHistoryRecord(props.msg, relatedMessages.value)
  const ok = await writeClipboardText(confirmation ? confirmationHistoryText(confirmation, t) : String(props.msg?.content || ''))
  copyState.value = ok ? 'done' : 'failed'
  window.clearTimeout(copyResetTimer)
  copyResetTimer = window.setTimeout(() => {
    copyState.value = 'idle'
  }, 1600)
}

onBeforeUnmount(() => {
  window.clearTimeout(copyResetTimer)
})

function handleClosePopover() {
  isPopoverOpen.value = false
}

async function handleSubmitDecision(payload: ChatDecisionPayload) {
  await props.vm.submitMessageDecision(props.msg.id, payload)
  isPopoverOpen.value = false
}

function handleSaveDiagnosis(payload: Record<string, any>) {
  props.vm.saveDiagnosisResult(payload, props.msg.id)
}

function handleExportDiagnosis(payload: Record<string, any>) {
  if (typeof props.vm.exportDiagnosisResult === 'function') {
    props.vm.exportDiagnosisResult(payload)
  }
}

function handleRegenerateDiagnosis() {
  if (typeof props.vm.generateDiagnosisSummary === 'function') {
    props.vm.generateDiagnosisSummary()
  }
}

function openDiagnosisCase(caseId: string) {
  props.vm.router.push(`/workspaces/${props.vm.route.params.wsId}/cases/${caseId}`)
}
</script>

<template>
  <ChatMessageContent
    @mouseup="selectForAnnotation"
    @keyup="selectForAnnotation"
    :msg="msg"
    :related-messages="relatedMessages"
    :author-label="vm.messageAuthorLabel(msg)"
    :time-label="vm.formatMessageTime(msg.created_at)"
    :content="displayContent"
    :is-expert="vm.isMessageWorkspaceExpert(msg)"
    :is-current-user="vm.isMessageFromCurrentUser(msg)"
    :highlighted="vm.highlightedMessageId === msg.id"
    :diagnosis-result="isDiagnosisResult"
    :image-scope="imageScope"
  >
    <template v-if="isDiagnosisResult && diagnosisPayload" #body>
      <!-- 问题定位结果：AI 会话反填的结构化卡片（对话内展示，替代独立面板） -->
      <DiagnosisResultCard
        :payload="diagnosisPayload"
        :playbook-provenance="msg.metadata?.playbook_provenance"
        :status="diagnosisStatus"
        :extracted-from-ai="diagnosisExtractedFromAi"
        :case-link="String(vm.diagnosisCaseLink || '')"
        :saving="Boolean(vm.diagnosisResultSaving)"
        :case-creating="Boolean(vm.diagnosisCaseCreating)"
        :summarizing="Boolean(vm.diagnosisSummarizing)"
        :adopted="Boolean(vm.isDiagnosisAdopted)"
        @save="handleSaveDiagnosis"
        @confirm="vm.createDiagnosisCase(false)"
        @open-case="openDiagnosisCase"
        @export="handleExportDiagnosis"
        @regenerate="handleRegenerateDiagnosis"
      />
    </template>
    <template #actions>
      <!-- Bubble Actions: 统一侧边底部对齐胶囊（用户贴左下外侧，AI 贴右下外侧），标记决策后位置不变 -->
      <div
        v-if="!msg.streaming && (hasActionButtons || msg.decision_id)"
        class="message-actions-row"
        :class="[
          `is-side-${actionSide}`,
          {
            'is-visible': isActionsVisible,
            'is-popover-open': isPopoverOpen,
          },
        ]"
      >
        <div
          v-if="hasActionButtons"
          class="message-actions-pill"
          :class="{ 'is-visible': isButtonsVisible }"
        >
          <button
            v-if="canCopyMessage"
            type="button"
            class="message-action-btn message-copy-btn"
            :class="{ 'is-done': copyState === 'done', 'is-failed': copyState === 'failed' }"
            :title="copyTitle"
            @click.stop="handleCopyMessage"
          >
            <Check v-if="copyState === 'done'" class="copy-icon" />
            <Copy v-else class="copy-icon" />
          </button>

          <button
            v-if="showUndoAction"
            type="button"
            class="message-action-btn message-undo-btn"
            :disabled="Boolean(vm.isUndoing)"
            :class="{ 'is-loading': isUndoingMessage, 'has-label': Boolean(msg.undo_operation_id) }"
            :aria-busy="isUndoingMessage"
            :aria-label="isUndoingMessage ? $t('chat.undo.in_progress') : $t(msg.undo_operation_id ? 'chat.undo.resume' : 'chat.undo.message')"
            :title="$t(msg.undo_operation_id ? 'chat.undo.resume' : 'chat.undo.message')"
            @click.stop="handleUndoMessage"
          >
            <Loader2 v-if="isUndoingMessage" class="undo-icon undo-spin" />
            <Undo2 v-else class="undo-icon" />
            <span v-if="msg.undo_operation_id">{{ $t('chat.undo.resume') }}</span>
          </button>

          <div class="decision-action-wrapper" v-if="canMarkDecision">
            <button
              type="button"
              class="message-action-btn message-decision-btn"
              :class="{ 'is-active': isPopoverOpen }"
              :title="$t('chat.decision.mark')"
              @click.stop="handleOpenPopover"
            >
              <BookmarkIcon class="decision-icon" />
            </button>

            <DecisionMarkPopover
              v-if="isPopoverOpen"
              :show="isPopoverOpen"
              :message="msg"
              :saving="vm.chatDecisionSaving"
              @close="handleClosePopover"
              @submit="handleSubmitDecision"
            />
          </div>
        </div>

        <span v-if="!canMarkDecision && msg.decision_id" class="message-decision-badge">
          <span class="decision-badge-icon-wrap" aria-hidden="true">
            <svg class="decision-badge-icon" viewBox="0 0 20 20" fill="currentColor">
              <path d="M5 4a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v13.2a.6.6 0 0 1-.95.49L10 14.8l-4.05 2.89A.6.6 0 0 1 5 17.2V4Z"/>
            </svg>
          </span>
          <span>{{ $t('chat.decision.marked') }}</span>
        </span>
      </div>
    </template>
  </ChatMessageContent>
</template>

<style scoped>
.message-actions-row {
  position: absolute;
  bottom: 2px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  z-index: 5;
}

.message-actions-row.is-popover-open {
  z-index: 35;
}

/* 用户消息贴气泡左下外侧；AI/系统消息贴气泡右下外侧，底部水平对齐 */
.message-actions-row.is-side-left {
  right: calc(100% + 10px);
  justify-content: flex-end;
}

.message-actions-row.is-side-right {
  left: calc(100% + 10px);
  flex-direction: row-reverse;
  justify-content: flex-end;
}

/* 12px 悬停桥接热区：避免鼠标离开气泡进入胶囊时触发闪烁消失 */
.message-actions-row.is-side-left::after,
.message-actions-row.is-side-right::after {
  content: '';
  position: absolute;
  top: -4px;
  bottom: -4px;
  width: 14px;
}

.message-actions-row.is-side-left::after {
  right: -12px;
}

.message-actions-row.is-side-right::after {
  left: -12px;
}

/* 统一操作胶囊：所有操作按钮保持统一高度、圆角与间距 */
.message-actions-pill {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 30px;
  box-sizing: border-box;
  padding: 3px;
  border-radius: 10px;
  background: #ffffff;
  border: 1px solid #e4e9f2;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.14s ease;
}

.message-wrapper:hover .message-actions-pill,
.message-wrapper:focus-within .message-actions-pill,
.message-actions-pill.is-visible {
  opacity: 1;
  pointer-events: auto;
}

.message-actions-row.is-side-left :deep(.decision-popover-container) {
  right: auto;
  left: 0;
}

.message-actions-row.is-side-left :deep(.popover-caret) {
  right: auto;
  left: 10px;
}

.message-actions-row.is-side-left :deep(.decision-popover) {
  transform-origin: top left;
}

.message-actions-row.is-side-right :deep(.decision-popover-container) {
  left: auto;
  right: 0;
}

.message-actions-row.is-side-right :deep(.popover-caret) {
  left: auto;
  right: 10px;
}

.message-actions-row.is-side-right :deep(.decision-popover) {
  transform-origin: top right;
}

@container chat-main (max-width: 560px) {
  .message-actions-row.is-side-left,
  .message-actions-row.is-side-right {
    position: static;
    margin-top: 6px;
    flex-direction: row;
  }
  .message-actions-row.is-side-left {
    align-self: flex-end;
    justify-content: flex-end;
  }
  .message-actions-row.is-side-right {
    align-self: flex-start;
    justify-content: flex-start;
  }
  .message-actions-row.is-side-left::after,
  .message-actions-row.is-side-right::after {
    display: none;
  }
  .message-actions-row.is-side-left :deep(.decision-popover-container) {
    left: auto;
    right: 0;
  }
  .message-actions-row.is-side-left :deep(.popover-caret) {
    left: auto;
    right: 10px;
  }
  .message-actions-row.is-side-left :deep(.decision-popover) {
    transform-origin: top right;
  }
  .message-actions-row.is-side-right :deep(.decision-popover-container) {
    right: auto;
    left: 0;
  }
  .message-actions-row.is-side-right :deep(.popover-caret) {
    right: auto;
    left: 10px;
  }
  .message-actions-row.is-side-right :deep(.decision-popover) {
    transform-origin: top left;
  }
}

@media (max-width: 639px) {
  .message-actions-row.is-side-left,
  .message-actions-row.is-side-right {
    position: static;
    margin-top: 6px;
    flex-direction: row;
  }
  .message-actions-row.is-side-left {
    align-self: flex-end;
    justify-content: flex-end;
  }
  .message-actions-row.is-side-right {
    align-self: flex-start;
    justify-content: flex-start;
  }
  .message-actions-row.is-side-left::after,
  .message-actions-row.is-side-right::after {
    display: none;
  }
  .message-actions-row.is-side-left :deep(.decision-popover-container) {
    left: auto;
    right: 0;
  }
  .message-actions-row.is-side-left :deep(.popover-caret) {
    left: auto;
    right: 10px;
  }
  .message-actions-row.is-side-left :deep(.decision-popover) {
    transform-origin: top right;
  }
  .message-actions-row.is-side-right :deep(.decision-popover-container) {
    right: auto;
    left: 0;
  }
  .message-actions-row.is-side-right :deep(.popover-caret) {
    right: auto;
    left: 10px;
  }
  .message-actions-row.is-side-right :deep(.decision-popover) {
    transform-origin: top left;
  }
}

.decision-action-wrapper {
  position: relative;
  display: inline-flex;
}

.message-action-btn,
.message-decision-badge,
.message-decision-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  border-radius: 7px;
  font-size: 0.65rem;
  font-weight: 700;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.message-action-btn {
  width: 22px;
  height: 22px;
  border: 0;
  background: transparent;
  color: #64748b;
  padding: 0;
  cursor: pointer;
}

.message-undo-btn.has-label {
  width: auto;
  padding: 0 7px;
  white-space: nowrap;
}

.message-action-btn:hover:not(:disabled) {
  color: #334155;
  background: #f1f5f9;
}

.message-action-btn:disabled {
  cursor: wait;
  opacity: 0.8;
}

.message-undo-btn:hover:not(:disabled) {
  background: #fef3c7;
  color: #d97706;
}

.message-copy-btn:hover,
.message-copy-btn.is-done {
  background: #dcfce7;
  color: #16a34a;
}

.message-copy-btn.is-failed {
  background: #fee2e2;
  color: #dc2626;
}

.copy-icon,
.undo-icon,
.decision-icon {
  width: 13px;
  height: 13px;
}

.undo-spin {
  animation: undo-spin 0.9s linear infinite;
}

@keyframes undo-spin {
  to { transform: rotate(360deg); }
}

.message-decision-btn:hover,
.message-decision-btn.is-active {
  background: #dbeafe;
  color: #2563eb;
}

.message-decision-badge {
  height: 30px;
  box-sizing: border-box;
  border-radius: 10px;
  padding: 0 10px 0 6px;
  gap: 6px;
  border: 1px solid #e4e9f2;
  background: #ffffff;
  color: #334155;
  font-size: 0.72rem;
  font-weight: 600;
  white-space: nowrap;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
}

.decision-badge-icon-wrap {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: 6px;
  background: #ecfdf5;
  color: #059669;
  flex-shrink: 0;
}

.decision-badge-icon {
  width: 11px;
  height: 11px;
}

</style>
