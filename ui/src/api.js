// 唯一的前端→Python 通信层：HTTP + NDJSON。
// API 地址由 Electron 通过 ?api=http://127.0.0.1:<port> 传入；
// 直接在浏览器打开 vite dev 时回退到 --api-server 默认端口 8765。
const params = new URLSearchParams(window.location.search)
export const API_BASE = (params.get('api') || 'http://127.0.0.1:8765').replace(/\/$/, '')

async function requestJson(path, { method = 'GET', body } = {}) {
  const res = await fetch(API_BASE + path, {
    method,
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  if (!res.ok) {
    let detail = ''
    try {
      const data = await res.json()
      detail = data.detail || data.error || ''
    } catch {
      // ignore non-json error body
    }
    throw new Error(detail || `HTTP ${res.status}`)
  }
  return res.json()
}

export const api = {
  state: () => requestJson('/api/state'),
  agentStatus: () => requestJson('/api/agent/status'),
  conversations: () => requestJson('/api/conversations').then((r) => r.conversations || []),
  openConversation: (conversation_id) =>
    requestJson('/api/conversations/open', { method: 'POST', body: { conversation_id } }),
  deleteConversation: (conversation_id) =>
    requestJson('/api/conversations/delete', { method: 'POST', body: { conversation_id } }),
  newConversation: (save = true) =>
    requestJson('/api/conversations/new', { method: 'POST', body: { save } }),
  saveConversation: () =>
    requestJson('/api/conversations/save', { method: 'POST', body: {} }),
  approve: (request_id, approved, reason) =>
    requestJson('/api/chat/approval', {
      method: 'POST',
      body: { request_id, approved, reason },
    }),
  cancel: () => requestJson('/api/chat/cancel', { method: 'POST', body: {} }),
  llmSettings: () => requestJson('/api/settings/llm'),
  saveLlmSettings: (body) =>
    requestJson('/api/settings/llm', { method: 'POST', body }),
}

// POST 一个流式端点，按行解析 NDJSON 事件并回调 onEvent。
export async function streamRequest(path, body, onEvent) {
  const res = await fetch(API_BASE + path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    let detail = ''
    try {
      const data = await res.json()
      detail = data.detail || data.error || ''
    } catch {
      // ignore
    }
    throw new Error(detail || `HTTP ${res.status}`)
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let idx
    while ((idx = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, idx).trim()
      buffer = buffer.slice(idx + 1)
      if (!line) continue
      try {
        onEvent(JSON.parse(line))
      } catch {
        // 忽略不完整/损坏行；流继续
      }
    }
  }
  if (buffer.trim()) {
    try {
      onEvent(JSON.parse(buffer))
    } catch {
      // ignore
    }
  }
}
