<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import Badge from '@/components/ui/Badge.vue'
import ModelQuotaGrid from './ModelQuotaGrid.vue'
import {
  CheckCircle2,
  Clock,
  Trash2,
  Edit2,
  Layers,
  RotateCcw,
  AlertCircle,
  RefreshCw,
  Mail,
  Tag,
  Check,
  Gauge,
} from 'lucide-vue-next'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useToastStore } from '@/stores/toast.ts'

const props = defineProps<{
  account: AccountWithStats
  forceExpanded?: boolean
}>()

const emit = defineEmits<{
  delete: []
  editName: []
  clearCooldown: []
  clearModel: [model: string]
}>()

const modelsExpanded = ref(false)

watch(
  () => props.forceExpanded,
  (val) => {
    if (val !== undefined) {
      modelsExpanded.value = val
    }
  },
  { immediate: true },
)

const todayRequests = computed(() => {
  const reqs = props.account.model_requests || {}
  return Object.values(reqs).reduce((sum, count) => sum + (Number(count) || 0), 0)
})

const accountsStore = useAccountsStore()
const toast = useToastStore()
const detectingEmail = ref(false)
const detectingTier = ref(false)
const togglingEnabled = ref(false)
const editingGroup = ref(false)
const groupInput = ref('')
const editingConcurrency = ref(false)
const concurrencyInput = ref('')
const savingRouteScope = ref(false)

const currentRouteScope = computed<'both' | 'local' | 'relay'>(() => {
  const s = props.account.route_scope
  if (s === 'local' || s === 'relay') return s
  return 'both'
})

const modelScopeCount = computed(() => {
  const m = props.account.model_route_scopes
  return m ? Object.keys(m).length : 0
})

async function handleSetRouteScope(scope: 'both' | 'local' | 'relay') {
  if (savingRouteScope.value || currentRouteScope.value === scope) return
  savingRouteScope.value = true
  try {
    await accountsStore.updateAccountRouteScope(props.account.id, scope)
  } finally {
    savingRouteScope.value = false
  }
}
const savingConcurrency = ref(false)

const accountTier = computed(() => {
  return props.account.tier || 'Free'
})

const isEnabled = computed(() => {
  return props.account.enabled !== false
})

const inflightConcurrency = computed(() => {
  const stats = accountsStore.rotationStats?.concurrency?.accounts?.[props.account.id]
  return stats?.inflight || 0
})

const concurrencySource = computed(() => {
  if (!isEnabled.value) return 'disabled'
  const src = props.account.concurrency_source
  if (src) return src
  if (props.account.max_concurrency === null) return 'auto'
  if (typeof props.account.max_concurrency === 'number') return 'manual'
  return 'default'
})

const effectiveConcurrencyLabel = computed(() => {
  const eff = props.account.effective_max_concurrency
  if (eff === undefined || eff === null || eff === 0) return '∞'
  return String(eff)
})

const concurrencyBadge = computed<{ label: string; cls: string; title: string }>(() => {
  const used = inflightConcurrency.value
  if (!isEnabled.value) {
    return {
      label: `并发 ${used} · 已停用`,
      cls: 'bg-gray-100 text-gray-500 border-gray-200',
      title: '账号已停用，点击仍可预设置单独并发',
    }
  }
  const src = concurrencySource.value
  if (src === 'manual') {
    const isUnlimited = props.account.max_concurrency === 0 || props.account.effective_max_concurrency === 0
    return {
      label: isUnlimited ? `并发 ${used}/∞ · 单独不限` : `并发 ${used}/${effectiveConcurrencyLabel.value} · 单独设置`,
      cls: 'bg-purple-50 text-purple-700 border-purple-300',
      title: '该账号已单独设置并发（不参与最高总并发自动均分），点击可修改或恢复自动',
    }
  }
  if (src === 'auto') {
    return {
      label: `并发 ${used}/${effectiveConcurrencyLabel.value} · 自动均分`,
      cls: 'bg-indigo-50 text-indigo-700 border-indigo-200',
      title: '该账号并发由最高总并发自动平均分配，点击可单独覆盖',
    }
  }
  return {
    label: `并发 ${used}/${effectiveConcurrencyLabel.value} · 默认`,
    cls: 'bg-sky-50 text-sky-700 border-sky-200',
    title: '该账号使用全局单号默认并发兜底，点击可单独覆盖',
  }
})

function startEditConcurrency() {
  if (editingConcurrency.value) {
    cancelEditConcurrency()
    return
  }
  const manual = props.account.max_concurrency
  if (typeof manual === 'number') {
    concurrencyInput.value = String(manual)
  } else if (typeof props.account.effective_max_concurrency === 'number') {
    concurrencyInput.value = String(props.account.effective_max_concurrency)
  } else {
    concurrencyInput.value = ''
  }
  editingConcurrency.value = true
}

function cancelEditConcurrency() {
  editingConcurrency.value = false
  concurrencyInput.value = ''
}

async function saveConcurrency() {
  if (savingConcurrency.value) return
  const raw = concurrencyInput.value.trim()
  if (raw === '') {
    toast.error('请输入非负整数（>=1 固定并发，0 = 单独不限），或点击「恢复自动」')
    return
  }
  const val = Number(raw)
  if (!Number.isInteger(val) || val < 0) {
    toast.error('并发数必须是非负整数（>=1 固定并发，0 = 单独不限）')
    return
  }
  savingConcurrency.value = true
  try {
    const ok = await accountsStore.updateAccountConcurrency(props.account.id, val)
    if (ok) {
      editingConcurrency.value = false
      concurrencyInput.value = ''
    }
  } finally {
    savingConcurrency.value = false
  }
}

async function restoreAutoConcurrency() {
  if (savingConcurrency.value) return
  savingConcurrency.value = true
  try {
    const ok = await accountsStore.updateAccountConcurrency(props.account.id, null)
    if (ok) {
      editingConcurrency.value = false
      concurrencyInput.value = ''
    }
  } finally {
    savingConcurrency.value = false
  }
}

async function handleToggleEnabled() {
  togglingEnabled.value = true
  try {
    await accountsStore.toggleAccountEnabled(props.account.id)
  } finally {
    togglingEnabled.value = false
  }
}

function startEditGroup() {
  groupInput.value = props.account.group || 'default'
  editingGroup.value = true
}

async function saveGroup() {
  if (!editingGroup.value) return
  const target = groupInput.value.trim() || 'default'
  editingGroup.value = false
  if (target !== (props.account.group || 'default')) {
    await accountsStore.updateAccountGroup(props.account.id, target)
  }
}

async function handleDetectEmail() {
  detectingEmail.value = true
  try {
    await accountsStore.detectAccountEmail(props.account.id)
  } finally {
    detectingEmail.value = false
  }
}

async function handleDetectTier() {
  detectingTier.value = true
  try {
    await accountsStore.detectAccountTier(props.account.id)
  } finally {
    detectingTier.value = false
  }
}
</script>

<template>
  <div
    class="relative bg-white border rounded-xl p-3 shadow-2xs transition-all hover:shadow-xs"
    :class="[
      !isEnabled
        ? 'border-gray-200 bg-gray-50/60 opacity-60'
        : account.session_expired
          ? 'border-rose-300 bg-rose-50/20'
          : 'border-gray-200/80 hover:border-gray-300',
    ]"
  >
    <!-- Sub-Account Header Bar -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
      <div class="flex items-center gap-2.5 min-w-0">
        <!-- Enable/Disable Switch -->
        <button
          type="button"
          role="switch"
          :aria-checked="isEnabled"
          :disabled="togglingEnabled"
          class="relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none"
          :class="[isEnabled ? 'bg-emerald-500' : 'bg-gray-300', { 'opacity-50 cursor-wait': togglingEnabled }]"
          title="启用或禁用此账号参与调度"
          @click="handleToggleEnabled"
        >
          <span
            class="pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-sm ring-0 transition duration-200 ease-in-out"
            :class="isEnabled ? 'translate-x-4' : 'translate-x-0'"
          />
        </button>

        <!-- User Index Badge: u/0, u/1... -->
        <span
          class="px-2 py-0.5 rounded-full text-xs font-mono font-bold shrink-0"
          :class="[
            !isEnabled
              ? 'bg-gray-200 text-gray-500'
              : account.session_expired
                ? 'bg-rose-100 text-rose-800 border border-rose-200'
                : 'bg-blue-50 text-blue-700 border border-blue-200/60',
          ]"
        >
          u/{{ account.auth_user }}
        </span>

        <!-- Benefit Tier Badge: Free / Plus / Pro Trial / Pro / Ultra -->
        <button
          type="button"
          class="group inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-mono font-semibold shrink-0 transition-opacity hover:opacity-80 cursor-pointer"
          :class="[
            accountTier.startsWith('Ultra')
              ? 'bg-purple-100 text-purple-800 border border-purple-300'
              : accountTier === 'Pro'
                ? 'bg-amber-100 text-amber-800 border border-amber-300'
                : accountTier === 'Pro_Trial'
                  ? 'bg-amber-50 text-amber-700 border border-amber-300 border-dashed'
                  : accountTier === 'Plus'
                    ? 'bg-emerald-100 text-emerald-800 border border-emerald-300'
                    : 'bg-gray-100 text-gray-600 border border-gray-200/80',
            { 'opacity-50 cursor-wait': detectingTier },
          ]"
          :disabled="detectingTier"
          title="点击向 Google 重新探测订阅等级（顶栏刷新仅刷新列表）"
          @click="handleDetectTier"
        >
          <span>{{ accountTier === 'Pro_Trial' ? 'Pro Trial' : accountTier }}</span>
          <RefreshCw
            class="w-3 h-3 transition-opacity"
            :class="detectingTier ? 'animate-spin opacity-100' : 'opacity-50 group-hover:opacity-100'"
          />
        </button>

        <!-- Group Tag / Inline Editor -->
        <div class="flex items-center">
          <div
            v-if="editingGroup"
            class="flex items-center gap-1"
          >
            <input
              v-model="groupInput"
              type="text"
              class="px-1.5 py-0.5 text-[11px] font-mono border rounded focus:outline-none focus:ring-1 focus:ring-brand-500 w-20"
              placeholder="group"
              @keydown.enter="saveGroup"
              @blur="saveGroup"
            >
            <button
              type="button"
              class="text-emerald-600 hover:text-emerald-700"
              @click="saveGroup"
            >
              <Check class="w-3 h-3" />
            </button>
          </div>
          <button
            v-else
            type="button"
            class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-mono font-medium text-gray-500 bg-gray-100 hover:bg-gray-200/80 transition-colors cursor-pointer border border-gray-200"
            title="点击修改所属分组"
            @click="startEditGroup"
          >
            <Tag class="w-2.5 h-2.5 text-gray-400" />
            <span>{{ account.group || 'default' }}</span>
          </button>
        </div>

        <!-- Account Name & Memo -->
        <div class="truncate">
          <div class="flex items-center gap-1.5">
            <span class="font-semibold text-gray-900 text-xs truncate">
              {{ account.email || account.name || 'Google Account' }}
            </span>
            <button
              type="button"
              class="text-gray-300 hover:text-gray-600 transition-colors cursor-pointer"
              title="重命名账号"
              @click="emit('editName')"
            >
              <Edit2 class="w-3 h-3" />
            </button>
          </div>
          <div class="text-[11px] text-gray-400 font-mono truncate flex items-center gap-1.5">
            <span
              v-if="account.email && account.name && account.name !== account.email"
              class="text-gray-500"
            >{{ account.name }} ·</span>
            <span
              v-else-if="!account.email"
              class="text-amber-600/90 bg-amber-50 px-1 py-0.2 rounded text-[10px] border border-amber-200/50"
            >未记录邮箱</span>
            <span>ID: {{ account.id }}</span>
          </div>
        </div>
      </div>

      <!-- Sub-Account Stats & Quick Status -->
      <div class="flex items-center gap-2 sm:gap-2.5 shrink-0 flex-wrap">
        <div class="flex items-center gap-2 text-xs font-mono">
          <span class="text-gray-700">今日: <strong>{{ todayRequests }}</strong></span>
          <span class="text-gray-400">· 累计: <strong>{{ account.requests || 0 }}</strong></span>
          <Badge
            variant="green"
            size="sm"
          >
            {{ account.success || 0 }}
          </Badge>
          <Badge
            :variant="(account.rate_limited || 0) > 0 ? 'red' : 'gray'"
            size="sm"
          >
            429: {{ account.rate_limited || 0 }}
          </Badge>
        </div>

        <!-- Status Pill -->
        <div
          v-if="!isEnabled"
          class="inline-flex items-center gap-1 text-[11px] font-semibold text-gray-500 bg-gray-100 px-2 py-0.5 rounded-full border border-gray-200"
        >
          <span>已停用</span>
        </div>
        <div
          v-else-if="account.session_expired"
          class="inline-flex items-center gap-1.5 text-[11px] font-semibold text-rose-700 bg-rose-50 px-2 py-0.5 rounded-full border border-rose-200"
          title="该账号登录态已失效，已被系统禁用。更新 Cookie 凭据后可点击恢复。"
        >
          <AlertCircle class="w-3 h-3 text-rose-600" />
          <span>登录态失效</span>
        </div>
        <div
          v-else-if="account.is_available === false"
          class="inline-flex items-center gap-1 text-[11px] font-semibold text-amber-700 bg-amber-50 px-2 py-0.5 rounded-full border border-amber-200"
        >
          <Clock class="w-3 h-3" />
          <span>配额耗尽</span>
        </div>
        <div
          v-else
          class="inline-flex items-center gap-1 text-[11px] font-semibold text-emerald-700 bg-emerald-50 px-2 py-0.5 rounded-full border border-emerald-200"
        >
          <CheckCircle2 class="w-3 h-3" />
          <span>就绪</span>
        </div>

        <!-- Row 1 Action Icons -->
        <div class="flex items-center gap-1 ml-0.5">
          <!-- 恢复按钮 -->
          <button
            v-if="account.session_expired"
            type="button"
            class="px-2 py-0.5 text-[11px] font-medium text-rose-700 bg-rose-100 hover:bg-rose-200 rounded-lg transition-colors cursor-pointer flex items-center gap-1"
            title="解除登录态失效禁用状态并重新测试"
            @click="emit('clearCooldown')"
          >
            <RefreshCw class="w-3 h-3" />
            <span>恢复</span>
          </button>

          <button
            type="button"
            class="p-1 text-gray-400 hover:text-brand-600 hover:bg-gray-100 rounded-lg transition-colors cursor-pointer"
            :class="{ 'opacity-50 cursor-not-allowed': detectingEmail }"
            title="自动探测此子账号邮箱并同步刷新订阅等级"
            :disabled="detectingEmail"
            @click="handleDetectEmail"
          >
            <Mail class="w-3.5 h-3.5" />
          </button>

          <button
            v-if="(account.rate_limited || 0) > 0 && !account.session_expired"
            type="button"
            class="p-1 text-gray-400 hover:text-amber-600 hover:bg-amber-50 rounded-lg transition-colors cursor-pointer"
            title="清除该账号锁定"
            @click="emit('clearCooldown')"
          >
            <RotateCcw class="w-3.5 h-3.5" />
          </button>

          <button
            type="button"
            class="p-1 text-gray-300 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer border-l border-gray-100 pl-1.5 ml-0.5"
            title="删除此子账号"
            @click="emit('delete')"
          >
            <Trash2 class="w-3.5 h-3.5" />
          </button>
        </div>
      </div>
    </div>

    <!-- Row 2: Routing Scope, Per-Model Scope & Concurrency Bar -->
    <div class="mt-2 pt-2 border-t border-gray-100 flex items-center justify-between gap-2 flex-wrap">
      <div class="flex items-center gap-2 flex-wrap">
        <!-- Route Scope Toggle (用途: 通用 / 仅本地 / 仅中转) -->
        <div
          class="inline-flex items-center rounded-lg overflow-hidden border border-gray-200 bg-white shrink-0"
          :class="{ 'opacity-50 pointer-events-none': savingRouteScope }"
          title="设定该账号额度仅供本地直连、仅供中转站，还是两边通用"
        >
          <span class="px-2 py-0.5 text-[10px] font-medium text-gray-400 bg-gray-50 border-r border-gray-200 select-none">用途</span>
          <button
            type="button"
            class="px-2.5 py-0.5 text-[11px] font-medium cursor-pointer transition-colors"
            :class="currentRouteScope === 'both' ? 'bg-gray-700 text-white' : 'text-gray-500 hover:bg-gray-50'"
            @click="handleSetRouteScope('both')"
          >通用</button>
          <button
            type="button"
            class="px-2.5 py-0.5 text-[11px] font-medium cursor-pointer transition-colors border-l border-gray-200"
            :class="currentRouteScope === 'local' ? 'bg-purple-600 text-white' : 'text-gray-500 hover:bg-gray-50'"
            @click="handleSetRouteScope('local')"
          >仅本地</button>
          <button
            type="button"
            class="px-2.5 py-0.5 text-[11px] font-medium cursor-pointer transition-colors border-l border-gray-200"
            :class="currentRouteScope === 'relay' ? 'bg-blue-600 text-white' : 'text-gray-500 hover:bg-gray-50'"
            @click="handleSetRouteScope('relay')"
          >仅中转</button>
        </div>

        <!-- Per-Model Route Scope & Quota Expand Button -->
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-lg border text-[11px] font-medium transition-colors cursor-pointer shrink-0"
          :class="
            modelsExpanded
              ? 'bg-brand-50 text-brand-700 border-brand-200'
              : modelScopeCount > 0
                ? 'bg-purple-50 text-purple-700 border-purple-200 hover:bg-purple-100'
                : 'bg-gray-50 text-gray-600 border-gray-200 hover:bg-gray-100 hover:text-brand-600'
          "
          title="展开/收起各模型今日配额，并可按单个模型分别设定仅本地/仅中转/通用"
          @click="modelsExpanded = !modelsExpanded"
        >
          <Layers class="w-3 h-3" />
          <span>{{ modelScopeCount > 0 ? `模型用途 (${modelScopeCount})` : '按模型设用途' }}</span>
        </button>
      </div>

      <!-- Concurrency Button (click to edit per-account concurrency) -->
      <button
        type="button"
        class="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-lg border text-[11px] font-mono font-semibold shrink-0 transition-all hover:shadow-xs hover:ring-2 hover:ring-indigo-400/35 cursor-pointer"
        :class="[concurrencyBadge.cls, { 'ring-2 ring-purple-400/60': editingConcurrency, 'opacity-50 cursor-wait': savingConcurrency }]"
        :title="concurrencyBadge.title"
        :disabled="savingConcurrency"
        @click="startEditConcurrency"
      >
        <Gauge class="w-3 h-3" />
        <span>{{ concurrencyBadge.label }}</span>
        <Edit2 class="w-2.5 h-2.5 opacity-75 ml-0.5" />
      </button>
    </div>

    <!-- Inline Per-Account Concurrency Editor -->
    <div
      v-if="editingConcurrency"
      class="mt-2.5 rounded-lg border border-purple-200 bg-purple-50/50 px-3 py-2"
    >
      <div class="flex flex-wrap items-center gap-2 text-xs">
        <span class="inline-flex items-center gap-1 font-semibold text-purple-900">
          <Gauge class="w-3.5 h-3.5" />
          <span>单独设置并发</span>
        </span>
        <input
          v-model="concurrencyInput"
          type="number"
          min="0"
          step="1"
          class="w-24 px-2 py-1 bg-white border border-purple-200 rounded-lg text-xs font-mono outline-none focus:border-purple-500 focus:ring-2 focus:ring-purple-500/20"
          placeholder=">=1 或 0"
          @keydown.enter.prevent="saveConcurrency"
          @keydown.esc.prevent="cancelEditConcurrency"
        >
        <button
          type="button"
          class="px-2.5 py-1 rounded-lg bg-purple-600 text-white hover:bg-purple-700 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer text-[11px] font-medium transition-colors"
          :disabled="savingConcurrency"
          @click="saveConcurrency"
        >
          {{ savingConcurrency ? '保存中...' : '保存' }}
        </button>
        <button
          type="button"
          class="px-2.5 py-1 rounded-lg bg-white border border-gray-200 text-gray-700 hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer text-[11px] font-medium transition-colors"
          :disabled="savingConcurrency"
          title="清空单独覆盖，重新参与最高总并发自动平均分配"
          @click="restoreAutoConcurrency"
        >
          恢复自动
        </button>
        <button
          type="button"
          class="px-2.5 py-1 rounded-lg text-gray-500 hover:text-gray-800 hover:bg-gray-100 disabled:opacity-50 cursor-pointer text-[11px] font-medium transition-colors"
          :disabled="savingConcurrency"
          @click="cancelEditConcurrency"
        >
          取消
        </button>
        <span class="text-[11px] text-gray-500 leading-relaxed">
          输入正整数（>=1）= 单独固定并发，不再参与自动均分；输入 <code class="font-mono text-gray-700">0</code> = 该账号单独不限；点击「恢复自动」= 清空覆盖重新参与自动均分。
        </span>
      </div>
    </div>

    <!-- Level 3: Per-Model Independent Quota/Rate Limits -->
    <ModelQuotaGrid
      v-if="modelsExpanded"
      :account="account"
      @clear-model="emit('clearModel', $event)"
    />
  </div>
</template>
