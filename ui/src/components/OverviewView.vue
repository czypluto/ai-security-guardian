<script setup>
import { computed } from 'vue'

const props = defineProps({
  state: { type: Object, default: null },
  online: { type: Boolean, default: true },
})

const level = computed(() => props.state?.sec_level || 'safe')
const levelText = computed(
  () => ({ safe: '安全', warning: '警告', danger: '危险' })[level.value] || level.value,
)
const threatCount = computed(() => props.state?.threat_count ?? 0)
const firewallOn = computed(() => props.state?.firewall_on !== false)
const defenderOn = computed(() => props.state?.defender_on !== false)
const cpu = computed(() => clamp(props.state?.cpu_usage ?? 0))
const mem = computed(() => clamp(props.state?.mem_usage ?? 0))
const aiStatus = computed(() => {
  const map = {
    idle: '空闲',
    working: '工作中',
    alert: '警报',
    offline: '离线',
    unconfigured: '未配置',
  }
  return map[props.state?.ai_status] || '空闲'
})
const netStatus = computed(() => {
  const map = { normal: '正常', suspicious: '可疑', under_attack: '受攻击' }
  return map[props.state?.net_status] || '正常'
})
const netTone = computed(() => {
  const s = props.state?.net_status
  return s === 'under_attack' ? 'danger' : s === 'suspicious' ? 'warn' : ''
})
const messages = computed(() => props.state?.messages || [])

function clamp(value) {
  return Math.max(0, Math.min(100, Number(value) || 0))
}
</script>

<template>
  <div class="page">
    <header class="page-bar">
      <h1>概览</h1>
    </header>

    <div class="page-body">
      <div v-if="!online && !state" class="offline">无法连接后端</div>

      <template v-else-if="state">
        <div class="status-line">
          <span class="dot" :class="level"></span>
          <span class="status-text">{{ levelText }}</span>
        </div>

        <div class="metrics">
          <div class="metric">
            <div class="metric-value" :class="{ danger: threatCount > 0 }">{{ threatCount }}</div>
            <div class="metric-label">威胁</div>
          </div>
          <div class="metric">
            <div class="metric-value">{{ state.active_connections ?? 0 }}</div>
            <div class="metric-label">连接</div>
          </div>
          <div class="metric">
            <div class="metric-value">{{ state.suspicious_ips ?? 0 }}</div>
            <div class="metric-label">可疑 IP</div>
          </div>
          <div class="metric">
            <div class="metric-value">{{ aiStatus }}</div>
            <div class="metric-label">AI</div>
          </div>
        </div>

        <div class="rows">
          <div class="row">
            <span class="row-name">防火墙</span>
            <span class="row-value" :class="firewallOn ? 'ok' : 'danger'">
              {{ firewallOn ? '开启' : '关闭' }}
            </span>
          </div>
          <div class="row">
            <span class="row-name">Defender</span>
            <span class="row-value" :class="defenderOn ? 'ok' : 'danger'">
              {{ defenderOn ? '开启' : '关闭' }}
            </span>
          </div>
          <div class="row">
            <span class="row-name">网络</span>
            <span class="row-value" :class="netTone">{{ netStatus }}</span>
          </div>
          <div class="row">
            <span class="row-name">CPU</span>
            <div class="bar-track"><div class="bar-fill" :style="{ width: cpu + '%' }"></div></div>
            <span class="row-value mono">{{ Math.round(cpu) }}%</span>
          </div>
          <div class="row">
            <span class="row-name">内存</span>
            <div class="bar-track"><div class="bar-fill" :style="{ width: mem + '%' }"></div></div>
            <span class="row-value mono">{{ Math.round(mem) }}%</span>
          </div>
        </div>

        <section v-if="messages.length" class="events">
          <div class="section-label">事件</div>
          <div v-for="(message, index) in messages" :key="index" class="event">
            {{ message }}
          </div>
        </section>
      </template>
    </div>
  </div>
</template>
