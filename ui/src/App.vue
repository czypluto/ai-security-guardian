<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from './api'
import Icon from './components/Icon.vue'
import OverviewView from './components/OverviewView.vue'
import ChatView from './components/ChatView.vue'

const view = ref('overview')
const state = ref(null)
const online = ref(true)
let timer = null

async function poll() {
  try {
    state.value = await api.state()
    online.value = true
  } catch {
    online.value = false
  }
}

onMounted(() => {
  poll()
  timer = setInterval(poll, 2000)
})
onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <div class="app">
    <aside class="sidebar">
      <div class="brand">安全管家</div>
      <button
        class="nav-item"
        :class="{ active: view === 'overview' }"
        @click="view = 'overview'"
      >
        <Icon name="overview" :size="16" />
        <span>概览</span>
      </button>
      <button
        class="nav-item"
        :class="{ active: view === 'chat' }"
        @click="view = 'chat'"
      >
        <Icon name="chat" :size="16" />
        <span>对话</span>
      </button>
    </aside>

    <main>
      <OverviewView v-show="view === 'overview'" :state="state" :online="online" />
      <ChatView v-show="view === 'chat'" />
    </main>
  </div>
</template>
