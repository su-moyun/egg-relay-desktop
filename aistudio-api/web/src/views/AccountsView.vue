<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { AccountWithStats, EmbeddedBrowserStatus, EmbeddedBrowserKeepaliveRequest } from '@/types/accounts.ts'
import type { RotatorConcurrencyConfig } from '@/types/system.ts'
import { accountsApi } from '@/api/accounts.ts'
import { systemApi } from '@/api/system.ts'
import Button from '@/components/ui/Button.vue'
import AccountTable from '@/components/accounts/AccountTable.vue'
import CookieImportModal from '@/components/modals/CookieImportModal.vue'
import EditAccountModal from '@/components/modals/EditAccountModal.vue'
import EmbeddedBrowserModal from '@/components/modals/EmbeddedBrowserModal.vue'
import {
  Plus,
  RotateCcw,
  ArrowRightLeft,
  BookmarkPlus,
  SlidersHorizontal,
  Trash2,
  Folder,
  Check,
  Puzzle,
  Monitor,
  Timer,
  Gauge,
} from 'lucide-vue-next'
const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const toast = useToastStore()

const importModalOpen = ref(false)
const editModalOpen = ref(false)
const editingAccount = ref<AccountWithStats | null>(null)
const snapshotModalOpen = ref(false)
const snapshotName = ref('')
const snapshotDesc = ref('')
const selectedGroup = ref<string>('ALL')

const browserModalOpen = ref(false)
const browserStatus = ref<EmbeddedBrowserStatus | null>(null)
const savingBrowserKeepalive = ref(false)

// ===== 最高总并发与自动平均分配 =====
const concurrencyConfig = ref<RotatorConcurrencyConfig | null>(null)
const concurrencyForm = ref({
  globalMax: '0',
  autoDistribute: true,
  perAccountFallback: '5',
})
const concurrencyDirty = ref(false)
const savingConcurrency = ref(false)

async function loadConcurrencyConfig() {
  try {
    const cfg = await systemApi.getRotatorConcurrency()
    concurrencyConfig.value = cfg
    if (!concurrencyDirty.value) {
      concurrencyForm.value = {
        globalMax: String(cfg.global_max_concurrency ?? 0),
        autoDistribute: cfg.auto_distribute_concurrency !== false,
        perAccountFallback: String(cfg.per_account_max_concurrency ?? 5),
      }
    }
  } catch {
    // 后端未提供或暂不可用时保留上次状态
  }
}

const concurrencySummary = computed<{
  text: string
  detail: string
  tone: 'emerald' | 'amber' | 'gray'
}>(() => {
  const cfg = concurrencyConfig.value
  if (!cfg) {
    return {
      text: '正在读取并发配置...',
      detail: '',
      tone: 'gray',
    }
  }
  const enabledCount = cfg.enabled_account_count ?? accountsStore.accounts.filter((a) => a.enabled !== false).length
  const autoCount = cfg.auto_account_count ?? 0
  const manualCount = cfg.manual_account_count ?? 0
  const globalMax = cfg.global_max_concurrency ?? 0
  const inflight = cfg.snapshot?.global_inflight ?? 0
  const autoOn = cfg.auto_distribute_concurrency !== false
  const fallback = cfg.per_account_max_concurrency ?? 5
  if (globalMax > 0 && autoOn) {
    return {
      text: `实时总在途 ${inflight}/${globalMax} · ${enabledCount} 个启用账号（${autoCount} 自动均分 / ${manualCount} 单独固定）`,
      detail: `单号默认并发兜底 ${fallback} 路（单独设置的账号优先，不再参与均分）`,
      tone: 'emerald',
    }
  }
  if (globalMax > 0) {
    return {
      text: `实时总在途 ${inflight}/${globalMax} · ${enabledCount} 个启用账号（自动均分已关闭，${manualCount} 个单独设置）`,
      detail: `当前按单号默认并发兜底 ${fallback} 路或单账号单独设置执行`,
      tone: 'amber',
    }
  }
  return {
    text: '填大于 0 的最高总并发并保存，即会自动平均分给全部启用账号',
    detail: `当前 ${enabledCount} 个启用账号 · 单号默认并发兜底 ${fallback} 路 · 自动均分${autoOn ? '已开启' : '已关闭'}`,
    tone: 'gray',
  }
})

const concurrencySummaryClass = computed(() => {
  const tone = concurrencySummary.value.tone
  if (tone === 'emerald') return 'bg-emerald-50/70 border-emerald-200/80 text-emerald-900'
  if (tone === 'amber') return 'bg-amber-50/70 border-amber-200/80 text-amber-900'
  return 'bg-gray-50/70 border-gray-200/80 text-gray-700'
})

const concurrencyPreview = computed(() => {
  const raw = concurrencyForm.value.globalMax.trim()
  const val = raw === '' ? 0 : Number(raw)
  if (!Number.isFinite(val) || val <= 0 || !concurrencyForm.value.autoDistribute) return ''
  const cfg = concurrencyConfig.value
  const enabledCount = cfg?.enabled_account_count ?? accountsStore.accounts.filter((a) => a.enabled !== false).length
  const manualCount = cfg?.manual_account_count ?? 0
  const autoCount = Math.max(0, enabledCount - manualCount)
  if (enabledCount === 0) return '当前没有启用账号，保存后不会产生自动均分额度'
  if (autoCount <= 0) return '当前没有可参与自动均分的启用账号（已全部单独设置并发）'
  const per = Math.floor(val / autoCount)
  const remainder = val % autoCount
  return `保存后预计：${autoCount} 个自动均分账号各 ${per} 路${remainder > 0 ? `（其中 ${remainder} 个额外 +1 路）` : ''}，${manualCount} 个单独设置账号不参与均分`
})

function markConcurrencyDirty() {
  concurrencyDirty.value = true
}

async function handleSaveConcurrency() {
  const gRaw = concurrencyForm.value.globalMax.trim()
  const fRaw = concurrencyForm.value.perAccountFallback.trim()
  const globalMax = gRaw === '' ? 0 : Number(gRaw)
  const perAccount = fRaw === '' ? 5 : Number(fRaw)
  if (!Number.isInteger(globalMax) || globalMax < 0) {
    toast.error('最高总并发必须是非负整数（0 = 不限制）')
    return
  }
  if (!Number.isInteger(perAccount) || perAccount < 0) {
    toast.error('单号默认并发兜底必须是非负整数（0 = 不限制）')
    return
  }
  savingConcurrency.value = true
  try {
    const cfg = await systemApi.updateRotatorConcurrency({
      global_max_concurrency: globalMax,
      per_account_max_concurrency: perAccount,
      auto_distribute_concurrency: concurrencyForm.value.autoDistribute,
    })
    concurrencyConfig.value = cfg
    concurrencyDirty.value = false
    concurrencyForm.value = {
      globalMax: String(cfg.global_max_concurrency ?? globalMax),
      autoDistribute: cfg.auto_distribute_concurrency !== false,
      perAccountFallback: String(cfg.per_account_max_concurrency ?? perAccount),
    }
    await Promise.all([
      accountsStore.fetchAll(),
      systemStore.fetchRotation(),
      loadConcurrencyConfig(),
    ])
    let resultText = '：未启用最高总并发限制'
    if ((cfg.global_max_concurrency ?? 0) > 0 && cfg.auto_distribute_concurrency !== false) {
      resultText = `：${cfg.enabled_account_count ?? 0} 个启用账号（${cfg.auto_account_count ?? 0} 自动均分 / ${cfg.manual_account_count ?? 0} 单独固定）`
    } else if ((cfg.global_max_concurrency ?? 0) > 0) {
      resultText = '：自动均分已关闭'
    }
    toast.success(`并发设置已保存${resultText}`)
  } catch (err) {
    const msg = err instanceof Error ? err.message : '保存并发设置失败'
    toast.error(msg)
    await loadConcurrencyConfig()
  } finally {
    savingConcurrency.value = false
  }
}

async function loadBrowserStatus() {
  try {
    browserStatus.value = await accountsApi.getEmbeddedBrowserStatus()
  } catch {
    // 后端未提供或暂不可用时保留上次状态
  }
}

async function loadData() {
  await Promise.all([
    accountsStore.fetchAll(),
    accountsStore.fetchPresets(),
    accountsStore.fetchGroups(),
    loadBrowserStatus(),
    loadConcurrencyConfig(),
  ])
}

onMounted(loadData)
usePolling(loadData, 8000)

const browserNeedsSetup = computed(() => {
  const s = browserStatus.value
  if (!s || !s.available || s.desktop_managed) return false
  return !s.profile_exists && !s.last_sync_at && !(s.cookie_count && s.cookie_count > 0)
})

const browserBadge = computed<{ label: string; cls: string; dot: string }>(() => {
  const s = browserStatus.value
  if (!s || !s.available) {
    return {
      label: '未配置',
      cls: 'bg-gray-50 text-gray-600 border-gray-200',
      dot: 'bg-gray-400',
    }
  }
  if (s.needs_manual_login || s.phase === 'needs_manual_login' || s.phase === 'error') {
    return {
      label: '需重新登录',
      cls: 'bg-amber-50 text-amber-800 border-amber-200',
      dot: 'bg-amber-500',
    }
  }
  if (browserNeedsSetup.value) {
    return {
      label: s.keepalive_enabled ? '尚未登录（保活未生效）' : '尚未登录',
      cls: 'bg-amber-50 text-amber-800 border-amber-200',
      dot: 'bg-amber-500',
    }
  }
  if (s.keepalive_enabled) {
    return {
      label: '保活生效中',
      cls: 'bg-emerald-50 text-emerald-700 border-emerald-200',
      dot: 'bg-emerald-500',
    }
  }
  return {
    label: '已登录（保活已关）',
    cls: 'bg-gray-50 text-gray-600 border-gray-200',
    dot: 'bg-gray-400',
  }
})

const browserIntervalOptions = computed<number[]>(() => {
  const base = [30, 45, 60, 90, 120]
  const cur = browserStatus.value?.keepalive_interval_minutes
  if (cur && !base.includes(cur)) {
    return [...base, cur].sort((a, b) => a - b)
  }
  return base
})

async function updateBrowserKeepalive(patch: EmbeddedBrowserKeepaliveRequest) {
  savingBrowserKeepalive.value = true
  try {
    browserStatus.value = await accountsApi.setEmbeddedBrowserKeepalive(patch)
    if (patch.enabled === true) {
      toast.success('已开启内置浏览器后台保活')
    } else if (patch.enabled === false) {
      toast.success('已关闭内置浏览器后台保活')
    } else if (patch.interval_minutes) {
      toast.success(`保活周期已更新为 ${patch.interval_minutes} 分钟`)
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : '更新保活设置失败'
    toast.error(msg)
    await loadBrowserStatus()
  } finally {
    savingBrowserKeepalive.value = false
  }
}

function handleBrowserKeepaliveToggle(ev: Event) {
  const checked = (ev.target as HTMLInputElement).checked
  void updateBrowserKeepalive({ enabled: checked })
}

function handleBrowserIntervalChange(ev: Event) {
  const minutes = Number((ev.target as HTMLSelectElement).value)
  if (!Number.isFinite(minutes) || minutes <= 0) return
  void updateBrowserKeepalive({ interval_minutes: minutes })
}

async function handleBrowserSynced() {
  await Promise.all([accountsStore.fetchAll(), loadBrowserStatus()])
}

const allGroups = computed(() => {
  const set = new Set<string>()
  accountsStore.accounts.forEach((a) => {
    if (a.group) set.add(a.group)
  })
  accountsStore.groups.forEach((g) => {
    if (g) set.add(g)
  })
  return Array.from(set).sort()
})

const filteredAccounts = computed(() => {
  if (selectedGroup.value === 'ALL') {
    return accountsStore.accountRows
  }
  return accountsStore.accountRows.filter((a) => (a.group || 'default') === selectedGroup.value)
})

function handleEditName(acc: AccountWithStats) {
  editingAccount.value = acc
  editModalOpen.value = true
}

async function handleClearAllCooldowns() {
  if (confirm('确定要清除全部账号的所有模型 429 锁定吗？')) {
    await systemStore.clearCooldown()
    await accountsStore.fetchAll()
  }
}

async function handleForceNext() {
  await systemStore.forceNextAccount()
  await accountsStore.fetchAll()
}

async function handleApplyPreset(presetId: string) {
  await accountsStore.applyPreset(presetId)
}

async function handleSaveSnapshot() {
  if (!snapshotName.value.trim()) return
  await accountsStore.createSnapshotPreset(snapshotName.value.trim(), snapshotDesc.value.trim())
  snapshotName.value = ''
  snapshotDesc.value = ''
  snapshotModalOpen.value = false
}

async function handleDeletePreset(presetId: string, name: string) {
  if (confirm(`确定删除自定义方案「${name}」吗？`)) {
    await accountsStore.deletePreset(presetId)
  }
}
</script>

<template>
  <div class="space-y-5">
    <!-- Top Action Bar -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
      <div class="flex items-center gap-3">
        <h2 class="text-xl font-bold text-gray-900 tracking-tight">
          账号管理
        </h2>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <Button
          variant="outline"
          size="md"
          :loading="systemStore.resettingCooldown"
          title="清除所有账号的 429 冷却与配额耗尽标记"
          @click="handleClearAllCooldowns"
        >
          <RotateCcw class="w-4 h-4" />
          <span>重置锁定</span>
        </Button>

        <Button
          variant="outline"
          size="md"
          :loading="systemStore.switchingNext"
          title="手动顺延切换至下一个可用账号"
          @click="handleForceNext"
        >
          <ArrowRightLeft class="w-4 h-4" />
          <span>切换下一账号</span>
        </Button>

        <Button
          v-if="!browserStatus?.desktop_managed"
          variant="secondary"
          size="md"
          title="一键拉起本机独立浏览器或无头 VPS 远程画面内嵌登录 Google AI Studio"
          @click="browserModalOpen = true"
        >
          <Monitor class="w-4 h-4" />
          <span>内置浏览器登录</span>
        </Button>

        <Button
          variant="primary"
          size="md"
          @click="importModalOpen = true"
        >
          <Plus class="w-4 h-4" />
          <span>导入 Cookies</span>
        </Button>
      </div>
    </div>

    <!-- Highest Total Concurrency & Auto Average Distribution -->
    <div class="rounded-xl border border-indigo-200/80 bg-white shadow-2xs overflow-hidden">
      <div class="flex items-start gap-2.5 px-3.5 py-3 bg-indigo-50/60 border-b border-indigo-100">
        <Gauge class="w-4 h-4 text-indigo-600 shrink-0 mt-0.5" />
        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="text-xs font-semibold text-indigo-950">最高总并发与自动平均分配</span>
            <span class="text-[11px] font-mono text-indigo-700/80">global_max_concurrency / auto_distribute_concurrency</span>
          </div>
          <p class="mt-0.5 text-[11px] leading-relaxed text-indigo-900/80">
            设大于 0 的最高总并发并开启自动均分后，剩余总并发会自动平均分配给所有未单独设置并发的启用账号；点击下方每行带 ✎ 图标的「并发 ...」按钮，即可为该账号单独设置固定并发 / 单独不限，或恢复自动均分。
          </p>
        </div>
      </div>

      <div class="px-3.5 py-3 space-y-3">
        <div class="flex flex-wrap items-end gap-3">
          <div class="space-y-1">
            <label class="block text-[11px] font-semibold text-gray-700">
              最高总并发 (global_max_concurrency)
            </label>
            <div class="flex items-center gap-1.5">
              <input
                v-model="concurrencyForm.globalMax"
                type="number"
                min="0"
                step="1"
                class="w-28 px-2.5 py-1.5 bg-white border border-gray-200 rounded-lg text-xs font-mono outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500/20"
                placeholder="0 = 不限制"
                @input="markConcurrencyDirty"
              >
              <span class="text-[11px] text-gray-500">路（0 = 不限制）</span>
            </div>
          </div>

          <div class="space-y-1">
            <label class="block text-[11px] font-semibold text-gray-700">
              单号默认并发兜底 (未设总并发时)
            </label>
            <div class="flex items-center gap-1.5">
              <input
                v-model="concurrencyForm.perAccountFallback"
                type="number"
                min="0"
                step="1"
                class="w-24 px-2.5 py-1.5 bg-white border border-gray-200 rounded-lg text-xs font-mono outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500/20"
                placeholder="默认 5"
                @input="markConcurrencyDirty"
              >
              <span class="text-[11px] text-gray-500">路</span>
            </div>
          </div>

          <label class="inline-flex items-center gap-2 px-2.5 py-2 rounded-lg border border-gray-200 bg-gray-50/70 text-xs text-gray-700 cursor-pointer select-none">
            <input
              v-model="concurrencyForm.autoDistribute"
              type="checkbox"
              class="rounded text-indigo-600 focus:ring-indigo-500 focus:ring-offset-0"
              @change="markConcurrencyDirty"
            >
            <span>自动平均分配到未单独设置的账号</span>
          </label>

          <Button
            variant="primary"
            size="sm"
            :loading="savingConcurrency"
            @click="handleSaveConcurrency"
          >
            <Check class="w-3.5 h-3.5" />
            <span>应用并发设置</span>
          </Button>

          <span
            v-if="concurrencyDirty"
            class="text-[11px] font-medium text-amber-600"
          >
            有未保存的修改
          </span>
        </div>

        <div
          class="rounded-lg border px-3 py-2 text-xs"
          :class="concurrencySummaryClass"
        >
          <div class="font-medium">
            {{ concurrencySummary.text }}
          </div>
          <div
            v-if="concurrencySummary.detail"
            class="mt-0.5 text-[11px] opacity-80"
          >
            {{ concurrencySummary.detail }}
          </div>
          <div
            v-if="concurrencyDirty && concurrencyPreview"
            class="mt-0.5 text-[11px] text-indigo-600"
          >
            {{ concurrencyPreview }}
          </div>
        </div>
      </div>
    </div>

    <!-- Embedded Browser Auto Login & Keepalive + Edge Extension Sync -->
    <div class="rounded-xl border border-sky-200/80 bg-white shadow-2xs overflow-hidden">
      <!-- 桌面端托管模式：引导统一使用软件顶部菜单/快捷助手的「内嵌登录」，避免两套入口混淆 -->
      <template v-if="browserStatus?.desktop_managed">
        <div class="flex flex-col sm:flex-row sm:items-start justify-between gap-3 px-3.5 py-3 bg-sky-50/70 border-b border-sky-100">
          <div class="flex items-start gap-2.5 min-w-0">
            <Monitor class="w-4 h-4 text-sky-600 shrink-0 mt-0.5" />
            <div class="text-xs leading-relaxed text-sky-900 min-w-0">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="font-semibold">桌面端内嵌登录托管 + Edge 扩展同步</span>
                <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border border-emerald-200 bg-emerald-50 text-[11px] font-medium text-emerald-700">
                  <span class="w-1.5 h-1.5 rounded-full bg-emerald-500" />
                  <span>桌面端统一保活</span>
                </span>
              </div>
              <p class="mt-1 text-sky-800/90">
                当前运行于 <strong>Egg Relay 桌面端</strong>，请直接使用软件<strong>左上角菜单 / 快捷助手 →「添加 Google 账号（内嵌登录）」</strong>完成登录并自动后台保活，无需在此处重复启动独立浏览器。
              </p>
            </div>
          </div>
          <Button
            v-if="browserStatus?.profile_exists || browserStatus?.running"
            variant="outline"
            size="sm"
            class="shrink-0"
            title="检测到旧的独立浏览器会话，点击查看或停用"
            @click="browserModalOpen = true"
          >
            <Monitor class="w-3.5 h-3.5" />
            <span>管理旧会话</span>
          </Button>
        </div>
      </template>

      <template v-else>
        <!-- 顶部：双模式说明 + 状态标签 -->
        <div class="flex flex-col sm:flex-row sm:items-start justify-between gap-3 px-3.5 py-3 bg-sky-50/70 border-b border-sky-100">
          <div class="flex items-start gap-2.5 min-w-0">
            <Monitor class="w-4 h-4 text-sky-600 shrink-0 mt-0.5" />
            <div class="text-xs leading-relaxed text-sky-900 min-w-0">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="font-semibold">内置浏览器自动登录与保活 + Edge 扩展同步</span>
                <span
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border text-[11px] font-medium"
                  :class="browserBadge.cls"
                >
                  <span class="w-1.5 h-1.5 rounded-full" :class="browserBadge.dot" />
                  <span>{{ browserBadge.label }}</span>
                </span>
                <span
                  v-if="browserStatus?.running"
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border border-sky-200 bg-white text-[11px] font-medium text-sky-700"
                >
                  浏览器运行中
                </span>
              </div>
              <p class="mt-1 text-sky-800/90">
                支持一键拉起<strong>本机独立浏览器</strong>，或无头 VPS 的<strong>远程画面内嵌登录</strong>
                Google AI Studio，并基于<strong>同 IP + 持久化 Profile</strong> 后台自动保活重拉；无桌面服务器也无需安装 VNC。
              </p>
            </div>
          </div>
          <Button
            :variant="browserNeedsSetup ? 'primary' : 'secondary'"
            size="sm"
            class="shrink-0"
            @click="browserModalOpen = true"
          >
            <Monitor class="w-3.5 h-3.5" />
            <span>{{ browserNeedsSetup ? '立即登录并启用保活' : '打开内置浏览器' }}</span>
          </Button>
        </div>

        <!-- 未在内置浏览器登录时的醒目引导条 -->
        <div
          v-if="browserNeedsSetup"
          class="flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 px-3.5 py-2.5 bg-amber-50 border-b border-amber-200/80 text-xs text-amber-900"
        >
          <div class="leading-relaxed">
            <strong>⚠ 后台自动保活尚未生效：</strong>当前内置浏览器中还没有登录过任何 Google 账号（仅通过「导入 Cookies」或 Edge 扩展导入的号不会由内置浏览器自动续期）。
            点击右侧按钮登录一次账号（支持多号），首次采集成功后即按周期全自动保活，避免 401/403 掉线。
          </div>
          <button
            type="button"
            class="px-2.5 py-1 rounded-lg bg-amber-600 text-white hover:bg-amber-700 font-medium text-[11px] shrink-0 cursor-pointer transition-colors"
            @click="browserModalOpen = true"
          >
            去登录账号 →
          </button>
        </div>

        <!-- 中部：保活开关 / 周期 / 同步状态 -->
        <div class="flex flex-wrap items-center gap-2.5 px-3.5 py-2.5 border-b border-sky-100/70 text-xs text-gray-700">
          <label class="inline-flex items-center gap-1.5 select-none cursor-pointer">
            <input
              type="checkbox"
              class="rounded text-brand-600 focus:ring-brand-500 focus:ring-offset-0"
              :checked="browserStatus?.keepalive_enabled === true"
              :disabled="!browserStatus?.available || savingBrowserKeepalive"
              @change="handleBrowserKeepaliveToggle"
            >
            <Timer class="w-3.5 h-3.5 text-gray-500" />
            <span>后台自动保活</span>
          </label>

          <select
            :value="browserStatus?.keepalive_interval_minutes || 90"
            :disabled="!browserStatus?.available || savingBrowserKeepalive"
            class="px-2 py-1 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 disabled:opacity-60"
            title="保活周期"
            @change="handleBrowserIntervalChange"
          >
            <option
              v-for="m in browserIntervalOptions"
              :key="m"
              :value="m"
            >
              每 {{ m }} 分钟
            </option>
          </select>

          <span class="text-gray-400">
            {{ browserStatus?.browser_name || '未检测到可用浏览器' }}
          </span>
          <span
            v-if="browserStatus?.cookie_count"
            class="text-gray-500"
          >
            · 已采集 {{ browserStatus.cookie_count }} 个 Cookie
          </span>
          <span
            v-if="browserStatus?.last_error"
            class="text-rose-600 truncate max-w-full sm:max-w-xs"
            :title="browserStatus.last_error"
          >
            · {{ browserStatus.last_error }}
          </span>
        </div>
      </template>

      <!-- 底部：保留 Edge 扩展提示 -->
      <div class="flex items-start gap-2.5 px-3.5 py-2.5 text-xs leading-relaxed text-sky-900">
        <Puzzle class="w-3.5 h-3.5 text-sky-600 shrink-0 mt-0.5" />
        <div>
          <span class="font-semibold">Edge 扩展自动同步 Cookie：</span>
          在 Edge
          <code class="px-1 py-0.5 rounded bg-sky-100/80 font-mono text-[11px]">edge://extensions</code>
          开启开发者模式后，加载仓库
          <code class="px-1 py-0.5 rounded bg-sky-100/80 font-mono text-[11px]">extension/edge-cookie-sync</code>
          即可自动探测导入包含
          <code class="px-1 py-0.5 rounded bg-sky-100/80 font-mono text-[11px]">HttpOnly</code>
          的 Cookie 并后台保活。
        </div>
      </div>
    </div>

    <!-- Presets & Custom Schemes Ribbon -->
    <div class="bg-white border border-gray-200/80 rounded-xl p-3 shadow-2xs space-y-2.5">
      <div class="flex items-center justify-between text-xs">
        <div class="flex items-center gap-1.5 font-medium text-gray-700">
          <SlidersHorizontal class="w-3.5 h-3.5 text-brand-600" />
          <span>账号预设</span>
        </div>
        <button
          type="button"
          class="inline-flex items-center gap-1 text-[11px] font-medium text-brand-600 hover:text-brand-700 bg-brand-50 hover:bg-brand-100/80 px-2 py-1 rounded-md transition-colors cursor-pointer"
          @click="snapshotModalOpen = true"
        >
          <BookmarkPlus class="w-3 h-3" />
          <span>保存当前方案</span>
        </button>
      </div>

      <div class="flex items-center gap-1.5 flex-wrap">
        <div
          v-for="p in accountsStore.presets"
          :key="p.id"
          class="inline-flex items-center rounded-lg border text-xs font-medium transition-all"
          :class="[
            accountsStore.applyingPresetId === p.id
              ? 'bg-brand-100 border-brand-300 text-brand-800'
              : 'bg-gray-50 border-gray-200 text-gray-700 hover:bg-gray-100',
          ]"
        >
          <button
            type="button"
            class="px-2.5 py-1 cursor-pointer flex items-center gap-1"
            :title="p.description || p.name"
            :disabled="accountsStore.applyingPresetId !== null"
            @click="handleApplyPreset(p.id)"
          >
            <span>{{ p.name }}</span>
          </button>
          <button
            v-if="!p.is_system"
            type="button"
            class="pr-1.5 pl-0.5 py-1 text-gray-400 hover:text-rose-600 transition-colors cursor-pointer"
            title="删除此方案"
            @click.stop="handleDeletePreset(p.id, p.name)"
          >
            <Trash2 class="w-3 h-3" />
          </button>
        </div>
      </div>
    </div>

    <!-- Route Scope Guide Tip -->
    <div class="rounded-lg border border-purple-200/70 bg-purple-50/40 px-3 py-2 text-[11px] text-purple-900/90 flex flex-wrap items-center gap-x-2 gap-y-1">
      <span class="font-semibold">额度用途隔离：</span>
      <span>每行可直接切换整个账号为 <strong>通用 / 仅本地 / 仅中转</strong>；点击行右侧 <strong>「按模型设用途」</strong> 可展开模型明细，为单个模型（如 <code class="font-mono">gemini-4-carbon</code>）单独设定仅本地或仅中转（单模型设置优先于账号设置）。</span>
    </div>

    <!-- Group Tabs Filter Bar -->
    <div class="flex items-center justify-between border-b border-gray-200 pb-2 gap-2 flex-wrap">
      <div class="flex items-center gap-1.5 flex-wrap">
        <button
          type="button"
          class="px-3 py-1 rounded-lg text-xs font-medium transition-colors cursor-pointer"
          :class="[
            selectedGroup === 'ALL'
              ? 'bg-gray-900 text-white shadow-2xs'
              : 'text-gray-600 hover:bg-gray-100',
          ]"
          @click="selectedGroup = 'ALL'"
        >
          全部分组 ({{ accountsStore.accounts.length }})
        </button>

        <button
          v-for="grp in allGroups"
          :key="grp"
          type="button"
          class="px-3 py-1 rounded-lg text-xs font-medium transition-colors cursor-pointer flex items-center gap-1"
          :class="[
            selectedGroup === grp
              ? 'bg-brand-600 text-white shadow-2xs'
              : 'text-gray-600 hover:bg-gray-100 bg-white border border-gray-200/80',
          ]"
          @click="selectedGroup = grp"
        >
          <Folder class="w-3 h-3 opacity-70" />
          <span>{{ grp }}</span>
        </button>
      </div>
    </div>

    <!-- Account Table -->
    <AccountTable
      :accounts="filteredAccounts"
      @edit-name="handleEditName"
    />

    <!-- Snapshot Save Modal -->
    <div
      v-if="snapshotModalOpen"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4 backdrop-blur-xs"
    >
      <div class="bg-white rounded-2xl p-5 w-full max-w-md shadow-xl border border-gray-100 space-y-4">
        <h3 class="font-bold text-gray-900 text-base">
          保存账号预设
        </h3>
        <div class="p-2.5 bg-brand-50/70 border border-brand-200/60 rounded-xl text-xs text-brand-900">
          当前方案将包含 <strong>{{ accountsStore.accounts.filter(a => a.enabled !== false).length }}</strong> 个已启用账号
        </div>
        <div class="space-y-3 text-xs">
          <div>
            <label class="block font-medium text-gray-700 mb-1">方案名称</label>
            <input
              v-model="snapshotName"
              type="text"
              placeholder="如：白班专属池、低延迟优先等"
              class="w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500 font-sans"
            >
          </div>
          <div>
            <label class="block font-medium text-gray-700 mb-1">方案备注（可选）</label>
            <input
              v-model="snapshotDesc"
              type="text"
              placeholder="说明此方案的适用场景"
              class="w-full px-3 py-2 border rounded-lg focus:outline-none focus:ring-2 focus:ring-brand-500 font-sans"
            >
          </div>
        </div>
        <div class="flex justify-end gap-2 pt-2">
          <Button
            variant="outline"
            size="sm"
            @click="snapshotModalOpen = false"
          >
            取消
          </Button>
          <Button
            variant="primary"
            size="sm"
            :disabled="!snapshotName.trim()"
            @click="handleSaveSnapshot"
          >
            <Check class="w-3.5 h-3.5" />
            <span>确认保存</span>
          </Button>
        </div>
      </div>
    </div>

    <!-- Cookie Import Modal -->
    <CookieImportModal v-model="importModalOpen" />

    <!-- Embedded Browser Login & Keepalive Modal -->
    <EmbeddedBrowserModal
      v-model="browserModalOpen"
      @synced="handleBrowserSynced"
    />

    <!-- Edit Account Name Modal -->
    <EditAccountModal
      v-model="editModalOpen"
      :account="editingAccount"
    />
  </div>
</template>
