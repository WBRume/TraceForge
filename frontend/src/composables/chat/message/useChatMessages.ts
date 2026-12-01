import { computed, ref } from 'vue'
import type { useChatSubmissions } from '@/composables/useChatSubmissions'
import type { useChatMessageContext } from '@/composables/useChatMessageContext'
import { dedupeMessages, mergeChatMessage, messageIdentity } from '../shared/messageIdentity'

type Submissions = ReturnType<typeof useChatSubmissions>
type HistoryContext = ReturnType<typeof useChatMessageContext>
type ConfirmationReplyReceipt = {
  client_message_id: string
  status: string
  error_message?: string | null
}

const isLocalConfirmationReply = (message: any) => (
  String(message?.id || '').startsWith('local-')
  && Boolean(message?.metadata?.interaction_id && message?.metadata?.reply_to_message_id)
)

/**
 * 对话气泡存储（仅自然语言 user/assistant 文本与结果卡片消息）。
 * 去重、历史页合并、本地发送时间固定都在这里收敛；
 * 发送回执气泡的拼装仍由 useChatSubmissions.bubbles 提供。
 */
export function useChatMessages(options: {
  submissions: Submissions
  historyContext: HistoryContext
  getWorkspaceId: () => string
  getCreatorMeta: () => Record<string, any>
}) {
  const { submissions, historyContext } = options

  const messages = ref<any[]>([])

  // 服务端落库时间可能比本地发送晚数秒；本次会话内按发送时刻固定显示，避免气泡时间跳变
  const localSentTimes = new Map<string, string>()

  const visibleMessages = computed(() => submissions.bubbles(messages.value, options.getCreatorMeta())
    .map((message: any) => {
      const sentAt = localSentTimes.get(messageIdentity(message))
      return sentAt && sentAt !== message.created_at ? { ...message, created_at: sentAt } : message
    }))

  // 仅保留确认交互相关消息并保持引用稳定，避免普通流式文本刷新连带触发所有气泡重算
  const isConfirmationRelated = (message: any) => Boolean(
    message?.metadata?.confirmation
    || message?.metadata?.confirmation_resolution
    || message?.metadata?.interaction_id,
  )
  const confirmationMessages = computed<any[]>((previous) => {
    const next = visibleMessages.value.filter(isConfirmationRelated)
    if (
      previous
      && next.length === previous.length
      && next.every((item, index) => item === previous[index])
    ) {
      return previous
    }
    return next
  })

  const noteSentTime = (clientMessageId: string) => {
    const identity = messageIdentity({ client_message_id: clientMessageId, creator_id: options.getCreatorMeta().creator_id })
    localSentTimes.set(identity, new Date().toISOString())
  }

  const reset = () => {
    messages.value = []
  }

  const replaceAll = (items: any[]) => {
    messages.value = items
  }

  const findById = (messageId: string) => messages.value.find(item => String(item.id || '') === String(messageId || ''))

  const findByIdentity = (identity: string) => messages.value.find(item => messageIdentity(item) === identity)

  const removeByIds = (removedIds: Set<string>) => {
    messages.value = messages.value.filter(item => !removedIds.has(String(item.id)))
  }

  /** 请求发起「之前」捕获身份 → 对象引用快照，供 reset 合并时识别请求期间的新增消息。 */
  const captureIdentitySnapshot = () => new Map(messages.value.map(item => [messageIdentity(item), item]))

  /** 历史页合并：reset 时保留请求期间新增的本地消息，追加页向上 prepend 并整体去重。 */
  const applyHistoryPage = (mapped: any[], reset: boolean, snapshot?: Map<string, any>) => {
    if (reset) {
      const initialMessages = snapshot ?? captureIdentitySnapshot()
      const completed = new Set(mapped.map(messageIdentity))
      const duringRequest = messages.value.filter(item => {
        const identity = messageIdentity(item)
        if (item.streaming || isLocalConfirmationReply(item)) return !completed.has(identity)
        return initialMessages.get(identity) !== item
      })
      messages.value = dedupeMessages([...mapped, ...duringRequest])
      return
    }
    messages.value = dedupeMessages([...mapped, ...messages.value])
  }

  /** 锚点上下文方向加载：before 向前拼接，after 向后拼接。 */
  const appendPage = (mapped: any[], direction: 'before' | 'after') => {
    messages.value = dedupeMessages(direction === 'before' ? [...mapped, ...messages.value] : [...messages.value, ...mapped])
  }

  const upsert = (item: any) => {
    if (historyContext.anchored.value && !messages.value.some(m => messageIdentity(m) === messageIdentity(item))) {
      historyContext.hasNew.value = true
      return
    }
    const key = messageIdentity(item)
    if (!key) {
      messages.value.push(item)
      return
    }
    const index = messages.value.findIndex(existing => messageIdentity(existing) === key)
    if (index >= 0) {
      const merged = mergeChatMessage(messages.value[index], item)
      // 定位结果卡片更新时把它移到会话末尾，确保最新结果展示在最后一次返回上
      if (String(item.message_type || item.type || '') === 'diagnosis_result') {
        messages.value.splice(index, 1)
        messages.value.push(merged)
        return
      }
      messages.value[index] = merged
      return
    }
    messages.value.push(item)
  }

  const mergeSessionSnapshot = (items: any[], atRequest: Map<string, any>) => {
    if (!items.length) return
    const current = captureIdentitySnapshot()
    for (const item of items) {
      const id = messageIdentity(item)
      // 保留请求期间收到的更新，也不重新插入已从会话撤回的消息。
      const existing = current.get(id)
      if (existing?.streaming || existing === atRequest.get(id) || isLocalConfirmationReply(existing)) upsert(item)
    }
  }

  const pendingConfirmationKeys = (): string[] => messages.value
    .filter(message => isLocalConfirmationReply(message) && ['sending', 'processing'].includes(message.delivery_status))
    .map(message => String(message.client_message_id))

  const applyConfirmationReplies = (receipts: ConfirmationReplyReceipt[]) => {
    for (const receipt of receipts) {
      if (receipt.status !== 'FAILED') continue
      const message = findByIdentity(messageIdentity({ ...receipt, creator_id: options.getCreatorMeta().creator_id }))
      if (isLocalConfirmationReply(message)) {
        upsert({ ...message, delivery_status: 'failed', delivery_error: receipt.error_message })
      }
    }
  }

  const applyStream = (payload: { id: string; content: string | null; created_at: string }) => {
    const existing = findById(payload.id)
    if (existing && !existing.streaming) return
    if (payload.content === null) {
      if (existing) removeByIds(new Set([payload.id]))
      return
    }
    upsert({
      id: payload.id,
      role: 'assistant',
      content: payload.content,
      created_at: payload.created_at,
      message_type: 'text',
      streaming: true,
    })
  }

  const clearStreams = () => {
    if (messages.value.some(item => item.streaming)) {
      messages.value = messages.value.filter(item => !item.streaming)
    }
  }

  return {
    messages,
    visibleMessages,
    confirmationMessages,
    noteSentTime,
    reset,
    replaceAll,
    findById,
    findByIdentity,
    removeByIds,
    captureIdentitySnapshot,
    mergeSessionSnapshot,
    pendingConfirmationKeys,
    applyConfirmationReplies,
    applyHistoryPage,
    appendPage,
    upsert,
    applyStream,
    clearStreams,
  }
}
