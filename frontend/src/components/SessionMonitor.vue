<template>
  <section class="session-monitor" aria-label="12306 会话状态" aria-live="polite">
    <div class="session-monitor-heading">
      <strong>12306 会话</strong>
      <el-tag :type="statusType" size="small">{{ statusLabel }}</el-tag>
      <span v-if="loading" class="session-monitor-muted">正在读取状态…</span>
    </div>
    <div class="session-monitor-times">
      <span>最后有效：{{ formatLocalTime(monitor.last_valid_at) }}</span>
      <span>首次失效：{{ formatLocalTime(monitor.first_invalid_at) }}</span>
      <span>最近检查：{{ formatLocalTime(monitor.checked_at) }}</span>
    </div>
    <p v-if="monitor.status === 'invalid'" class="session-monitor-invalid" role="alert">
      会话已失效，请重新扫码登录。当前页面和表单将保留，不会自动退出。
    </p>
    <p v-else-if="monitor.status === 'pending'" class="session-monitor-muted">
      后台验证中，等待检查结果。
    </p>
    <p v-else-if="monitor.status === 'unknown'" class="session-monitor-muted">
      尚未取得有效验证结果。
    </p>
    <p v-if="readFailed" class="session-monitor-warning" role="status">
      状态读取失败，已保留上次结果，将在下次刷新时重试；不代表会话失效。
    </p>
    <p class="session-monitor-muted session-monitor-note">
      每 60 秒读取缓存状态，不触发额外验证。
    </p>
  </section>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import api from '../api'

const monitor = ref({
  status: 'unknown',
  checked_at: null,
  last_valid_at: null,
  first_invalid_at: null
})
const loading = ref(false)
const readFailed = ref(false)
let intervalId = null
let controller = null
let disposed = false

const statusLabel = computed(() => ({
  valid: '有效',
  invalid: '失效',
  pending: '暂未验证',
  unknown: '暂未验证'
}[monitor.value.status] || '暂未验证'))

const statusType = computed(() => ({
  valid: 'success',
  invalid: 'danger',
  pending: 'warning',
  unknown: 'info'
}[monitor.value.status] || 'info'))

function formatLocalTime(value) {
  if (!value || typeof value !== 'string') return '暂无'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '暂无' : date.toLocaleString('zh-CN', { hour12: false })
}

async function refreshMonitor() {
  if (disposed || loading.value) return
  loading.value = true
  controller = new AbortController()
  try {
    const response = await api.getSessionMonitor({ signal: controller.signal })
    if (disposed) return
    const data = response?.data
    if (response?.success !== true || !data ||
        !['valid', 'invalid', 'unknown', 'pending'].includes(data.status)) {
      throw new Error('Invalid session monitor response')
    }
    // Whitelist display fields: never render upstream errors or account details.
    monitor.value = {
      status: data.status,
      checked_at: typeof data.checked_at === 'string' ? data.checked_at : null,
      last_valid_at: typeof data.last_valid_at === 'string' ? data.last_valid_at : null,
      first_invalid_at: typeof data.first_invalid_at === 'string' ? data.first_invalid_at : null
    }
    readFailed.value = false
  } catch {
    if (!disposed) readFailed.value = true
  } finally {
    controller = null
    if (!disposed) loading.value = false
  }
}

onMounted(() => {
  refreshMonitor()
  intervalId = window.setInterval(refreshMonitor, 60000)
})

onUnmounted(() => {
  disposed = true
  if (intervalId !== null) window.clearInterval(intervalId)
  controller?.abort()
  controller = null
})
</script>

<style scoped>
.session-monitor {
  margin-bottom: 16px;
  padding: 12px 16px;
  border: 1px solid var(--el-border-color-light, #e4e7ed);
  border-radius: 8px;
  background: var(--el-fill-color-blank, #fff);
  font-size: 13px;
  line-height: 1.6;
}

.session-monitor-heading,
.session-monitor-times {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 16px;
}

.session-monitor-times {
  margin-top: 6px;
}

.session-monitor-muted {
  color: var(--el-text-color-secondary, #909399);
}

.session-monitor-invalid {
  color: var(--el-color-danger, #f56c6c);
  margin-top: 6px;
}

.session-monitor-warning {
  color: var(--el-color-warning-dark-2, #b88230);
  margin-top: 6px;
}

.session-monitor-note {
  margin-top: 4px;
  font-size: 12px;
}
</style>
