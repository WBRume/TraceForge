import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import ChatMessageBubble from '../ChatMessageBubble.vue'
import ChatMessageContent from '../ChatMessageContent.vue'
import zh from '@/locales/zh.json'

const i18n = () => createI18n({ legacy: false, locale: 'zh', messages: { zh } })

const makeVm = (overrides: Record<string, unknown> = {}) => ({
  isMessageFromCurrentUser: () => false,
  isMessageWorkspaceExpert: () => false,
  highlightedMessageId: '',
  formatMessageTime: () => '22:49:18',
  messageAuthorLabel: (msg: any) => msg.creator_display_name || 'Member',
  canMarkMessageAsDecision: () => true,
  chatDecisionSaving: false,
  canUndoMessage: () => false,
  isUndoing: false,
  undoingMessageId: '',
  ...overrides,
})

describe('ChatMessageBubble & ChatMessageContent style variants', () => {
  it('renders unified light identity pill for both other members and current user (no dark bubble)', () => {
    const teammate = mount(ChatMessageContent, {
      props: {
        msg: { id: 'u1', role: 'user', content: '测试消息', creator_id: 'user-2', creator_display_name: '陈默' },
        authorLabel: '陈默',
        timeLabel: '22:49:18',
        isCurrentUser: false,
        isExpert: false,
      },
      global: { plugins: [i18n()] },
    })
    expect(teammate.classes()).toContain('role-user')
    expect(teammate.classes()).not.toContain('from-current-user')
    expect(teammate.find('.message-identity-pill').exists()).toBe(true)
    expect(teammate.find('.message-identity-pill').classes()).not.toContain('is-dark')
    teammate.unmount()

    const currentUser = mount(ChatMessageContent, {
      props: {
        msg: { id: 'u2', role: 'user', content: '确认归档', creator_id: 'user-1', creator_display_name: 'You' },
        authorLabel: 'You',
        timeLabel: '22:49:52',
        isCurrentUser: true,
        isExpert: true,
      },
      global: { plugins: [i18n()] },
    })
    expect(currentUser.classes()).toContain('from-current-user')
    expect(currentUser.find('.message-identity-pill').exists()).toBe(true)
    expect(currentUser.find('.message-identity-pill').classes()).not.toContain('is-dark')
    expect(currentUser.find('.message-expert-badge').text()).toBe('专家')
    currentUser.unmount()
  })

  it('renders collaborative pre-input inline inside the identity pill with per-segment attribution', () => {
    const collab = mount(ChatMessageContent, {
      props: {
        msg: {
          id: 'collab-1',
          role: 'user',
          content: '共同输入',
          creator_id: 'user-1',
          creator_display_name: '陈默',
          metadata: {
            pre_input_id: 'pre-1',
            participants: [{ user_id: 'user-1' }, { user_id: 'user-2' }],
            segments: [
              { created_by: 'user-1', created_by_name: '陈默', modified: false, text: '先检查日志，' },
              { created_by: 'user-2', created_by_name: '苏然', modified: false, text: '再复测挂载延迟' },
            ],
          },
        },
        authorLabel: '陈默',
        timeLabel: '22:50:00',
        isCurrentUser: true,
      },
      global: { plugins: [i18n()] },
    })
    expect(collab.classes()).toContain('is-collab-preinput')
    expect(collab.find('.message-identity-pill .collab-preinput-badge').text()).toContain('协作输入')
    expect(collab.find('.message-identity-pill .collab-count').text()).toBe('2')
    expect(collab.findAll('.collab-seg')).toHaveLength(2)
    collab.unmount()
  })

  it('renders mirrored floating identity pill on assistant messages', () => {
    const assistant = mount(ChatMessageContent, {
      props: {
        msg: { id: 'a1', role: 'assistant', content: '已完成检查' },
        authorLabel: 'AI 助手',
        timeLabel: '22:49:25',
      },
      global: { plugins: [i18n()] },
    })
    expect(assistant.find('.message-identity-pill').exists()).toBe(true)
    expect(assistant.find('.message-identity-pill .message-role-avatar.is-assistant').exists()).toBe(true)
    expect(assistant.find('.message-role-icon').exists()).toBe(true)
    const metaOrder = Array.from(assistant.find('.message-meta').element.children).map(node => node.classList[0])
    expect(metaOrder).toEqual(['message-identity-pill', 'message-time'])
    assistant.unmount()
  })

  it('keeps user actions on the left and assistant actions on the right before and after decision marking', async () => {
    const unmarkedUser = mount(ChatMessageBubble, {
      props: {
        msg: { id: 'u-side', role: 'user', content: '侧边操作胶囊测试', creator_id: 'u1' },
        vm: makeVm({ isMessageFromCurrentUser: () => true }),
      },
      global: { plugins: [i18n()], stubs: { DecisionMarkPopover: true } },
    })
    expect(unmarkedUser.find('.message-actions-row').classes()).toContain('is-side-left')
    expect(unmarkedUser.find('.message-actions-pill').exists()).toBe(true)
    unmarkedUser.unmount()

    const markedUser = mount(ChatMessageBubble, {
      props: {
        msg: { id: 'u-marked', role: 'user', content: '已记录决策消息', creator_id: 'u1', decision_id: 'dec-1' },
        vm: makeVm({ canMarkMessageAsDecision: () => false }),
      },
      global: { plugins: [i18n()], stubs: { DecisionMarkPopover: true } },
    })
    expect(markedUser.find('.message-actions-row').classes()).toContain('is-side-left')
    expect(markedUser.find('.message-actions-row').classes()).toContain('is-visible')
    expect(markedUser.find('.message-actions-pill .message-copy-btn').exists()).toBe(true)
    expect(markedUser.find('.message-decision-badge .decision-badge-icon-wrap').exists()).toBe(true)
    markedUser.unmount()

    const aiMsg = mount(ChatMessageBubble, {
      props: {
        msg: { id: 'a-actions', role: 'assistant', content: 'AI 回复操作测试' },
        vm: makeVm(),
      },
      global: { plugins: [i18n()], stubs: { DecisionMarkPopover: true } },
    })
    expect(aiMsg.find('.message-actions-row').classes()).toContain('is-side-right')
    expect(aiMsg.find('.message-actions-pill').exists()).toBe(true)
    expect(aiMsg.find('.message-actions-pill .message-copy-btn').exists()).toBe(true)
    expect(aiMsg.find('.message-actions-pill .message-decision-btn').exists()).toBe(true)
    expect(aiMsg.find('decision-mark-popover-stub').exists()).toBe(false)
    await aiMsg.get('.message-decision-btn').trigger('click')
    expect(aiMsg.find('decision-mark-popover-stub').exists()).toBe(true)
    aiMsg.unmount()

    const markedAi = mount(ChatMessageBubble, {
      props: {
        msg: { id: 'a-marked', role: 'assistant', content: 'AI 已记录决策', decision_id: 'dec-2' },
        vm: makeVm({ canMarkMessageAsDecision: () => false }),
      },
      global: { plugins: [i18n()], stubs: { DecisionMarkPopover: true } },
    })
    expect(markedAi.find('.message-actions-row').classes()).toContain('is-side-right')
    expect(markedAi.find('.message-actions-row').classes()).toContain('is-visible')
    expect(markedAi.find('.message-decision-badge').exists()).toBe(true)
    markedAi.unmount()
  })
})
