import { getCurrentScope, nextTick, onScopeDispose, shallowRef, watch, type Ref } from 'vue'

export type ChatWorkbenchMode = 'platform' | 'cli'
type ChatScrollTarget = 'chat' | 'terminal'

interface UseChatWorkbenchScrollOptions {
  activeMode: Ref<ChatWorkbenchMode>
  getTaskId: () => string
  canFollow?: () => boolean
}

const scrollPositionKey = (taskId: string, mode: ChatWorkbenchMode) => `${taskId}:${mode}`
const isAtBottom = (container: HTMLElement) => (
  container.scrollHeight - container.clientHeight - container.scrollTop <= 24
)

export const useChatWorkbenchScroll = ({
  activeMode,
  getTaskId,
  canFollow = () => true,
}: UseChatWorkbenchScrollOptions) => {
  const chatContainer = shallowRef<HTMLElement | null>(null)
  const terminalContainer = shallowRef<HTMLElement | null>(null)
  const scrollPositions = new Map<string, { top: number; atBottom: boolean }>()
  let followingBottom = true
  let alignActiveBottom: (() => void) | null = null
  let restoringView = true
  let cancelPendingSave: (() => void) | null = null

  const containerFor = (mode: ChatWorkbenchMode) => (
    mode === 'platform' ? chatContainer.value : terminalContainer.value
  )

  const rememberScrollPosition = (
    mode: ChatWorkbenchMode = activeMode.value,
    taskId: string = getTaskId(),
  ) => {
    const container = containerFor(mode)
    if (!taskId || !container) return
    const key = scrollPositionKey(taskId, mode)
    scrollPositions.set(key, {
      top: container.scrollTop,
      atBottom: isAtBottom(container),
    })
  }

  // Content, pinned cards and the input can resize after the message render.
  // Keep the user's bottom intent across those changes, before the next paint.
  const stopObserving = watch(
    () => [containerFor(activeMode.value), getTaskId(), activeMode.value] as const,
    ([container, taskId, mode], _previous, onCleanup) => {
      if (!container || !taskId) return
      const key = scrollPositionKey(taskId, mode)
      restoringView = true
      followingBottom = scrollPositions.get(key)?.atBottom ?? true
      let lastTop = container.scrollTop
      let lastHeight = container.scrollHeight
      let lastClientHeight = container.clientHeight
      let saveScrollRaf: number | null = null
      const clearSaveRaf = () => {
        if (saveScrollRaf === null) return
        if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(saveScrollRaf)
        saveScrollRaf = null
      }
      cancelPendingSave = clearSaveRaf
      const scheduleRemember = () => {
        if (restoringView || saveScrollRaf !== null) return
        if (typeof requestAnimationFrame !== 'function') {
          scrollPositions.set(key, {
            top: lastTop,
            atBottom: lastHeight - lastClientHeight - lastTop <= 24,
          })
          return
        }
        saveScrollRaf = requestAnimationFrame(() => {
          saveScrollRaf = null
          if (!restoringView && taskId === getTaskId() && mode === activeMode.value) {
            scrollPositions.set(key, {
              top: container.scrollTop,
              atBottom: isAtBottom(container),
            })
          }
        })
      }
      const applyAlignBottom = (height: number, clientHeight: number, top: number) => {
        // A wheel/scrollbar move may happen before its deferred scroll event.
        // Layout shrinkage can clamp scrollTop, so compare with the new maximum.
        const previousTop = Math.min(lastTop, Math.max(0, height - clientHeight))
        if (top < previousTop - 24) followingBottom = false
        if (followingBottom && canFollow()) {
          container.scrollTop = height
          lastTop = container.scrollTop
          if (!restoringView) {
            clearSaveRaf()
            scrollPositions.set(key, { top: lastTop, atBottom: true })
          }
        } else {
          lastTop = top
        }
        lastHeight = height
        lastClientHeight = clientHeight
      }
      const alignBottom = () => {
        applyAlignBottom(container.scrollHeight, container.clientHeight, container.scrollTop)
      }
      const onScroll = () => {
        const height = container.scrollHeight
        const clientHeight = container.clientHeight
        const top = container.scrollTop
        const layoutChanged = lastHeight !== height || lastClientHeight !== clientHeight
        if (!layoutChanged && top !== lastTop) {
          followingBottom = height - clientHeight - top <= 24
        }
        if (layoutChanged) {
          applyAlignBottom(height, clientHeight, top)
          return
        }
        lastTop = top
        lastHeight = height
        lastClientHeight = clientHeight
        scheduleRemember()
      }
      alignActiveBottom = alignBottom
      container.addEventListener('scroll', onScroll, { passive: true })
      const resizeObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(alignBottom)
      resizeObserver?.observe(container)
      const observedChildren = new Set<Element>()
      const addChildObserver = (child: Element) => {
        if (observedChildren.has(child)) return
        resizeObserver?.observe(child)
        observedChildren.add(child)
      }
      const removeChildObserver = (child: Element) => {
        if (!observedChildren.has(child)) return
        resizeObserver?.unobserve(child)
        observedChildren.delete(child)
      }
      for (const child of container.children) addChildObserver(child)
      // 仅监听直接子元素增删以维护 ResizeObserver，具体消息高度变化由子元素 ResizeObserver 自行触发，
      // 避免全子树属性/文本变更导致滑动或流式更新时反复扫描全部子节点。
      const mutations = new MutationObserver((records) => {
        let changed = false
        for (const record of records) {
          for (const node of record.removedNodes) {
            if (node instanceof Element) {
              removeChildObserver(node)
              changed = true
            }
          }
          for (const node of record.addedNodes) {
            if (node instanceof Element) {
              addChildObserver(node)
              changed = true
            }
          }
        }
        if (changed) alignBottom()
      })
      mutations.observe(container, { childList: true })
      onCleanup(() => {
        clearSaveRaf()
        if (cancelPendingSave === clearSaveRaf) cancelPendingSave = null
        container.removeEventListener('scroll', onScroll)
        resizeObserver?.disconnect()
        mutations.disconnect()
        alignActiveBottom = null
      })
    },
    { flush: 'post', immediate: true },
  )
  if (getCurrentScope()) onScopeDispose(stopObserving)

  const restoreScrollPosition = async (
    mode: ChatWorkbenchMode = activeMode.value,
    taskId: string = getTaskId(),
  ): Promise<boolean> => {
    await nextTick()
    if (!taskId || taskId !== getTaskId() || mode !== activeMode.value) return false

    const container = containerFor(mode)
    if (!container) return false

    cancelPendingSave?.()
    const savedPosition = scrollPositions.get(scrollPositionKey(taskId, mode))
    followingBottom = savedPosition?.atBottom ?? true
    restoringView = false
    container.scrollTop = followingBottom ? container.scrollHeight : savedPosition!.top
    return true
  }

  const switchMode = async (mode: ChatWorkbenchMode) => {
    if (mode === activeMode.value) return

    const taskId = getTaskId()
    rememberScrollPosition(activeMode.value, taskId)
    activeMode.value = mode
    await restoreScrollPosition(mode, taskId)
  }

  const scrollToBottom = async (target: ChatScrollTarget) => {
    const taskId = getTaskId()
    const mode = target === 'chat' ? 'platform' : 'cli'
    if (mode !== activeMode.value) return
    followingBottom = true
    cancelPendingSave?.()
    scrollPositions.set(scrollPositionKey(taskId, mode), { top: 0, atBottom: true })
    await nextTick()
    if (taskId !== getTaskId() || mode !== activeMode.value) return
    followingBottom = true
    const container = containerFor(mode)
    if (container) {
      restoringView = false
      container.scrollTop = container.scrollHeight
      rememberScrollPosition(mode, taskId)
    }
  }

  const followToBottom = async (target: ChatScrollTarget) => {
    const mode = target === 'chat' ? 'platform' : 'cli'
    const taskId = getTaskId()
    if (mode !== activeMode.value || !followingBottom || !canFollow()) return
    await nextTick()
    if (mode === activeMode.value && taskId === getTaskId() && canFollow()) alignActiveBottom?.()
  }

  const setTerminalContainer = (container: HTMLElement | null) => {
    terminalContainer.value = container
    if (container) void restoreScrollPosition('cli')
  }

  return {
    chatContainer,
    terminalContainer,
    rememberScrollPosition,
    restoreScrollPosition,
    scrollToBottom,
    followToBottom,
    setTerminalContainer,
    switchMode,
  }
}
