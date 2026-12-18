<script setup>
import { nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api, streamRequest } from '../api'
import Icon from './Icon.vue'
import ApprovalDialog from './ApprovalDialog.vue'

const QUICK_ACTIONS = [
  { id: 'scan', label: '快速扫描' },
  { id: 'virus', label: '病毒检测' },
  { id: 'vuln', label: '漏洞检查' },
  { id: 'report', label: '安全报告' },
  { id: 'fix', label: '修复建议' },
]

const messages = ref([])
const input = ref('')
const inputEl = ref(null)
const threadEl = ref(null)
const streaming = ref(false)
const activity = ref('')
const pendingApproval = ref(null)
const approvalBusy = ref(false)
const historyOpen = ref(false)
const conversations = ref([])
const confirmDelete = ref(null)
const deleting = ref(false)
const menuOpen = ref(false)
const menuWrap = ref(null)

let nextId = 1
let currentAgent = ''
let activeConversationId = null

function pushMessage(role, content = '') {
  const message = reactive({
    id: nextId++,
    role,
    content,
    pending: false,
    error: false,
  })
  messages.value.push(message)
  return message
}

function scrollToBottom() {
  nextTick(() => {
    const el = threadEl.value
    if (el) el.scrollTop = el.scrollHeight
  })
}

watch(messages, scrollToBottom, { deep: true })

function resizeInput() {
  const el = inputEl.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 140) + 'px'
}

function finishStream() {
  streaming.value = false
  activity.value = ''
  currentAgent = ''
  pendingApproval.value = null
  approvalBusy.value = false
}

function handleEvent(event, bubble, isChat = false) {
  switch (event.type) {
    case 'text':
      bubble.pending = false
      bubble.content += event.content || ''
      break
    case 'agent_start':
      currentAgent = event.display_name || event.name || ''
      activity.value = currentAgent
      break
    case 'tool_start':
      activity.value = currentAgent ? `${currentAgent} · ${event.name}` : event.name || ''
      break
    case 'tool_result':
      activity.value = currentAgent
      break
    case 'agent_end':
      activity.value = ''
      currentAgent = ''
      break
    case 'approval_request':
      pendingApproval.value = { request_id: event.request_id, payload: event.payload || {} }
      break
    case 'error':
      bubble.pending = false
      if (bubble.content && !bubble.content.endsWith('\n')) bubble.content += '\n'
      bubble.content += event.content || '请求失败'
      bubble.error = true
      break
    case 'done':
      bubble.pending = false
      if (isChat && event.conversation_id) {
        activeConversationId = event.conversation_id
      }
      if (!bubble.content && !bubble.error) {
        messages.value = messages.value.filter((m) => m.id !== bubble.id)
      }
      finishStream()
      break
    default:
      break
  }
}

async function runStream(path, body) {
  if (streaming.value) return
  streaming.value = true
  activity.value = ''
  currentAgent = ''
  const bubble = pushMessage('assistant', '')
  bubble.pending = true
  try {
    await streamRequest(path, body, (event) =>
      handleEvent(event, bubble, path === '/api/chat'),
    )
    // 连接意外结束时兜底收尾
    if (streaming.value) {
      bubble.pending = false
      if (!bubble.content && !bubble.error) {
        messages.value = messages.value.filter((m) => m.id !== bubble.id)
      }
      finishStream()
    }
  } catch (err) {
    bubble.pending = false
    if (bubble.content && !bubble.content.endsWith('\n')) bubble.content += '\n'
    bubble.content += err.message || '请求失败'
    bubble.error = true
    finishStream()
  }
}

async function send() {
  const text = input.value.trim()
  if (!text || streaming.value) return
  input.value = ''
  resizeInput()
  pushMessage('user', text)
  await runStream('/api/chat', { message: text })
}

async function runQuick(action) {
  menuOpen.value = false
  if (streaming.value) return
  await runStream('/api/quick', { action })
}

async function decideApproval(approved) {
  const pending = pendingApproval.value
  if (!pending || approvalBusy.value) return
  approvalBusy.value = true
  try {
    await api.approve(
      pending.request_id,
      approved,
      approved ? 'ui_user' : 'ui_denied',
    )
    pendingApproval.value = null
  } catch (err) {
    pendingApproval.value = null
    const bubble = pushMessage('assistant', err.message || '审批提交失败')
    bubble.error = true
  } finally {
    approvalBusy.value = false
  }
}

async function cancelStream() {
  try {
    await api.cancel()
  } catch {
    // 流会在 done 事件收尾
  }
}

function onKeydown(event) {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    send()
  }
}

function formatDate(value) {
  if (!value) return ''
  return String(value).slice(0, 16).replace('T', ' ')
}

async function openHistory() {
  try {
    conversations.value = await api.conversations()
  } catch {
    conversations.value = []
  }
  historyOpen.value = true
}

async function openConversation(id) {
  if (streaming.value) return
  historyOpen.value = false
  try {
    await api.saveConversation().catch(() => null)
    const data = await api.openConversation(id)
    activeConversationId = data.conversation_id || id
    messages.value = []
    for (const item of data.messages || []) {
      if (item.role !== 'user' && item.role !== 'assistant') continue
      if (!item.content || !item.content.trim()) continue
      pushMessage(item.role, item.content)
    }
    scrollToBottom()
  } catch (err) {
    const bubble = pushMessage('assistant', err.message || '打开会话失败')
    bubble.error = true
  }
}

async function newChat() {
  if (streaming.value) return
  try {
    await api.newConversation(true)
  } catch {
    // 即使保存失败也开启新对话
  }
  messages.value = []
  pendingApproval.value = null
  historyOpen.value = false
  activeConversationId = null
  nextTick(() => inputEl.value?.focus())
}

function askDelete(item) {
  if (streaming.value) return
  confirmDelete.value = item
}

async function doDelete() {
  const item = confirmDelete.value
  if (!item || deleting.value) return
  deleting.value = true
  try {
    await api.deleteConversation(item.conversation_id)
    conversations.value = conversations.value.filter(
      (c) => c.conversation_id !== item.conversation_id,
    )
    if (activeConversationId === item.conversation_id) {
      messages.value = []
      activeConversationId = null
    }
  } catch (err) {
    const bubble = pushMessage('assistant', err.message || '删除会话失败')
    bubble.error = true
  } finally {
    deleting.value = false
    confirmDelete.value = null
  }
}

function onDocumentClick(event) {
  if (!menuOpen.value) return
  if (menuWrap.value && !menuWrap.value.contains(event.target)) {
    menuOpen.value = false
  }
}

onMounted(() => document.addEventListener('click', onDocumentClick))
onBeforeUnmount(() => document.removeEventListener('click', onDocumentClick))
</script>

<template>
  <div class="page chat-page">
    <header class="page-bar">
      <h1>对话</h1>
      <div class="bar-actions">
        <button class="icon-btn" aria-label="历史" title="历史" @click="openHistory">
          <Icon name="history" :size="17" />
        </button>
        <button
          class="icon-btn"
          aria-label="新建对话"
          title="新建对话"
          :disabled="streaming"
          @click="newChat"
        >
          <Icon name="plus" :size="17" />
        </button>
      </div>
    </header>

    <div ref="threadEl" class="thread-scroll">
      <div class="thread">
        <template v-for="message in messages" :key="message.id">
          <div v-if="message.role === 'user'" class="msg user">
            <div class="bubble">{{ message.content }}</div>
          </div>
          <div v-else class="msg assistant">
            <div class="answer" :class="{ error: message.error }">{{ message.content }}</div>
            <span v-if="message.pending && !message.content" class="typing" aria-hidden="true">
              <i></i><i></i><i></i>
            </span>
          </div>
        </template>
        <div v-if="activity" class="activity">{{ activity }}</div>
      </div>
    </div>

    <div class="composer-wrap">
      <div v-if="menuOpen" ref="menuWrap" class="menu">
        <button
          v-for="action in QUICK_ACTIONS"
          :key="action.id"
          class="menu-item"
          @click="runQuick(action.id)"
        >
          {{ action.label }}
        </button>
      </div>

      <div class="composer">
        <button
          class="icon-btn"
          aria-label="快捷操作"
          title="快捷操作"
          :disabled="streaming"
          @click.stop="menuOpen = !menuOpen"
        >
          <Icon name="plus" :size="17" />
        </button>
        <textarea
          ref="inputEl"
          v-model="input"
          rows="1"
          placeholder="消息"
          aria-label="消息"
          :disabled="streaming"
          @input="resizeInput"
          @keydown="onKeydown"
        ></textarea>
        <button
          v-if="!streaming"
          class="icon-btn primary"
          aria-label="发送"
          title="发送"
          :disabled="!input.trim()"
          @click="send"
        >
          <Icon name="send" :size="17" />
        </button>
        <button
          v-else
          class="icon-btn"
          aria-label="停止"
          title="停止"
          @click="cancelStream"
        >
          <Icon name="stop" :size="17" />
        </button>
      </div>
    </div>

    <transition name="fade">
      <div v-if="historyOpen" class="drawer-overlay" @click.self="historyOpen = false">
        <aside class="drawer" role="dialog" aria-label="历史会话">
          <div class="drawer-head">
            <span>历史</span>
            <button class="icon-btn" aria-label="关闭" @click="historyOpen = false">
              <Icon name="close" :size="16" />
            </button>
          </div>
          <div class="drawer-list">
            <div
              v-for="item in conversations"
              :key="item.conversation_id"
              class="history-row"
            >
              <button
                class="history-item"
                @click="openConversation(item.conversation_id)"
              >
                <span class="history-title">{{ item.title || '未命名' }}</span>
                <span class="history-date">{{ formatDate(item.updated_at) }}</span>
              </button>
              <button
                class="history-delete"
                aria-label="删除会话"
                title="删除会话"
                :disabled="streaming"
                @click="askDelete(item)"
              >
                <Icon name="trash" :size="15" />
              </button>
            </div>
          </div>
        </aside>
      </div>
    </transition>

    <ApprovalDialog
      :pending="pendingApproval"
      :busy="approvalBusy"
      @decide="decideApproval"
    />

    <div
      v-if="confirmDelete"
      class="modal-overlay confirm-overlay"
      @click.self="confirmDelete = null"
    >
      <div class="approval confirm" role="dialog" aria-modal="true" aria-label="删除对话">
        <div class="approval-title">删除对话</div>
        <div class="confirm-name">{{ confirmDelete.title || '未命名' }}</div>
        <div class="approval-actions">
          <button class="btn" :disabled="deleting" @click="confirmDelete = null">取消</button>
          <button class="btn danger" :disabled="deleting" @click="doDelete">删除</button>
        </div>
      </div>
    </div>
  </div>
</template>
