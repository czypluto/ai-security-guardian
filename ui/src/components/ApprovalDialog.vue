<script setup>
import { computed, nextTick, ref, watch } from 'vue'

const props = defineProps({
  pending: { type: Object, default: null },
  busy: { type: Boolean, default: false },
})
const emit = defineEmits(['decide'])

const denyButton = ref(null)
const payload = computed(() => props.pending?.payload || {})
const argsText = computed(() => JSON.stringify(payload.value.arguments || {}, null, 2))

watch(
  () => props.pending,
  (value) => {
    if (value) nextTick(() => denyButton.value?.focus())
  },
)

function onKeydown(event) {
  if (event.key === 'Escape') emit('decide', false)
}
</script>

<template>
  <div
    v-if="pending"
    class="modal-overlay"
    @click.self="emit('decide', false)"
    @keydown="onKeydown"
  >
    <div class="approval" role="dialog" aria-modal="true" aria-label="操作确认">
      <div class="approval-title">需要确认</div>
      <div class="approval-tool">{{ payload.tool || '操作' }}</div>
      <pre class="approval-args">{{ argsText }}</pre>
      <div class="approval-actions">
        <button ref="denyButton" class="btn" :disabled="busy" @click="emit('decide', false)">
          拒绝
        </button>
        <button class="btn primary" :disabled="busy" @click="emit('decide', true)">允许</button>
      </div>
    </div>
  </div>
</template>
