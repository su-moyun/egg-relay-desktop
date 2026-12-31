<script setup lang="ts">
import { ref, computed, watch, onUnmounted, nextTick } from 'vue'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import {
  accountsApi,
  fetchEmbeddedBrowserScreenshot,
  EMBEDDED_BROWSER_CANVAS_WIDTH,
  EMBEDDED_BROWSER_CANVAS_HEIGHT,
} from '@/api/accounts.ts'
import type {
  EmbeddedBrowserStatus,
  EmbeddedBrowserMode,
  EmbeddedBrowserInput,
  EmbeddedBrowserKeepaliveRequest,
} from '@/types'
import { useToastStore } from '@/stores/toast.ts'
import {
  Monitor,
  Globe,
  Play,
  Square,
  RefreshCw,
  ArrowLeft,
  ArrowRight,
  Send,
  AlertTriangle,
  CheckCircle2,
  Cookie,
  Timer,
  Keyboard,
  Info,
  Loader2,
  UserPlus,
} from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  synced: [status: EmbeddedBrowserStatus]
}>()

const toast = useToastStore()

const status = ref<EmbeddedBrowserStatus | null>(null)
const statusLoading = ref(false)
const statusError = ref('')
const actionError = ref('')
const inputError = ref('')

const modeSelection = ref<EmbeddedBrowserMode>('auto')
const urlInput = ref('')
const textInput = ref('')

const starting = ref(false)
const stopping = ref(false)
const syncing = ref(false)
const savingKeepalive = ref(false)

const shotUrl = ref('')
const shotError = ref('')

const stageEl = ref<HTMLDivElement | null>(null)
const shotEl = ref<HTMLImageElement | null>(null)

// ===== 轮询管理 =====
let statusTimer: number | null = null
let shotTimer: number | null = null
let statusInFlight = false
let shotInFlight = false

const isAvailable = computed(() => status.value?.available === true)
const isRunning = computed(() => status.value?.running === true)

/** 后端解析后的实际运行模式（auto 由 has_gui 决定） */
const effectiveMode = computed<string>(() => {
  const s = status.value
  if (!s) return modeSelection.value
  if (s.mode === 'auto') {
    return s.has_gui ? 'gui' : 'remote'
  }
  return s.mode || modeSelection.value
})

const isRemote = computed(() => effectiveMode.value === 'remote')
const isGui = computed(() => effectiveMode.value === 'gui')
const isRemoteRunning = computed(() => isRunning.value && isRemote.value)

const phase = computed(() => status.value?.phase || 'idle')

const phaseLabel = computed(() => {
  const map: Record<string, string> = {
    idle: '空闲',
    starting: '启动中',
    waiting_login: '等待登录',
    syncing: '同步中',
    logged_in: '登录成功',
    needs_manual_login: '需要手动登录',
    error: '启动/运行出错',
  }
  return map[phase.value] || phase.value
})

const phaseClass = computed(() => {
  switch (phase.value) {
    case 'error':
      return 'bg-rose-50 text-rose-700 border-rose-200'
    case 'needs_manual_login':
      return 'bg-amber-50 text-amber-800 border-amber-200'
    case 'logged_in':
      return 'bg-emerald-50 text-emerald-700 border-emerald-200'
    case 'starting':
    case 'waiting_login':
    case 'syncing':
      return 'bg-sky-50 text-sky-700 border-sky-200'
    default:
      return 'bg-gray-50 text-gray-600 border-gray-200'
  }
})

const intervalOptions = computed<number[]>(() => {
  const base = [60, 90, 120]
  const cur = status.value?.keepalive_interval_minutes
  if (cur && !base.includes(cur)) {
    return [...base, cur].sort((a, b) => a - b)
  }
  return base
})

const importedAccounts = computed(() => status.value?.imported_accounts || [])

// ===== 状态刷新 =====
async function refreshStatus(silent = true) {
  if (statusInFlight) return
  statusInFlight = true
  if (!silent) statusLoading.value = true
  try {
    const prev = status.value
    const res = await accountsApi.getEmbeddedBrowserStatus()
    status.value = res
    statusError.value = ''

    const prevUrl = prev?.current_url || ''
    // 用户未手动改写地址栏时跟随当前页面 URL
    if (!urlInput.value || urlInput.value === prevUrl) {
      urlInput.value = res.current_url || ''
    }

    const prevSyncAt = prev?.last_sync_at ?? 0
    const prevImported = prev?.imported_accounts?.length ?? 0
    const nextImported = res.imported_accounts?.length ?? 0
    if (res.last_sync_at !== prevSyncAt || nextImported > prevImported) {
      emit('synced', res)
    }
  } catch (err) {
    if (!silent) {
      statusError.value = err instanceof Error ? err.message : String(err)
    }
  } finally {
    statusInFlight = false
    if (!silent) statusLoading.value = false
  }
}

function revokeShot() {
  if (shotUrl.value) {
    URL.revokeObjectURL(shotUrl.value)
    shotUrl.value = ''
  }
}

async function tickScreenshot() {
  if (shotInFlight) return
  if (!props.modelValue || !isRemoteRunning.value) return
  if (typeof document !== 'undefined' && document.hidden) return
  shotInFlight = true
  try {
    const url = await fetchEmbeddedBrowserScreenshot()
    const old = shotUrl.value
    shotUrl.value = url
    if (old) {
      URL.revokeObjectURL(old)
    }
    shotError.value = ''
  } catch (err) {
    shotError.value = err instanceof Error ? err.message : '画面获取失败'
  } finally {
    shotInFlight = false
  }
}

function handleVisibilityChange() {
  if (typeof document !== 'undefined' && !document.hidden) {
    void refreshStatus(true)
  }
}

function startTimers() {
  stopTimers()
  void refreshStatus(false)
  statusTimer = window.setInterval(() => {
    if (typeof document !== 'undefined' && document.hidden) return
    void refreshStatus(true)
  }, 1500)
  shotTimer = window.setInterval(() => {
    void tickScreenshot()
  }, 500)
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleVisibilityChange)
  }
}

function stopTimers() {
  if (statusTimer !== null) {
    window.clearInterval(statusTimer)
    statusTimer = null
  }
  if (shotTimer !== null) {
    window.clearInterval(shotTimer)
    shotTimer = null
  }
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      actionError.value = ''
      inputError.value = ''
      shotError.value = ''
      startTimers()
    } else {
      stopTimers()
      revokeShot()
    }
  },
  { immediate: true },
)

// 停止运行 / 切换模式时立刻释放旧画面
watch(isRemoteRunning, (running) => {
  if (!running) {
    revokeShot()
  }
})

onUnmounted(() => {
  stopTimers()
  revokeShot()
})

// ===== 控制动作 =====
async function handleStart() {
  starting.value = true
  actionError.value = ''
  try {
    const res = await accountsApi.startEmbeddedBrowser({ mode: modeSelection.value })
    status.value = res
    if (res.last_error) {
      actionError.value = res.last_error
    }
    if (res.running) {
      toast.success('内置浏览器已启动')
    } else if (res.last_error) {
      toast.error(res.last_error)
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : '启动内置浏览器失败'
    actionError.value = msg
    toast.error(msg)
  } finally {
    starting.value = false
  }
}

async function handleStop() {
  stopping.value = true
  actionError.value = ''
  try {
    const res = await accountsApi.stopEmbeddedBrowser()
    status.value = res
    revokeShot()
    toast.success('内置浏览器已停止')
  } catch (err) {
    const msg = err instanceof Error ? err.message : '停止内置浏览器失败'
    actionError.value = msg
    toast.error(msg)
  } finally {
    stopping.value = false
  }
}

async function handleSync() {
  syncing.value = true
  actionError.value = ''
  try {
    const res = await accountsApi.syncEmbeddedBrowser()
    status.value = res
    if (res.last_sync_ok === false) {
      toast.warning(res.last_sync_message || res.last_error || '同步未成功，请检查浏览器登录状态', 5000)
    } else {
      toast.success(res.last_sync_message || `同步完成，共采集 ${res.cookie_count} 个 Cookie`)
    }
    emit('synced', res)
  } catch (err) {
    const msg = err instanceof Error ? err.message : '抓取同步 Cookie 失败'
    actionError.value = msg
    toast.error(msg)
  } finally {
    syncing.value = false
  }
}

async function updateKeepalive(patch: EmbeddedBrowserKeepaliveRequest) {
  savingKeepalive.value = true
  actionError.value = ''
  try {
    const res = await accountsApi.setEmbeddedBrowserKeepalive(patch)
    status.value = res
    if (patch.trigger_now) {
      toast.success('已触发一次立即抓取同步')
    } else if (patch.enabled === true) {
      toast.success('已开启内置浏览器后台保活')
    } else if (patch.enabled === false) {
      toast.success('已关闭内置浏览器后台保活')
    } else {
      toast.success(`保活周期已更新为 ${patch.interval_minutes} 分钟`)
    }
    emit('synced', res)
  } catch (err) {
    const msg = err instanceof Error ? err.message : '更新保活设置失败'
    actionError.value = msg
    toast.error(msg)
    await refreshStatus(true)
  } finally {
    savingKeepalive.value = false
  }
}

function handleKeepaliveToggle(ev: Event) {
  const checked = (ev.target as HTMLInputElement).checked
  void updateKeepalive({ enabled: checked })
}

function handleIntervalChange(ev: Event) {
  const minutes = Number((ev.target as HTMLSelectElement).value)
  if (!Number.isFinite(minutes) || minutes <= 0) return
  void updateKeepalive({ interval_minutes: minutes })
}

// ===== 远程画面输入 =====
async function sendInput(payload: EmbeddedBrowserInput): Promise<boolean> {
  if (payload.type === 'goto' ? !isRunning.value : !isRemoteRunning.value) return false
  try {
    await accountsApi.sendEmbeddedBrowserInput(payload)
    inputError.value = ''
    return true
  } catch (err) {
    inputError.value = err instanceof Error ? err.message : '输入发送失败'
    return false
  }
}

async function handleAddAccount() {
  if (!isRunning.value) return
  actionError.value = ''
  const ok = await sendInput({
    type: 'goto',
    url: 'https://accounts.google.com/AddSession?continue=https://aistudio.google.com/',
  })
  if (ok) {
    toast.info(
      '已打开 Google 添加账号页面，登录后点击「立即抓取同步 Cookie」即可全部导入',
      5000,
    )
  } else if (inputError.value) {
    actionError.value = inputError.value
    toast.error(inputError.value)
  }
}

function toCanvasCoords(ev: MouseEvent): { x: number; y: number } | null {
  const el = shotEl.value
  if (!el) return null
  const rect = el.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return null
  const rawX = ((ev.clientX - rect.left) / rect.width) * EMBEDDED_BROWSER_CANVAS_WIDTH
  const rawY = ((ev.clientY - rect.top) / rect.height) * EMBEDDED_BROWSER_CANVAS_HEIGHT
  const x = Math.min(Math.max(rawX, 0), EMBEDDED_BROWSER_CANVAS_WIDTH - 1)
  const y = Math.min(Math.max(rawY, 0), EMBEDDED_BROWSER_CANVAS_HEIGHT - 1)
  return { x: Math.round(x), y: Math.round(y) }
}

function focusStage() {
  void nextTick(() => {
    stageEl.value?.focus()
  })
}

function handleCanvasClick(ev: MouseEvent) {
  if (!isRemoteRunning.value) return
  const coords = toCanvasCoords(ev)
  if (!coords) return
  void sendInput({
    type: 'click',
    x: coords.x,
    y: coords.y,
    button: ev.button === 2 ? 'right' : 'left',
  })
  focusStage()
}

function handleCanvasContextMenu(ev: MouseEvent) {
  ev.preventDefault()
  if (!isRemoteRunning.value) return
  const coords = toCanvasCoords(ev)
  if (!coords) return
  void sendInput({ type: 'click', x: coords.x, y: coords.y, button: 'right' })
}

function handleCanvasWheel(ev: WheelEvent) {
  if (!isRemoteRunning.value) return
  const coords = toCanvasCoords(ev)
  if (!coords) return
  void sendInput({
    type: 'wheel',
    x: coords.x,
    y: coords.y,
    delta_y: Math.round(ev.deltaY),
  })
}

function handleSendText() {
  const text = textInput.value
  if (!text) return
  void sendInput({ type: 'insert_text', text })
  textInput.value = ''
  focusStage()
}

function sendKey(key: string) {
  void sendInput({ type: 'key', key })
}

const SPECIAL_KEYS = new Set([
  'Enter',
  'Tab',
  'Backspace',
  'Escape',
  'Delete',
  'ArrowUp',
  'ArrowDown',
  'ArrowLeft',
  'ArrowRight',
  'Home',
  'End',
  'PageUp',
  'PageDown',
])

function handleStageKeydown(ev: KeyboardEvent) {
  if (!isRemoteRunning.value) return
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return
  if (SPECIAL_KEYS.has(ev.key)) {
    ev.preventDefault()
    sendKey(ev.key)
    return
  }
  if (ev.key.length === 1) {
    ev.preventDefault()
    void sendInput({ type: 'insert_text', text: ev.key })
  }
}

function handleGoto() {
  const url = urlInput.value.trim()
  if (!url) return
  void sendInput({ type: 'goto', url })
  focusStage()
}

function handleBack() {
  void sendInput({ type: 'back' })
}

function handleReload() {
  void sendInput({ type: 'reload' })
}

function formatSyncTime(ts: number | undefined | null): string {
  if (!ts) return '尚未同步'
  const ms = ts > 1e12 ? ts : ts * 1000
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return '尚未同步'
  return d.toLocaleString()
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    max-width="2xl"
    title="内置浏览器登录与保活"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <!-- 顶部状态条 -->
      <div class="rounded-xl border border-gray-200 bg-gray-50/70 p-3 space-y-2.5">
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span class="inline-flex items-center gap-1.5 font-semibold text-gray-800">
            <Monitor class="w-4 h-4 text-brand-600" />
            <span>{{ status?.browser_name || '未检测到可用浏览器' }}</span>
          </span>

          <span
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border text-[11px] font-medium"
            :class="phaseClass"
          >
            <span
              v-if="phase === 'starting' || phase === 'waiting_login' || phase === 'syncing'"
              class="w-1.5 h-1.5 rounded-full bg-current animate-pulse"
            />
            <span v-else class="w-1.5 h-1.5 rounded-full bg-current" />
            <span>{{ phaseLabel }}</span>
          </span>

          <span
            v-if="status?.running"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 text-[11px] font-medium"
          >
            <Globe class="w-3 h-3" />
            <span>{{ effectiveMode === 'remote' ? '远程画面模式' : '本机独立窗口模式' }}</span>
          </span>

          <span
            v-if="status?.has_login_creds"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-brand-50 text-brand-700 border border-brand-200 text-[11px] font-medium"
          >
            <CheckCircle2 class="w-3 h-3" />
            <span>已检测到登录凭据</span>
          </span>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <!-- 模式选择 -->
          <select
            v-model="modeSelection"
            :disabled="isRunning || starting || !isAvailable"
            class="px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 disabled:opacity-60"
            title="选择内置浏览器运行模式"
          >
            <option value="auto">
              自动判断 (本机弹窗/VPS远程画面)
            </option>
            <option value="gui">
              本机独立窗口
            </option>
            <option value="remote">
              网页远程画面 (VPS适用)
            </option>
          </select>

          <Button
            v-if="!isRunning"
            variant="primary"
            size="sm"
            :loading="starting"
            :disabled="!isAvailable || statusLoading"
            @click="handleStart"
          >
            <Play class="w-3.5 h-3.5" />
            <span>启动浏览器</span>
          </Button>
          <Button
            v-else
            variant="danger"
            size="sm"
            :loading="stopping"
            @click="handleStop"
          >
            <Square class="w-3.5 h-3.5" />
            <span>停止</span>
          </Button>

          <Button
            variant="secondary"
            size="sm"
            :loading="syncing"
            :disabled="!isAvailable"
            title="立即从浏览器 Profile 抓取 Cookie 并导入账号"
            @click="handleSync"
          >
            <RefreshCw class="w-3.5 h-3.5" />
            <span>立即抓取同步 Cookie</span>
          </Button>

          <Button
            v-if="isRunning"
            variant="secondary"
            size="sm"
            title="打开 Google 添加账号页面以登录更多账号"
            @click="handleAddAccount"
          >
            <UserPlus class="w-3.5 h-3.5" />
            <span>+ 添加其他账号</span>
          </Button>

          <label class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-xs text-gray-700 select-none cursor-pointer">
            <input
              type="checkbox"
              class="rounded text-brand-600 focus:ring-brand-500 focus:ring-offset-0"
              :checked="status?.keepalive_enabled === true"
              :disabled="!isAvailable || savingKeepalive"
              @change="handleKeepaliveToggle"
            >
            <Timer class="w-3.5 h-3.5 text-gray-500" />
            <span>后台保活</span>
          </label>

          <select
            :value="status?.keepalive_interval_minutes || 90"
            :disabled="!isAvailable || savingKeepalive"
            class="px-2 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 disabled:opacity-60"
            title="保活周期"
            @change="handleIntervalChange"
          >
            <option
              v-for="m in intervalOptions"
              :key="m"
              :value="m"
            >
              每 {{ m }} 分钟保活
            </option>
          </select>
        </div>

        <div
          v-if="status?.profile_dir"
          class="text-[11px] text-gray-400 font-mono truncate"
          :title="status.profile_dir"
        >
          Profile: {{ status.profile_dir }}
        </div>
      </div>

      <!-- 不可用引导 -->
      <div
        v-if="(!status && statusError) || (status && !status.available)"
        class="rounded-xl border border-amber-300 bg-amber-50 p-3.5 text-xs text-amber-900 space-y-2"
      >
        <div class="flex items-start gap-2">
          <AlertTriangle class="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
          <div class="space-y-1.5 flex-1 min-w-0">
            <div class="font-semibold">
              当前环境未检测到可用的内置浏览器
            </div>
            <div
              v-if="!status && statusError"
              class="text-rose-700 break-all"
            >
              {{ statusError }}
            </div>
            <div
              v-if="status?.install_hint"
              class="rounded-lg bg-amber-100/70 border border-amber-200 px-2.5 py-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all"
            >
              {{ status.install_hint }}
            </div>
            <div
              v-else
              class="leading-relaxed text-amber-800"
            >
              请先在服务器安装 Chromium / Playwright Chromium 后重试；Linux 无桌面服务器推荐选用「网页远程画面」模式。
            </div>
          </div>
        </div>
      </div>

      <!-- 加载占位 -->
      <div
        v-else-if="!status && statusLoading"
        class="flex items-center justify-center gap-2 py-8 text-xs text-gray-500"
      >
        <Loader2 class="w-4 h-4 animate-spin" />
        <span>正在检测内置浏览器环境...</span>
      </div>

      <!-- 运行模式提示 -->
      <div
        v-if="status?.running && isGui"
        class="rounded-xl border border-emerald-200 bg-emerald-50 p-3 text-xs text-emerald-800 flex items-start gap-2"
      >
        <Monitor class="w-4 h-4 shrink-0 mt-0.5" />
        <div class="leading-relaxed">
          已在本机弹出隔离浏览器窗口，请完成 AI Studio 登录后页面将自动采集并导入。
        </div>
      </div>

      <!-- 远程交互画面 -->
      <div
        v-if="status?.available && (isRemote || modeSelection === 'remote')"
        class="space-y-2"
      >
        <div
          ref="stageEl"
          tabindex="0"
          class="relative rounded-xl overflow-hidden border border-gray-200 bg-gray-900/95 outline-none focus:ring-2 focus:ring-brand-500/40 select-none"
          @keydown="handleStageKeydown"
        >
          <img
            v-if="isRemoteRunning && shotUrl"
            ref="shotEl"
            :src="shotUrl"
            alt="内置浏览器远程画面"
            class="block w-full h-auto cursor-pointer"
            draggable="false"
            @click="handleCanvasClick"
            @contextmenu="handleCanvasContextMenu"
            @wheel.prevent="handleCanvasWheel"
          >
          <div
            v-else
            class="flex flex-col items-center justify-center gap-2 py-10 text-xs text-gray-300"
          >
            <Globe class="w-6 h-6 opacity-60" />
            <span v-if="isRemoteRunning">正在获取远程画面...</span>
            <span v-else>点击「启动浏览器」后在网页内直接操作登录</span>
            <span
              v-if="isRemoteRunning && shotError"
              class="text-rose-300 px-4 text-center break-all"
            >{{ shotError }}</span>
          </div>
        </div>

        <div
          v-if="shotError && isRemoteRunning && shotUrl"
          class="text-[11px] text-amber-700 bg-amber-50 border border-amber-200 rounded-lg px-2.5 py-1.5 break-all"
        >
          画面刷新异常: {{ shotError }}
        </div>

        <!-- 地址栏 / 导航 -->
        <div class="flex items-center gap-1.5">
          <button
            type="button"
            class="p-2 rounded-lg border border-gray-200 bg-white text-gray-600 hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            :disabled="!isRemoteRunning"
            title="后退"
            @click="handleBack"
          >
            <ArrowLeft class="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            class="p-2 rounded-lg border border-gray-200 bg-white text-gray-600 hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            :disabled="!isRemoteRunning"
            title="刷新页面"
            @click="handleReload"
          >
            <RefreshCw class="w-3.5 h-3.5" />
          </button>
          <input
            v-model="urlInput"
            type="text"
            placeholder="https://aistudio.google.com/"
            class="flex-1 min-w-0 px-3 py-1.5 bg-white border border-gray-200 rounded-lg text-xs font-mono outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
            :disabled="!isRemoteRunning"
            @keydown.enter.prevent="handleGoto"
          >
          <Button
            variant="secondary"
            size="sm"
            :disabled="!isRemoteRunning || !urlInput.trim()"
            @click="handleGoto"
          >
            <ArrowRight class="w-3.5 h-3.5" />
            <span>前往</span>
          </Button>
        </div>

        <!-- 文本输入 + 常用按键 -->
        <div class="flex flex-col sm:flex-row sm:items-center gap-1.5">
          <div class="flex-1 min-w-0 flex items-center gap-1.5">
            <input
              v-model="textInput"
              type="text"
              placeholder="输入邮箱 / 密码 / 2FA 验证码，发送到当前焦点输入框"
              class="flex-1 min-w-0 px-3 py-1.5 bg-white border border-gray-200 rounded-lg text-xs outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20"
              :disabled="!isRemoteRunning"
              @keydown.enter.prevent="handleSendText"
            >
            <Button
              variant="primary"
              size="sm"
              :disabled="!isRemoteRunning || !textInput"
              @click="handleSendText"
            >
              <Send class="w-3.5 h-3.5" />
              <span>发送文本</span>
            </Button>
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              class="px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-xs text-gray-700 hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors inline-flex items-center gap-1"
              :disabled="!isRemoteRunning"
              @click="sendKey('Enter')"
            >
              <Keyboard class="w-3.5 h-3.5" />
              <span>Enter</span>
            </button>
            <button
              type="button"
              class="px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-xs text-gray-700 hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
              :disabled="!isRemoteRunning"
              @click="sendKey('Tab')"
            >
              Tab
            </button>
            <button
              type="button"
              class="px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-xs text-gray-700 hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
              :disabled="!isRemoteRunning"
              @click="sendKey('Backspace')"
            >
              Backspace
            </button>
          </div>
        </div>

        <div class="flex items-start gap-1.5 text-[11px] text-gray-500 leading-relaxed">
          <Info class="w-3.5 h-3.5 shrink-0 mt-0.5 text-gray-400" />
          <span>
            点击画面即可聚焦，随后可直接使用键盘输入；「发送文本」通过 <code class="px-1 rounded bg-gray-100 font-mono">insert_text</code> 注入，兼容中文与特殊符号，更稳定。
          </span>
        </div>

        <div
          v-if="inputError"
          class="text-[11px] text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-2.5 py-1.5 break-all"
        >
          输入发送失败: {{ inputError }}
        </div>
      </div>

      <!-- 操作错误 -->
      <div
        v-if="actionError"
        class="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-xl px-3 py-2 break-all"
      >
        {{ actionError }}
      </div>

      <!-- 采集状态 / 日志 / 导入账号 -->
      <div class="rounded-xl border border-gray-200 bg-white p-3 space-y-2.5">
        <div class="flex flex-wrap items-center gap-3 text-xs text-gray-700">
          <span class="inline-flex items-center gap-1.5">
            <Cookie class="w-3.5 h-3.5 text-brand-600" />
            <span>已采集 Cookie:</span>
            <span class="font-semibold text-gray-900">{{ status?.cookie_count ?? 0 }}</span>
            <span>个</span>
          </span>
          <span class="inline-flex items-center gap-1.5 text-gray-500">
            <Timer class="w-3.5 h-3.5" />
            <span>上次同步: {{ formatSyncTime(status?.last_sync_at) }}</span>
          </span>
          <span
            v-if="status?.needs_manual_login"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-amber-50 text-amber-800 border border-amber-200 text-[11px] font-medium"
          >
            <AlertTriangle class="w-3 h-3" />
            <span>Cookie 已失效，需要重新登录</span>
          </span>
        </div>

        <!-- 同步日志 -->
        <div
          v-if="status?.last_sync_message"
          class="rounded-lg px-2.5 py-2 text-[11px] leading-relaxed break-all"
          :class="status.last_sync_ok === false
            ? 'bg-amber-50 border border-amber-200 text-amber-800'
            : 'bg-emerald-50 border border-emerald-200 text-emerald-800'"
        >
          {{ status.last_sync_message }}
        </div>

        <!-- 错误信息 -->
        <div
          v-if="status?.last_error"
          class="rounded-lg px-2.5 py-2 text-[11px] leading-relaxed bg-rose-50 border border-rose-200 text-rose-700 break-all"
        >
          {{ status.last_error }}
        </div>

        <!-- 自动导入成功的账号 -->
        <div
          v-if="importedAccounts.length"
          class="space-y-1.5"
        >
          <div class="text-[11px] font-semibold text-gray-600 uppercase tracking-wider">
            自动导入账号 ({{ importedAccounts.length }})
          </div>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
            <div
              v-for="(acc, idx) in importedAccounts"
              :key="acc.id || acc.email || acc.name || idx"
              class="rounded-lg border border-emerald-200 bg-emerald-50/70 px-2.5 py-2 text-[11px] flex items-start gap-2"
            >
              <CheckCircle2 class="w-3.5 h-3.5 text-emerald-600 shrink-0 mt-0.5" />
              <div class="min-w-0 flex-1">
                <div class="font-semibold text-emerald-900 truncate">
                  {{ acc.name || acc.email || acc.id || '未命名账号' }}
                </div>
                <div class="text-emerald-700/80 truncate">
                  <span v-if="acc.email">{{ acc.email }}</span>
                  <span v-if="acc.auth_user"> · u/{{ acc.auth_user }}</span>
                  <span v-if="acc.tier"> · {{ acc.tier }}</span>
                </div>
              </div>
            </div>
          </div>
        </div>
        <div
          v-else
          class="text-[11px] text-gray-400"
        >
          暂无自动导入账号，完成登录后将自动采集 Cookie 并导入。
        </div>
      </div>
    </div>

    <template #footer>
      <span class="mr-auto text-[11px] text-gray-500">
        支持本机独立浏览器与无头 VPS 远程画面双模式，无需安装 VNC
      </span>
      <Button
        variant="ghost"
        size="sm"
        @click="emit('update:modelValue', false)"
      >
        关闭
      </Button>
    </template>
  </Modal>
</template>
