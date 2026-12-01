<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { AlertCircle, Bot, Users } from '@/components/icons'
import UserAvatar from '@/components/user/UserAvatar.vue'
import { messageAuthorColor, memberColorFor, memberColorRgba } from '@/composables/chat/message/memberColor'
import { steeringStatus, type ChatMessageFields } from '@/composables/chat/shared/messageIdentity'
import { messageChatImages } from '@/composables/chat/session/useChatImageDraft'
import ConfirmationHistory from './ConfirmationHistory.vue'
import ChatMessageImage from './ChatMessageImage.vue'
import ChatMessageMarkdown from './ChatMessageMarkdown.vue'
import { confirmationHistoryRecord, isRedundantConfirmationReceipt } from '@/composables/chat/message/confirmationHistory'

// 只负责消息展示；交互和诊断结果由主会话通过插槽提供。
const props = defineProps<{
  msg: Partial<ChatMessageFields>
  authorLabel: string
  timeLabel: string
  content?: string
  isExpert?: boolean
  isCurrentUser?: boolean
  highlighted?: boolean
  diagnosisResult?: boolean
  relatedMessages?: Partial<ChatMessageFields>[]
  imageScope?: { workspaceId: string; taskId: string }
}>()

const { t } = useI18n()
const msgRole = computed(() => String(props.msg?.role || '').toLowerCase())
const memberColor = computed(() => messageAuthorColor(props.msg))
const confirmation = computed(() => confirmationHistoryRecord(props.msg, props.relatedMessages))
const steering = computed(() => steeringStatus(props.msg))
const attachedImages = computed(() => messageChatImages(props.msg.metadata))

const metadata = computed(() => {
  const meta = props.msg?.metadata
  return meta && typeof meta === 'object' ? meta : null
})
const collabParticipants = computed(() => {
  if (msgRole.value !== 'user' || !metadata.value?.pre_input_id) return []
  const participants = metadata.value.participants
  return Array.isArray(participants) ? participants : []
})
const isCollabPreInput = computed(() => collabParticipants.value.length > 0)
// 共享文档字符级 segment（原作者 + 修改者）；兼容旧消息的 lines 与旧版 segments
const collabSegments = computed(() => {
  if (!isCollabPreInput.value) return []
  const segments = metadata.value?.segments
  if (Array.isArray(segments) && segments.length > 0) {
    return segments.map((s: any) => ({
      created_by: String(s?.created_by ?? s?.user_id ?? ''),
      created_by_name: String(s?.created_by_name ?? s?.display_name ?? ''),
      updated_by: String(s?.updated_by ?? s?.created_by ?? s?.user_id ?? ''),
      updated_by_name: String(s?.updated_by_name ?? s?.created_by_name ?? s?.display_name ?? ''),
      modified: Boolean(s?.modified),
      text: String(s?.text ?? s?.content ?? ''),
    }))
  }
  const lines = metadata.value?.lines
  if (Array.isArray(lines) && lines.length > 0) {
    return lines.map((l: any) => ({
      created_by: String(l?.created_by ?? l?.user_id ?? ''),
      created_by_name: String(l?.created_by_name ?? l?.display_name ?? ''),
      updated_by: String(l?.updated_by ?? l?.user_id ?? ''),
      updated_by_name: String(l?.updated_by_name ?? l?.display_name ?? ''),
      modified: Boolean(l?.modified),
      text: `${String(l?.text ?? '')}\n`,
    }))
  }
  return []
})

const segmentTitle = (seg: any) => (
  seg.modified
    ? `${seg.created_by_name}（${seg.updated_by_name} 修改）`
    : String(seg.created_by_name || '')
)

// 身份胶囊：用户消息与协作预输入在气泡右上角悬浮展示胶囊（头像+姓名+可选专家标签）
const showIdentityPill = computed(() => (
  msgRole.value === 'user' || isCollabPreInput.value
))
</script>

<template>
  <div
    v-if="!isRedundantConfirmationReceipt(confirmation)"
    class="message-wrapper"
    :data-message-id="msg.id"
    :data-steering-status="steering"
    :aria-busy="msg.streaming || undefined"
    :class="[
      `role-${msgRole}`,
      {
        'from-current-user': isCurrentUser,
        'from-workspace-expert': isExpert,
        'is-highlighted': highlighted,
        'is-collab-preinput': isCollabPreInput,
        'is-steering': Boolean(steering),
        'is-diagnosis-result': diagnosisResult,
        'is-confirmation-history': Boolean(confirmation),
        'is-confirmation-receipt': confirmation?.kind === 'resolution' && !confirmation.rows.length,
      }
    ]"
    :style="{ '--member-color': memberColor }"
  >
    <div class="message-stack">
      <div class="message-meta">
        <template v-if="showIdentityPill">
          <span v-if="steering" class="steering-badge">{{ t('chat.steering.label') }}</span>
          <time class="message-time">{{ timeLabel }}</time>
          <div class="message-identity-pill">
            <UserAvatar
              class="meta-avatar"
              :display-name="msg.creator_display_name"
              :user-id="msg.creator_id"
              :avatar-svg="msg.creator_avatar_svg"
              :avatar-url="msg.creator_avatar_url"
              size="xs"
              :accent-color="memberColor"
            />
            <span class="message-author" :title="authorLabel">{{ authorLabel }}</span>
            <span v-if="isExpert" class="message-expert-badge">
              {{ $t('settings.members.expert_badge') }}
            </span>
            <span
              v-if="isCollabPreInput"
              class="collab-preinput-badge"
              :title="t('chat.collab_preinput_title', { count: collabParticipants.length })"
            >
              <Users class="collab-icon" aria-hidden="true" />
              <span>{{ $t('chat.collab_preinput_label') }}</span>
              <span class="collab-count">{{ collabParticipants.length }}</span>
            </span>
          </div>
        </template>
        <template v-else>
          <div class="message-identity-pill">
            <span v-if="msgRole === 'assistant' || msgRole === 'system'" class="message-role-avatar" :class="`is-${msgRole}`" aria-hidden="true">
              <Bot class="message-role-icon" />
            </span>
            <span class="message-author" :title="authorLabel">{{ authorLabel }}</span>
          </div>
          <time class="message-time">{{ timeLabel }}</time>
        </template>
      </div>

      <div class="message-body-wrap">
        <slot name="body">
          <div class="message-bubble">
            <!-- 附件（图片）展示在文字上方，符合“先图后文”的阅读顺序 -->
            <slot name="attachments">
              <div v-if="imageScope && attachedImages.length" class="message-images">
                <ChatMessageImage v-for="image in attachedImages" :key="image.id" :image="image"
                  :workspace-id="imageScope.workspaceId" :task-id="imageScope.taskId" />
              </div>
            </slot>
            <!-- 协作预输入：字符级归属渲染（作者色下划线，悬停可见原作者/修改者） -->
            <ConfirmationHistory v-if="confirmation" :record="confirmation" />
            <div v-else-if="isCollabPreInput && collabSegments.length > 0" class="collab-doc">
              <span
                v-for="(seg, index) in collabSegments"
                :key="index"
                class="collab-seg"
                :class="{ 'is-modified': seg.modified, 'is-new': seg.created_by !== msg.creator_id && !seg.modified }"
                :style="{
                  '--seg-color': memberColorFor(seg.created_by),
                  '--seg-modifier-color': memberColorFor(seg.updated_by),
                  '--seg-tint': memberColorRgba(seg.created_by, 0.1),
                }"
                :title="segmentTitle(seg)"
              >{{ seg.text }}</span>
            </div>
            <ChatMessageMarkdown
              v-else-if="msgRole === 'user' || msgRole === 'assistant'"
              :source="content ?? msg.content ?? ''"
            />
            <div v-else class="msg-content">{{ content ?? msg.content }}</div>
          </div>
        </slot>
        <slot name="actions" />
      </div>
      <span v-if="steering === 'pending'" class="steering-pending" role="status">{{ t('chat.steering.pending') }}</span>
      <div v-else-if="steering === 'failed' || (msgRole === 'user' && msg.delivery_status === 'failed')"
        class="message-delivery-error" role="alert">
        <AlertCircle :size="14" aria-hidden="true" />
        <span>{{ steering === 'failed' ? t('chat.steering.not_delivered') : msg.delivery_error || t('chat.message_failed') }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.message-delivery-error {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin-top: 6px;
  color: var(--color-danger-600, #dc2626);
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.message-delivery-error svg { flex-shrink: 0; margin-top: 2px; }
.message-wrapper {
  display: flex;
  min-width: 0;
  max-width: min(78%, 720px);
}

.message-wrapper.is-diagnosis-result {
  width: min(78%, 720px);
  max-width: 100%;
}

.message-wrapper.is-diagnosis-result .message-stack {
  width: 100%;
}
.message-wrapper.is-diagnosis-result :deep(.diagnosis-card) {
  padding-top: 24px;
}
.message-wrapper.is-confirmation-history { width: min(86%, 600px); max-width: 100%; flex-shrink: 0; }
.is-confirmation-history .message-stack,
.is-confirmation-history .message-body-wrap,
.is-confirmation-history .message-bubble { width: 100%; }
.is-confirmation-history .message-bubble { box-shadow: 0 4px 14px rgba(15, 23, 42, 0.045), 0 1px 2px rgba(15, 23, 42, 0.03); padding: 22px 18px 16px; border-radius: 18px; }
.message-wrapper.is-confirmation-receipt { width: auto; }
.is-confirmation-receipt .message-meta { margin-bottom: 4px; padding-left: 0; }
.is-confirmation-receipt .message-bubble { background: transparent; border-color: transparent; padding: 4px 0; box-shadow: none; }
@media (max-width: 600px) { .message-wrapper.is-confirmation-history { width: 100%; } }
/* 用户消息一律右对齐；assistant/system 左对齐 */
.role-user {
  align-self: flex-end;
}
.role-system,
.role-assistant {
  align-self: flex-start;
}

.message-wrapper.is-highlighted {
  animation: context-reference-pulse 1.3s ease-in-out 2;
}

.message-stack {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
  max-width: 100%;
}

.role-user .message-stack {
  align-items: flex-end;
}

.role-system .message-stack,
.role-assistant .message-stack {
  align-items: flex-start;
}

.message-body-wrap {
  position: relative;
  display: flex;
  flex-direction: column;
  min-width: 0;
  max-width: 100%;
}

.role-user .message-body-wrap {
  align-items: flex-end;
}

.role-system .message-body-wrap,
.role-assistant .message-body-wrap {
  align-items: flex-start;
}

.message-meta {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-height: 20px;
  color: #475569;
  font-size: 0.72rem;
  line-height: 1;
  max-width: 100%;
  min-width: 0;
  margin-bottom: -14px;
}

.role-user .message-meta {
  justify-content: flex-end;
  padding-right: 12px;
}

.role-system .message-meta,
.role-assistant .message-meta {
  justify-content: flex-start;
  padding-left: 12px;
}

/* 悬浮身份胶囊：横跨气泡右上角（用户）或左上角（AI/系统）边框 */
.message-identity-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 3px 10px 3px 4px;
  box-sizing: border-box;
  border-radius: 999px;
  background: #ffffff;
  border: 1px solid #dfe5ee;
  box-shadow: 0 2px 6px rgba(15, 23, 42, 0.06);
  color: #1e293b;
  max-width: 100%;
  min-width: 0;
}

.meta-avatar {
  flex: 0 0 auto;
  width: 20px;
  height: 20px;
  font-size: 0.68rem;
}

.message-role-avatar {
  flex: 0 0 auto;
  width: 20px;
  height: 20px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #ffffff;
  background: linear-gradient(135deg, #0ea5e9 0%, #0284c7 100%);
}

.message-role-avatar.is-system {
  background: #64748b;
}

.message-time {
  flex-shrink: 0;
  color: #94a3b8;
  font-size: 0.72rem;
  line-height: 14px;
  padding-top: 1px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.message-author {
  min-width: 0;
  font-size: 0.76rem;
  font-weight: 650;
  color: #1e293b;
  max-width: 160px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.collab-preinput-badge {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding-left: 8px;
  margin-left: 2px;
  border-left: 1px solid #e2e8f0;
  color: #0284c7;
  font-size: 0.7rem;
  font-weight: 600;
  line-height: 1;
  white-space: nowrap;
}

.collab-icon {
  width: 12px;
  height: 12px;
  flex: 0 0 auto;
}

.collab-count {
  color: #64748b;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}

.message-role-icon {
  flex: 0 0 auto;
  width: 12px;
  height: 12px;
  color: #ffffff;
}

.message-expert-badge {
  flex-shrink: 0;
  font-size: 0.72rem;
  font-weight: 500;
  color: #64748b;
  line-height: 1;
  white-space: nowrap;
}

.message-bubble {
  min-width: min(160px, 100%);
  max-width: 100%;
  box-sizing: border-box;
  padding: 22px 22px 17px;
  border-radius: 18px;
  font-size: 0.94rem;
  line-height: 1.65;
  color: #1e293b;
  border: 1px solid #e4e9f2;
  background: #ffffff;
  box-shadow: 0 4px 14px rgba(15, 23, 42, 0.045), 0 1px 2px rgba(15, 23, 42, 0.03);
}

.message-images {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  gap: 8px;
  margin-bottom: 8px;
}

.role-system .message-bubble {
  background: #f8fafc;
  border-color: #e2e8f0;
  color: #475569;
  font-size: 0.92rem;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.03);
}

.role-user.is-steering .message-bubble {
  background: #f0f9ff;
  border: 1px dashed #5383a9;
  color: #1e293b;
  box-shadow: none;
}

.steering-badge {
  color: #245779;
  background: #e0f2fe;
  border-radius: 999px;
  font-size: 0.64rem;
  font-weight: 600;
  height: 15px;
  line-height: 15px;
  padding: 0 6px;
  white-space: nowrap;
}

.steering-pending {
  color: #47657e;
  font-size: 12px;
  margin-top: 4px;
}

/* 协作预输入气泡：一律右对齐、保持与普通用户气泡一致的卡片轮廓 */
.message-wrapper.is-collab-preinput {
  align-self: flex-end;
}

.message-wrapper.is-collab-preinput .message-stack {
  align-items: flex-end;
}

.message-wrapper.is-collab-preinput .message-meta {
  justify-content: flex-end;
}

.message-wrapper.is-collab-preinput .message-bubble {
  background: var(--color-surface-white, #fff);
  border: 1px solid #e4e9f2;
  color: #1e293b;
  border-radius: 18px;
  min-width: min(220px, 100%);
  --md-inline-code-bg: #f1f5f9;
  --md-inline-code-color: #0f172a;
}

/* 协作文档：字符级归属，作者色实线下划线 + 被改段虚线（实色，不依赖 color-mix） */
.collab-doc {
  font-size: 0.9rem;
  line-height: 1.8;
  color: #1f2937;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.collab-seg {
  border-bottom: 2px solid var(--seg-color, #0284C7);
  border-radius: 1px;
}

.collab-seg.is-modified {
  border-bottom-style: dashed;
  border-bottom-color: var(--seg-modifier-color, #0284C7);
}

/* 他人新增的文字：成员色淡底强调（不加横向 padding，避免前导换行符在上一行末尾留出底色毛边） */
.collab-seg.is-new {
  background: var(--seg-tint, transparent);
  border-radius: 3px;
}

.msg-content:not(.message-markdown) {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}

@keyframes context-reference-pulse {
  0% { filter: drop-shadow(0 0 0 rgba(14, 165, 233, 0)); }
  45% { filter: drop-shadow(0 0 12px rgba(14, 165, 233, 0.45)); }
  100% { filter: drop-shadow(0 0 0 rgba(14, 165, 233, 0)); }
}
</style>
