<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, provide, proxyRefs, ref, useTemplateRef, watch } from 'vue'
import AnnotationPopover from '@/components/chat/annotations/AnnotationPopover.vue'
import { contextAnnotationsKey } from '@/composables/chat/annotations/useContextAnnotations'
import { formatAnnotationMessage } from '@/composables/chat/annotations/contextAnnotations'
import { ChevronDown, Loader2, MessageSquare } from '@/components/icons'
import ConfirmActionModal from '@/components/ConfirmActionModal.vue'
import ChatExecutionInput from '@/components/chat/ChatExecutionInput.vue'
import PreInputPanel from '@/components/chat/PreInputPanel.vue'
import ApplyPatchDrawer from '@/components/local-agent/ApplyPatchDrawer.vue'
import CollaborationInputStatus from '@/components/collaboration/CollaborationInputStatus.vue'
import CollaborationLeaveDialog from '@/components/collaboration/CollaborationLeaveDialog.vue'
import TaskSessionShareDialog from '@/components/chat/TaskSessionShareDialog.vue'
import TaskDetailDialog from '@/components/task-detail/TaskDetailDialog.vue'
import ShareSuggestionPanel from '@/components/chat/ShareSuggestionPanel.vue'
import TaskSkillsDrawer from '@/components/chat/TaskSkillsDrawer.vue'
import ContextWindowDrawer from '@/components/chat/context-window/ContextWindowDrawer.vue'
import TaskSidebar from '@/components/chat/sections/TaskSidebar.vue'
import SessionHeader from '@/components/chat/sections/SessionHeader.vue'
import SpecBootstrapTip from '@/components/chat/sections/SpecBootstrapTip.vue'
import PinnedCardsArea from '@/components/chat/sections/PinnedCardsArea.vue'
import HitlInteractionCard from '@/components/chat/sections/HitlInteractionCard.vue'
import ChatHistoryPanel from '@/components/chat/sections/ChatHistoryPanel.vue'
import AgentSessionNotice from '@/components/chat/sections/AgentSessionNotice.vue'
import VerificationActions from '@/components/chat/sections/VerificationActions.vue'
import InitializeTaskModal from '@/components/chat/sections/InitializeTaskModal.vue'
import StartTaskModal from '@/components/chat/sections/StartTaskModal.vue'
import SpecSidebar from '@/components/chat/sections/spec/SpecSidebar.vue'
import { useChatViewModel } from '@/composables/chat/useChatViewModel'
import { useAutoHideHeader } from '@/composables/chat/useAutoHideHeader'
import { useShareFlows } from '@/composables/chat/share/useShareFlows'
import { useDiagnosisPlaybook } from '@/composables/chat/diagnosis/useDiagnosisPlaybook'
import DiagnosisSopLayout from '@/components/chat/diagnosis-playbook/DiagnosisSopLayout.vue'
import { useGuideSession } from '@/composables/chat/diagnosis/useGuideSession'
import { consumeCollaborationIntent } from '@/components/task-create/lib/localCollaborationIntent'
import { useWorkspaceTabTitle } from '@/desktop/workspaceTabs'
import { isCanvasRoute } from '@/router/workspaceAssetPresentation'

const NewTaskModal = defineAsyncComponent(() => import('@/components/task-create/NewTaskModal.vue'))
const ChatCliWorkbench = defineAsyncComponent(() => import('@/components/chat/terminal/ChatCliWorkbench.vue'))
const TaskCloseoutPanel = defineAsyncComponent(() => import('@/components/chat/task-closeout/TaskCloseoutPanel.vue'))
const TaskRequirementLinkDrawer = defineAsyncComponent(() => import('@/components/chat/task-rail/TaskRequirementLinkDrawer.vue'))

/**
 * 任务会话工作台（路由级组合面）：三栏布局装配 + 弹窗宿主。
 * 各区块的状态与编排分布在 components/chat/sections/* 与
 * composables/chat/* 域模块中；本组件只做装配、局部装配态（抽屉开关、
 * 撤销确认流）与跨区块事件桥接。
 */
const rawVm = useChatViewModel()
provide(contextAnnotationsKey, rawVm.annotations)
const vm = proxyRefs(rawVm)
const inAssetCanvas = computed(() => isCanvasRoute(vm.route))
useWorkspaceTabTitle(() => vm.currentTask?.id === vm.route.params.taskId ? vm.currentTask?.name : undefined)
// 向上回看历史时自动收起工具栏，滚动回到底部再展开
const { hidden: headerHidden, reveal: revealHeader } = useAutoHideHeader({
  container: computed(() => vm.chatWorkbenchMode === 'cli'
    ? rawVm.terminalContainer.value
    : rawVm.chatContainer.value),
  resetKey: () => [rawVm.currentTask.value?.id, rawVm.chatWorkbenchMode.value],
})
const headerRecall = useTemplateRef<HTMLElement>('headerRecall')
let cachedRecallBounds: { top: number; bottom: number } | null = null
const clearRecallBounds = () => { cachedRecallBounds = null }
watch([headerHidden, () => vm.currentTask?.id, () => vm.chatWorkbenchMode], clearRecallBounds)
function recallHeaderOnHover(event: PointerEvent) {
  if (!headerHidden.value || event.pointerType === 'touch' || event.buttons || vm.isUndoing || vm.initializingTask) return
  let bounds = cachedRecallBounds
  if (!bounds) {
    const rect = headerRecall.value?.getBoundingClientRect()
    if (!rect || rect.bottom <= rect.top) return
    bounds = { top: rect.top, bottom: rect.bottom }
    cachedRecallBounds = bounds
  }
  if (event.clientY >= bounds.top && event.clientY < bounds.bottom) revealHeader()
}
const playbook = proxyRefs(useDiagnosisPlaybook({
  workspaceId: () => String(rawVm.route.params.wsId || ''),
  taskId: () => String(rawVm.currentTask.value?.id || ''),
  enabled: () => rawVm.currentTask.value?.task_type === 'DIAGNOSIS' && Boolean(rawVm.currentTask.value?.task_meta_json?.playbook_run_id),
  eligible: () => rawVm.currentTask.value?.task_type === 'DIAGNOSIS',
}))
const guideSession = proxyRefs(useGuideSession({
  workspaceId: () => String(rawVm.route.params.wsId || ''), taskId: () => String(rawVm.currentTask.value?.id || ''),
  enabled: () => Boolean(rawVm.currentTask.value?.task_meta_json?.diagnosis_playbook_guide),
  sessionGeneration: () => Number(rawVm.currentTask.value?.session_generation || 0),
}))
rawVm.registerPlaybookEvent((type, payload) => { playbook.onEvent(type, payload); guideSession.onEvent(type, payload) })
const sopEnabled = computed(() => Boolean(vm.currentTask?.task_meta_json?.diagnosis_playbook_guide || vm.currentTask?.task_meta_json?.playbook_run_id))
// SOP 三栏较挤，任务列表默认收起；用户选择持久化，跨任务与会话保持
const SOP_TASKLIST_KEY = 'sdd_sop_tasklist_expanded'
const showSopTasks = ref(localStorage.getItem(SOP_TASKLIST_KEY) === '1')
const toggleSopTasks = () => {
  showSopTasks.value = !showSopTasks.value
  localStorage.setItem(SOP_TASKLIST_KEY, showSopTasks.value ? '1' : '0')
}

// 快捷键 [ 切换任务列表；输入控件聚焦时不劫持按键
const handleGlobalKeydown = (event: KeyboardEvent) => {
  if (event.key !== '[' || !sopEnabled.value) return
  const target = event.target as HTMLElement | null
  if (target?.closest('input, textarea, select, [contenteditable="true"]')) return
  event.preventDefault()
  toggleSopTasks()
}
onMounted(() => {
  window.addEventListener('keydown', handleGlobalKeydown)
  window.addEventListener('resize', clearRecallBounds)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  window.removeEventListener('resize', clearRecallBounds)
})
const retryDiagnosis = () => {
  guideSession.reload()
  playbook.reload()
}
const investigate = (text: string) => {
  if (vm.isChatLocked || vm.engineRunning) return
  if (vm.chatInput?.trim()) { vm.chatInput += '\n\n' + text; return }
  vm.chatInput = text
  void vm.sendChat()
}

// ── 视图装配态 ──
const showApplyPatchDrawer = ref(false)
watch(() => vm.currentTask?.id, () => { showApplyPatchDrawer.value = false })
watch(() => [vm.currentTask?.id, vm.isTaskProvisioning, vm.collaboration?.state.value?.repositories], () => {
  const repositories = vm.collaboration?.state.value?.repositories
  if (vm.currentTask?.execution_location !== 'SERVER' || vm.isTaskProvisioning || !repositories?.length || repositories.some(repo => !repo.base_commit_sha)) return
  if (consumeCollaborationIntent(String(vm.route.params.wsId || ''), vm.currentTask.id)) showApplyPatchDrawer.value = true
})
const showTaskDetails = ref(false)
watch(() => vm.currentTask?.id, () => { showTaskDetails.value = false })
const showRequirementLinkDrawer = ref(false)
watch(() => vm.currentTask?.id, () => { showRequirementLinkDrawer.value = false })
const preInputMode = ref(false)
const chatInputRef = ref<any>(null)

// ── 任务会话分享：弹窗 + 待采纳输入面板 ──
const {
  sessionShares,
  shareSuggestions,
  showShareDialog,
  justCreatedShare,
  suggestionPanelOpen,
  adoptingSuggestion,
  openShareDialog,
  handleCreateShare,
  handleRevokeShare,
  closeShareDialog,
  handleAdoptSuggestion,
  confirmAdoptAppend,
  confirmAdoptReplace,
  cancelAdoptChoice,
  handleEditSuggestion,
  handleDismissSuggestion,
} = useShareFlows({
  getWorkspaceId: () => String(rawVm.route.params.wsId || ''),
  getTaskId: () => String(rawVm.currentTask.value?.id || ''),
  getChatDraft: () => String(rawVm.chatInput.value || ''),
  setChatDraft: (content) => { rawVm.chatInput.value = content },
})

// 分享建议 WS nudge → 建议域刷新（事件驱动，替代定时轮询）
rawVm.registerShareSuggestionNudge(() => {
  shareSuggestions.handleSuggestionNudge()
})

// ── 撤销确认流：先确认，再交给消息动作域执行 ──
const pendingUndoMessage = ref<Record<string, any> | null>(null)

const handleUndoRequest = (message: Record<string, any>) => {
  if (rawVm.isUndoing.value || !rawVm.canUndoMessage(message)) return
  pendingUndoMessage.value = message
}

const cancelUndoConfirmation = () => {
  if (rawVm.isUndoing.value) return
  pendingUndoMessage.value = null
}

const confirmUndoMessage = async () => {
  const message = pendingUndoMessage.value
  if (!message || rawVm.isUndoing.value) return
  // Close the confirmation layer before the async provider/worktree restore starts.
  // The chat-main busy overlay then becomes visible immediately.
  pendingUndoMessage.value = null
  try {
    await rawVm.undoMessage(message)
  } catch {
    // undoMessage owns user-facing error handling; keep this callback rejection-free.
  }
}

const pendingAnnotationPreInputs = new Map<string, { content: string; snapshot: ReturnType<typeof rawVm.annotations.snapshot> }>()
watch(rawVm.activePreInput, (preInput) => {
  if (!preInput) return
  const key = `${rawVm.route.params.wsId}:${preInput.task_id}`
  const pending = pendingAnnotationPreInputs.get(key)
  if (pending && preInput.main_text === pending.content) {
    rawVm.annotations.consume(pending.snapshot)
    pendingAnnotationPreInputs.delete(key)
  }
})
const handleStartPreInput = (payload: {
  main_text: string
  mentioned_user_ids: string[]
  edit_permission: 'ALL' | 'MENTIONED' | 'EXPERTS' | 'NONE'
  wait_seconds: number
}) => {
  const annotations = rawVm.annotations.snapshot()
  const content = formatAnnotationMessage(payload.main_text, annotations.items)
  const ok = rawVm.startPreInput({ ...payload, main_text: content })
  if (ok) {
    if (annotations.items.length) pendingAnnotationPreInputs.set(annotations.key, { content, snapshot: annotations })
    preInputMode.value = false
    vm.chatInput = ''
    chatInputRef.value?.resetPreInputForm?.()
  }
}

// 切换任务会话时退出协作预输入模式，并撤销中的确认层
watch(
  () => vm.currentTask?.id,
  () => {
    preInputMode.value = false
    pendingUndoMessage.value = null
  },
)
</script>
<template>
  <AnnotationPopover />
  <CollaborationLeaveDialog :controller="vm.collaboration" :guard="vm.collaborationLeave" />
  <div class="chat-layout">
    <!-- Left Sidebar: Task List（SOP 模式下可折叠，宽位动画由 .is-collapsed 驱动） -->
    <TaskSidebar
      v-if="!inAssetCanvas"
      :class="{ 'is-collapsed': sopEnabled && !showSopTasks }"
      :aria-hidden="sopEnabled && !showSopTasks ? 'true' : undefined"
      :vm="vm"
      :list-container-ref="rawVm.taskListContainer"
    />

    <!-- Center: Chat + Pinned Cards -->
    <section
      class="chat-main"
      :class="{ 'is-session-busy': vm.isUndoing || vm.initializingTask, 'is-sop': sopEnabled, 'is-cli': vm.chatWorkbenchMode === 'cli' }"
      :aria-busy="vm.isUndoing || vm.initializingTask"
      v-if="vm.currentTask"
      @pointermove.capture.passive="recallHeaderOnHover"
    >
      <!-- 用工具栏原来的高度判断悬停，让消息仍能接收滚动和点击；v-show 避免滑动时频繁增删节点。 -->
      <div
        v-show="headerHidden"
        ref="headerRecall"
        class="chat-header-recall"
        data-testid="chat-header-recall"
        aria-hidden="true"
      />
      <SessionHeader
        :vm="vm"
        :show-tasklist-toggle="sopEnabled && !inAssetCanvas"
        :tasklist-visible="showSopTasks"
        :collapsed="headerHidden"
        @toggle-tasklist="toggleSopTasks"
        @share="openShareDialog"
        @task-details="showTaskDetails = true"
        @open-apply-patch="showApplyPatchDrawer = true"
        @link-requirement="showRequirementLinkDrawer = true"
      />

      <TaskDetailDialog
        v-model="showTaskDetails"
        :workspace-id="String(vm.route.params.wsId || '')"
        :task-id="vm.currentTask.id"
      />

      <div
        v-if="vm.isUndoing || vm.initializingTask"
        class="session-operation-overlay"
        role="status"
        aria-live="polite"
        aria-busy="true"
      >
        <div class="session-operation-card">
          <svg class="session-operation-progress-ring" viewBox="0 0 48 48" aria-hidden="true">
            <circle class="session-operation-progress-track" cx="24" cy="24" r="18" pathLength="100" />
            <circle class="session-operation-progress-path" cx="24" cy="24" r="18" pathLength="100" />
          </svg>
          <span class="session-operation-copy">{{ vm.initializingTask ? $t('chat.initializing_session') : $t('chat.undo.in_progress') }}</span>
        </div>
      </div>

      <SpecBootstrapTip :vm="vm" />

      <template v-if="vm.chatWorkbenchMode === 'platform'">
      <DiagnosisSopLayout :enabled="sopEnabled" :guide="guideSession.state" :run="playbook.run as any"
        :busy="guideSession.busy || playbook.busy || vm.isChatLocked" :running="!vm.suggestionOnly && vm.engineRunning" :error="guideSession.error || playbook.error"
        :tail="playbook.tail" :can-continue="playbook.canContinue" :agent-text="playbook.agentText"
        @guide-command="guideSession.command" @command="playbook.command" @investigate="investigate"
        @retry="retryDiagnosis">
      <!-- ─ 顶部置顶卡片区（仅专职 AI 思考面板，解耦 HITL） ─ -->
      <PinnedCardsArea
        :show-thinking="vm.showThinking"
        :thinking-content="vm.thinkingContent"
        :thinking-expanded="vm.thinkingExpanded"
        :engine-running="vm.engineRunning"
        :hitl-cards="[]"
        @update:thinking-expanded="vm.thinkingExpanded = $event"
      />

      <!-- ─ 对话气泡区 + 快捷操作行：操作条悬浮在消息流底部，消息从半透明浮层后方隐约透出 ─ -->
      <div class="chat-history-stack">
        <ChatHistoryPanel
          :vm="vm"
          :container-ref="rawVm.chatContainer"
          @undo-request="handleUndoRequest"
        />

        <!-- 快捷操作行 -->
        <VerificationActions :vm="vm">
          <template v-if="vm.agentSessionUnavailable" #notice>
            <AgentSessionNotice
              v-model:replacing="vm.replacingAgentSession"
              :busy="vm.sendingChat"
              :can-replace="!vm.isChatLocked && !vm.collaboration?.blocked.value"
            />
          </template>
        </VerificationActions>
      </div>

      <!-- 协作预输入：收集窗口进行中时显示在输入框上方 -->
      <PreInputPanel
        v-if="vm.activePreInput && vm.preInputIsCollecting"
        :vm="vm"
      />

      <!-- 分享邀请输入：发起人收到的待采纳输入（入口 + 面板） -->
      <template v-if="vm.currentTask && shareSuggestions.pendingCount.value > 0">
        <button
          v-if="!suggestionPanelOpen"
          type="button"
          class="btn-micro suggestion-entry-btn"
          @click="suggestionPanelOpen = true"
        >
          <span class="suggestion-entry-dot"></span>
          {{ $t('share.suggestions_entry', { count: shareSuggestions.pendingCount.value }) }}
          <ChevronDown class="w-3 h-3" />
        </button>
        <ShareSuggestionPanel
          v-else
          :suggestions="shareSuggestions.suggestions.value"
          :pending-count="shareSuggestions.pendingCount.value"
          :loading="shareSuggestions.loading.value"
          :acting-ids="shareSuggestions.actingIds.value"
          :has-draft="Boolean(vm.chatInput && vm.chatInput.trim())"
          @close="suggestionPanelOpen = false"
          @edit="handleEditSuggestion"
          @copy="shareSuggestions.copySuggestion"
          @adopt="handleAdoptSuggestion"
          @dismiss="handleDismissSuggestion"
        />
      </template>

      <!-- ─ HITL 交互决策停靠架（方案 A：独立停靠在输入框上方，不与顶部思考卡挤压） ─ -->
      <div
        v-if="vm.activeHitlCards.length > 0"
        class="docked-hitl-shelf"
        data-testid="docked-hitl-shelf"
      >
        <HitlInteractionCard
          v-for="card in vm.activeHitlCards"
          :key="card.id"
          :card="card"
          @submit="vm.submitHitl"
        />
      </div>

      <!-- Input Area：统一输入卡（普通发送 / 协作预输入模式丝滑切换）
           收集窗口进行中只保留协作编辑框，普通输入框不再显示 -->
      <ChatExecutionInput
        v-if="vm.suggestionOnly || !vm.preInputIsCollecting"
        :key="vm.currentTask.id"
        ref="chatInputRef"
        :context-key="vm.route.fullPath"
        v-model="vm.chatInput"
        v-model:pre-input-mode="preInputMode"
        :show-model-selector="!vm.suggestionOnly"
        :selected-model="vm.agentModel" :model-options="vm.agentModelOptions"
        :can-attach-images="vm.acceptsChatImages" :image-drafts="vm.chatImageDrafts"
        @add-images="vm.addChatImages" @remove-image="vm.removeChatImage"
        :models-loading="vm.agentModelsLoading" :models-error="vm.agentModelsError"
        @update:selected-model="vm.selectAgentModel" @reload-models="vm.reloadAgentModels"
        :disabled="vm.initializingTask || vm.sendingChat || (!vm.suggestionOnly && (vm.isChatLocked || Boolean(playbook.run && !['COMPLETED', 'CANCELLED'].includes(playbook.run.state))))"
        :send-blocked="vm.collaboration?.blocked.value || vm.agentSessionSendBlocked"
        :submission-blocked="vm.submissionBlocked"
        :running="!vm.suggestionOnly && vm.engineRunning && vm.currentTask?.status === 'RUNNING'"
        :steering-job-id="vm.steeringJobId"
        :can-interrupt="!vm.suggestionOnly && vm.canTemporarilyInterrupt"
        :interrupting="vm.interruptingTask"
        :placeholder="vm.steeringJobId ? $t('chat.steering.placeholder') : vm.chatInputPlaceholder"
        :send-title="vm.suggestionOnly ? '提交建议' : $t('chat.send_message')"
        :interrupt-title="$t('chat.temporary_interrupt_desc')"
        :can-start-pre-input="!vm.suggestionOnly && !vm.activePreInput"
        :search-members="vm.searchPreInputMembers"
        @submit="vm.sendChat"
        @steer="vm.sendSteeringChat"
        @interrupt="vm.interruptCurrentRun"
        @start-pre-input="handleStartPreInput"
      >
        <template #status>
          <CollaborationInputStatus v-if="vm.collaboration?.supported.value" :key="vm.currentTask?.id" :controller="vm.collaboration" @open="showApplyPatchDrawer = true" />
        </template>
      </ChatExecutionInput>
      </DiagnosisSopLayout>
      </template>
      <ChatCliWorkbench v-else :vm="vm">
        <template v-if="vm.agentSessionUnavailable" #hint>
          <AgentSessionNotice v-model:replacing="vm.replacingAgentSession" :busy="vm.sendingChat" :can-replace="!vm.isChatLocked" />
        </template>
      </ChatCliWorkbench>
    </section>

    <!-- Empty State -->
    <section class="chat-main empty-state" v-else>
      <Loader2 v-if="vm.route.params.taskId" class="w-8 h-8 spin text-primary-light" />
      <MessageSquare v-else class="empty-icon" />
      <p class="empty-text">{{ vm.route.params.taskId ? $t('common.loading') : $t('chat.empty_hint') }}</p>
    </section>

    <!-- Right: Spec / Diagnosis Drawer -->
    <SpecSidebar v-if="!sopEnabled" :vm="vm" />

    <!-- ─── Modals and Drawers ─── -->
    <!-- 任务准备进度由全局浮窗 ProvisionFloatingWidget（App.vue 挂载）负责 -->

    <NewTaskModal
      v-if="vm.showTaskModal"
      :show="vm.showTaskModal"
      :initial-requirement="vm.newTaskRequirement"
      :wsId="(vm.route.params.wsId as string)"
      @close="vm.showTaskModal = false"
      @created="vm.onTaskCreated"
    />

    <ApplyPatchDrawer
      v-if="!vm.hidePatchWorkflows"
      :show="showApplyPatchDrawer"
      :resource-blocked="vm.localResourceBlocked"
      :task="vm.currentTask"
      :workspace="vm.currentWorkspace"
      :collaboration="vm.collaboration"
      :collaboration-review="vm.collaborationReview"
      @close="showApplyPatchDrawer = false"
    />

    <!-- 任务会话分享弹窗 -->
    <TaskSessionShareDialog
      :show="showShareDialog"
      :task-id="String(vm.currentTask?.id || '')"
      :task-name="vm.currentTask?.name || ''"
      :shares="sessionShares.shares.value"
      :loading="sessionShares.sharesLoading.value"
      :creating="sessionShares.creating.value"
      :revoking-ids="sessionShares.revokingIds.value"
      :can-share="vm.canShareTaskSession"
      :just-created="justCreatedShare"
      @close="closeShareDialog"
      @create="handleCreateShare"
      @revoke="handleRevokeShare"
    />

    <!-- 采纳输入：已有草稿时选择追加或替换（取消不改变建议状态） -->
    <ConfirmActionModal
      :show="Boolean(adoptingSuggestion)"
      :title="$t('share.adopt_choice_title')"
      :message="$t('share.adopt_choice_message')"
      :description="$t('share.adopt_choice_description')"
      :cancel-text="$t('common.cancel')"
      :confirm-text="$t('share.adopt_choice_append')"
      tone="primary"
      @cancel="cancelAdoptChoice"
      @confirm="confirmAdoptAppend"
    >
      <template #content>
        <div class="modal-actions" style="margin-top: 12px;">
          <button class="btn-secondary" @click="confirmAdoptReplace">
            {{ $t('share.adopt_choice_replace') }}
          </button>
        </div>
      </template>
    </ConfirmActionModal>

    <TaskCloseoutPanel
      v-if="vm.currentTask && vm.closeoutMode"
      :key="vm.currentTask.id"
      :show="Boolean(vm.closeoutMode)"
      :mode="vm.closeoutMode"
      :workspace-id="String(vm.route.params.wsId || '')"
      :task-id="vm.currentTask.id"
      :task-name="vm.currentTask.name"
      :task-type="vm.currentTask.task_type"
      :agent-active="vm.closeoutAgentActive"
      :user-id="vm.closeoutUserId"
      :collaboration="vm.collaboration"
      @close="vm.closeTaskCloseout"
      @success="vm.handleTaskCloseoutSuccess"
    />

    <StartTaskModal :vm="vm" />

    <TaskRequirementLinkDrawer
      v-if="showRequirementLinkDrawer && vm.currentTask?.task_type === 'DIAGNOSIS' && vm.currentTask.status === 'COMPLETED'"
      :workspace-id="String(vm.route.params.wsId || '')" :task-id="vm.currentTask.id"
      :task-name="vm.currentTask.name" :requirements="vm.currentTask.requirements || []"
      @close="showRequirementLinkDrawer = false"
      @linked="vm.handleTaskRequirementLinked($event); showRequirementLinkDrawer = false"
    />

    <InitializeTaskModal :vm="vm" />

    <ConfirmActionModal
      :show="Boolean(pendingUndoMessage)"
      :title="$t(pendingUndoMessage?.undo_operation_id ? 'chat.undo.resume' : 'chat.undo.confirm_title')"
      :message="$t(pendingUndoMessage?.undo_operation_id ? 'chat.undo.resume_message' : 'chat.undo.confirm_message')"
      :description="$t('chat.undo.confirm_description')"
      :cancel-text="$t('common.cancel')"
      :confirm-text="$t(pendingUndoMessage?.undo_operation_id ? 'chat.undo.resume' : 'chat.undo.confirm_action')"
      tone="danger"
      :loading="vm.isUndoing"
      @cancel="cancelUndoConfirmation"
      @confirm="confirmUndoMessage"
    />

    <TaskSkillsDrawer
      :show="vm.showTaskSkillsDrawer"
      :loading="vm.taskRuntimeSkillsLoading"
      :skills="vm.taskRuntimeSkills"
      :selected-skill-id="vm.runtimeActiveSkillId"
      :can-edit="vm.canEditTaskRuntimeSkills"
      :file-tree="vm.runtimeFileTree"
      :file-tree-loading="vm.runtimeFileTreeLoading"
      :active-file-path="vm.runtimeActiveFilePath"
      :active-file-content="vm.runtimeActiveFileContent"
      :active-file-loading="vm.runtimeActiveFileLoading"
      :active-file-saving="vm.runtimeActiveFileSaving"
      :active-file-binary="vm.runtimeActiveFileBinary"
      :active-file-dirty="vm.runtimeActiveFileDirty"
      :trace-events="vm.runtimeTraceEvents"
      :trace-loading="vm.runtimeTraceLoading"
      @close="vm.closeTaskSkillsDrawer"
      @refresh-skills="vm.loadTaskRuntimeSkills({ force: true, hydrateEditor: vm.showTaskSkillsDrawer })"
      @refresh-trace="vm.loadTaskRuntimeTrace()"
      @select-skill="vm.selectRuntimeSkill"
      @refresh-tree="vm.loadRuntimeSkillFileTree(vm.runtimeActiveSkillId, { keepCurrentFile: true })"
      @select-file="vm.selectRuntimeSkillFile"
      @save-file="vm.saveRuntimeSkillFileContent"
      @update-file-content="vm.updateRuntimeSkillFileContent"
    />

    <ContextWindowDrawer
      :show="vm.contextWindowDrawerOpen"
      :level="vm.contextWindowDrawerLevel"
      :loading="vm.contextWindowLoading"
      :error="vm.contextWindowError"
      :data="vm.contextWindowData"
      :selected-category="vm.contextWindowSelectedCategory"
      :segments-loading="vm.contextWindowSegmentsLoading"
      @close="vm.closeContextWindowDrawer"
      @refresh="vm.refreshContextWindow"
      @select-category="vm.selectContextWindowCategory"
      @locate="vm.locateContextWindowReference"
      @update:level="vm.updateContextWindowDrawerLevel"
    />

    <ConfirmActionModal
      :show="vm.showDeleteTaskConfirm"
      :title="$t('common.delete')"
      :message="$t('dashboard.delete_confirm', { name: vm.taskToDelete?.name || '' })"
      :cancel-text="$t('common.cancel')"
      :confirm-text="$t('common.delete')"
      tone="danger"
      :loading="vm.deletingTask"
      @cancel="vm.closeDeleteTaskConfirm"
      @confirm="vm.confirmDeleteTask"
    />
  </div>
</template>

<style scoped>
/* ChatView 布局骨架：三栏结构、会话忙状态与撤销操作遮罩。
   区块内部样式随 components/chat/sections/* 组件走；图标/按钮工具类见 assets/main.css。 */

/* ─── Layout ─── */
.chat-layout {
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 0;
  height: 100%;
  width: 100%;
  overflow: hidden;
  position: relative;
  background-color: transparent;
  padding: 0;
  gap: 8px;
  box-sizing: border-box;
}

/* 置顶卡片区同样从悬浮工具栏下方开始（非 SOP 模式） */
.pinned-cards-area {
  margin-top: var(--chat-overlay-inset, 0px);
}

/* 消息流 + 底部快捷操作条叠放在同一格：操作条以半透明浮层覆盖消息流底部，
   消息滚动时从半透明层后方隐约透出；--chat-actions-inset 用于给最后一条消息留出让位空间 */
.chat-history-stack {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: grid;
  grid-template: minmax(0, 1fr) / minmax(0, 1fr);
  position: relative;
  --chat-actions-inset: 44px;
}
.chat-history-stack :deep(.chat-history-panel-root) {
  grid-area: 1 / 1;
  min-height: 0;
}
.chat-history-stack :deep(.verification-actions) {
  grid-area: 1 / 1;
  align-self: end;
  z-index: 20;
}
.chat-history-stack :deep(.chat-history) {
  padding-bottom: calc(var(--space-6) + var(--chat-actions-inset));
}
@media (max-width: 760px) {
  .chat-history-stack {
    /* 窄屏下操作条可能换行，预留更高的底部空间 */
    --chat-actions-inset: 76px;
  }
}

/* ─── Chat Main ─── */
.chat-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  position: relative;
  container-name: chat-main;
  container-type: inline-size;
  --chat-surface-bg: #f7f9fc;
  background-color: var(--chat-surface-bg);
  border-radius: 20px;
  border: 1px solid rgba(0, 0, 0, 0.06);
  box-shadow: 0 8px 26px -4px rgba(15, 23, 42, 0.05);
  overflow: hidden;
  /* 工具栏悬浮层的顶距与高度（高度由 SessionHeader 的 ResizeObserver 写入），
     用于内容首屏让位与滚动场景下的可视区内边距 */
  --chat-header-top: 10px;
  --chat-header-height: 60px;
  /* 工具栏真实底边：悬浮层顶距 + 实测高度。
     提示条/内容若只让出高度会压到工具栏下缘，必须包含顶距 */
  --chat-header-bottom: calc(var(--chat-header-height) + var(--chat-header-top));
  --chat-overlay-inset: var(--chat-header-bottom);
}
/* SOP 三栏会自行让出工具栏高度，避免二次偏移 */
.chat-main.is-sop {
  --chat-overlay-inset: 0px;
}
.chat-main.is-cli {
  background: linear-gradient(180deg, #0e1828, #080f1b);
  /* 深色轨迹滚过共享工具栏下方时，保持浅色工具栏的对比度。 */
  --chat-header-glass: rgba(250, 251, 253, 0.98);
  --chat-header-glass-hover: rgba(251, 252, 254, 0.99);
}
.chat-main.is-cli > .spec-bootstrap-wrapper + .cli-workbench {
  --cli-timeline-inset: var(--space-2);
}
.chat-header-recall {
  position: absolute;
  inset: 0 0 auto;
  height: var(--chat-header-bottom);
  pointer-events: none;
}
.chat-main.empty-state {
  justify-content: center;
  align-items: center;
  background-color: var(--color-surface-white, #ffffff);
}
.chat-main.is-session-busy::after {
  content: "";
  position: absolute;
  inset: 0;
  z-index: 40;
  pointer-events: auto;
  border-radius: 20px;
  background: rgba(255, 255, 255, 0.28);
  border: 1px solid rgba(255, 255, 255, 0.42);
  backdrop-filter: blur(6px) saturate(0.88);
  -webkit-backdrop-filter: blur(6px) saturate(0.88);
  animation: session-operation-glass-in 0.2s ease-out;
}
.empty-icon {
  width: 44px;
  height: 44px;
  color: var(--color-text-muted);
  opacity: 0.36;
}
.empty-text {
  margin-top: var(--space-4);
  color: var(--color-text-muted);
}

/* 会话忙（撤销进行中）时头部与操作遮罩的层叠约束 */
.chat-main.is-session-busy .chat-header {
  z-index: 50;
  pointer-events: none;
}

.session-operation-overlay {
  position: absolute;
  inset: var(--chat-header-height, 60px) 0 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-6);
  pointer-events: none;
  isolation: isolate;
  animation: session-operation-in 0.18s ease-out;
}

.session-operation-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 11px;
  min-width: min(220px, 88%);
  padding: 16px 24px;
  background: transparent;
  border: 0;
  box-shadow: none;
}

.session-operation-progress-ring {
  display: block;
  flex: 0 0 auto;
  width: 44px;
  height: 44px;
  color: var(--color-primary-600, #0284c7);
  overflow: visible;
  transform-origin: center;
  animation: session-operation-rotator 1.4s linear infinite;
}

.session-operation-progress-track,
.session-operation-progress-path {
  fill: none;
  stroke-width: 3;
  transform-origin: center;
}

.session-operation-progress-track {
  stroke: var(--color-primary-200, #bae6fd);
  opacity: 0.82;
}

.session-operation-progress-path {
  stroke: currentColor;
  stroke-linecap: round;
  stroke-dasharray: 2 98;
  stroke-dashoffset: 0;
  animation: session-operation-dash 1.4s ease-in-out infinite;
}

.session-operation-copy {
  display: block;
  margin: 0;
  color: var(--color-primary-900, #0c4a6e);
  font-size: 0.8rem;
  font-weight: 600;
  line-height: 1.4;
  pointer-events: none;
  text-align: center;
  text-shadow: 0 1px 3px rgba(255, 255, 255, 0.72);
}

@keyframes session-operation-in {
  from { opacity: 0; transform: translateY(-4px); }
  to { opacity: 1; transform: translateY(0); }
}

@keyframes session-operation-glass-in {
  from { opacity: 0; backdrop-filter: blur(0) saturate(1); }
  to { opacity: 1; backdrop-filter: blur(6px) saturate(0.88); }
}

@keyframes session-operation-rotator {
  0% { transform: rotate(0deg); }
  100% { transform: rotate(360deg); }
}

@keyframes session-operation-dash {
  0% {
    stroke-dasharray: 2 98;
    stroke-dashoffset: 0;
  }
  50% {
    stroke-dasharray: 72 98;
    stroke-dashoffset: -18;
  }
  100% {
    stroke-dasharray: 2 98;
    stroke-dashoffset: -100;
  }
}

/* ConfirmActionModal 的 content slot 渲染在本组件作用域内，动作行样式由本组件提供 */
.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
  margin-top: var(--space-4);
}

/* ── 分享邀请输入：待采纳入口（输入区上方） ── */
/* 左右边距与工具栏 / 输入卡 / 协作预输入面板对齐（var(--space-6) = 24px） */
.suggestion-entry-btn {
  align-self: flex-start;
  margin: 0 var(--space-6, 24px);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: #b45309;
  border-color: #fde68a;
  background: #fffbeb;
}
.suggestion-entry-btn:hover {
  background: #fef3c7;
}
.suggestion-entry-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #f59e0b;
  flex-shrink: 0;
}

/* ── HITL 决策卡独立悬浮停靠架（方案 A & 方案 1C） ── */
.docked-hitl-shelf {
  margin: 0 var(--space-6, 24px) var(--space-2, 8px);
  display: flex;
  flex-direction: column;
  gap: var(--space-3, 12px);
  z-index: 25;
  flex-shrink: 0;
}
</style>

