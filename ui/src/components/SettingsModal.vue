<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { api } from '../api'

const props = defineProps({
  open: { type: Boolean, default: false },
})
const emit = defineEmits(['close', 'saved'])

const providers = ref([])
const provider = ref('deepseek')
const apiKey = ref('')
const model = ref('')
const baseUrl = ref('')
const maxTokens = ref('1024')
const temperature = ref('0.7')
const timeout = ref('30')
const saving = ref(false)
const error = ref('')
const keyInput = ref(null)

const current = computed(() => providers.value.find((p) => p.name === provider.value))
const isCustom = computed(() => Boolean(current.value?.custom))

function fillFromCurrent() {
  const item = current.value
  if (!item) return
  model.value = item.configured ? item.model || '' : item.default_model || ''
  baseUrl.value = item.configured ? item.base_url || '' : item.default_base_url || ''
  maxTokens.value = String(item.max_tokens ?? 1024)
  temperature.value = String(item.temperature ?? 0.7)
  timeout.value = String(item.timeout ?? 30)
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return
    error.value = ''
    apiKey.value = ''
    try {
      const data = await api.llmSettings()
      providers.value = data.providers || []
      const configured = [...providers.value]
        .filter((p) => p.configured)
        .sort((a, b) => (a.priority ?? 99) - (b.priority ?? 99))[0]
      provider.value = (configured || providers.value[0])?.name || 'deepseek'
      fillFromCurrent()
    } catch (err) {
      error.value = err.message || '读取配置失败'
    }
    nextTick(() => keyInput.value?.focus())
  },
)

watch(provider, () => {
  fillFromCurrent()
  apiKey.value = ''
  error.value = ''
})

async function save() {
  if (saving.value || !apiKey.value.trim()) return
  saving.value = true
  error.value = ''
  const payload = {
    provider: provider.value,
    api_key: apiKey.value.trim(),
    model: model.value.trim() || undefined,
  }
  if (isCustom.value) {
    payload.base_url = baseUrl.value.trim()
    if (maxTokens.value !== '') payload.max_tokens = Number(maxTokens.value)
    if (temperature.value !== '') payload.temperature = Number(temperature.value)
    if (timeout.value !== '') payload.timeout = Number(timeout.value)
  }
  try {
    const result = await api.saveLlmSettings(payload)
    emit('saved', result)
    emit('close')
  } catch (err) {
    error.value = err.message || '保存失败'
  } finally {
    saving.value = false
  }
}

function onKeydown(event) {
  if (event.key === 'Escape') emit('close')
}
</script>

<template>
  <div v-if="open" class="modal-overlay" @click.self="emit('close')" @keydown="onKeydown">
    <div class="approval settings" role="dialog" aria-modal="true" aria-label="模型配置">
      <div class="approval-title">模型配置</div>

      <div class="segmented">
        <button
          v-for="item in providers"
          :key="item.name"
          class="seg"
          :class="{ active: provider === item.name }"
          type="button"
          @click="provider = item.name"
        >
          {{ item.label }}
        </button>
      </div>

      <div v-if="current" class="settings-status">
        <span class="dot" :class="current.configured ? '' : 'muted'"></span>
        <span>{{ current.configured ? '已配置' : '未配置' }}</span>
        <span v-if="current.key_hint" class="key-hint">{{ current.key_hint }}</span>
      </div>

      <input
        v-if="isCustom"
        v-model="baseUrl"
        class="text-input"
        type="url"
        autocomplete="off"
        spellcheck="false"
        placeholder="接口地址 URL"
        aria-label="接口地址 URL"
        @keydown.enter="save"
      />
      <input
        ref="keyInput"
        v-model="apiKey"
        class="text-input"
        type="password"
        autocomplete="off"
        spellcheck="false"
        placeholder="API Key"
        aria-label="API Key"
        @keydown.enter="save"
      />
      <input
        v-model="model"
        class="text-input"
        type="text"
        autocomplete="off"
        spellcheck="false"
        placeholder="模型"
        aria-label="模型"
        @keydown.enter="save"
      />

      <div v-if="isCustom" class="field-row">
        <input
          v-model="maxTokens"
          class="text-input"
          inputmode="numeric"
          placeholder="最大 Tokens"
          aria-label="最大 Tokens"
          @keydown.enter="save"
        />
        <input
          v-model="temperature"
          class="text-input"
          inputmode="decimal"
          placeholder="温度"
          aria-label="温度"
          @keydown.enter="save"
        />
        <input
          v-model="timeout"
          class="text-input"
          inputmode="numeric"
          placeholder="超时（秒）"
          aria-label="超时（秒）"
          @keydown.enter="save"
        />
      </div>

      <div v-if="error" class="settings-error">{{ error }}</div>

      <div class="approval-actions">
        <button class="btn" type="button" @click="emit('close')">取消</button>
        <button
          class="btn primary"
          type="button"
          :disabled="saving || !apiKey.trim() || (isCustom && (!baseUrl.trim() || !model.trim()))"
          @click="save"
        >
          {{ saving ? '保存中' : '保存' }}
        </button>
      </div>
    </div>
  </div>
</template>
