<script setup lang="ts">
import { computed, ref } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import type { ModelDailyDetail } from '@/types/rotation.ts'
import { formatDate, formatTokenCount } from '@/utils/format.ts'
import { Flame, RotateCcw, Brain, Database, Plus } from 'lucide-vue-next'
import { useAccountsStore } from '@/stores/accounts.ts'

const props = defineProps<{
  account: AccountWithStats
}>()

const emit = defineEmits<{
  clearModel: [model: string]
}>()

const accountsStore = useAccountsStore()
const savingModelKey = ref<string | null>(null)
const newModelName = ref('')
const newModelScope = ref<'local' | 'relay' | 'both'>('local')

const COMMON_MODELS = [
  'gemini-4-carbon',
  'gemini-4-neon',
  'gemini-4-hydrogen',
  'gemini-4-argon',
  'gemini-3.8-flash',
  'gemini-helium',
]

function normalizeModelName(modelKey: string): string {
  return String(modelKey || '').replace(/^models\//, '').trim().toLowerCase()
}

function getModelDetail(modelKey: string): ModelDailyDetail | null {
  const today = props.account.today_models || {}
  return today[modelKey] || today[`models/${modelKey}`] || null
}

function getModelReqCount(modelKey: string): number {
  const reqs = props.account.model_requests || {}
  return Number(reqs[modelKey] ?? reqs[`models/${modelKey}`] ?? 0)
}

function getModelScopeOverride(modelKey: string): 'both' | 'local' | 'relay' | null {
  const map = props.account.model_route_scopes || {}
  const norm = normalizeModelName(modelKey)
  const val = map[norm]
  if (val === 'both' || val === 'local' || val === 'relay') return val
  return null
}

const accountScopeLabel = computed(() => {
  const s = props.account.route_scope
  if (s === 'local') return '仅本地'
  if (s === 'relay') return '仅中转'
  return '通用'
})

const displayModels = computed(() => {
  const map = new Map<string, string>()
  for (const raw of Object.keys(props.account.model_requests || {})) {
    const norm = normalizeModelName(raw)
    if (norm && !map.has(norm)) map.set(norm, raw)
  }
  for (const raw of Object.keys(props.account.model_route_scopes || {})) {
    const norm = normalizeModelName(raw)
    if (norm && !map.has(norm)) map.set(norm, norm)
  }
  return [...map.entries()].map(([norm, rawKey]) => ({ norm, rawKey }))
})

async function setModelScope(modelKey: string, scope: 'both' | 'local' | 'relay' | null) {
  const norm = normalizeModelName(modelKey)
  if (!norm || savingModelKey.value) return
  if (getModelScopeOverride(norm) === scope) return
  savingModelKey.value = norm
  try {
    await accountsStore.updateAccountModelRouteScope(props.account.id, norm, scope)
  } finally {
    savingModelKey.value = null
  }
}

async function addModelScopeRule() {
  const norm = normalizeModelName(newModelName.value)
  if (!norm || savingModelKey.value) return
  savingModelKey.value = norm
  try {
    const ok = await accountsStore.updateAccountModelRouteScope(
      props.account.id,
      norm,
      newModelScope.value,
    )
    if (ok) newModelName.value = ''
  } finally {
    savingModelKey.value = null
  }
}
</script>

<template>
  <div class="mt-3 pt-3 border-t border-gray-100 space-y-2 bg-gray-50/80 p-3.5 rounded-xl">
    <div class="flex items-center justify-between text-[11px] font-semibold text-gray-700">
      <span class="flex items-center gap-1.5">
        <Flame class="w-3.5 h-3.5 text-amber-500" />
        <span>各模型今日调用与配额</span>
      </span>
      <span class="text-gray-400 font-normal font-mono">
        最后调用: {{ formatDate(account.last_used) }}
      </span>
    </div>

    <div
      v-if="displayModels.length"
      class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5 pt-1"
    >
      <div
        v-for="item in displayModels"
        :key="item.norm"
        class="p-3 bg-white rounded-xl border border-gray-200/90 flex flex-col justify-between text-xs shadow-2xs gap-2"
      >
        <div>
          <div class="flex items-center justify-between gap-1 font-mono">
            <span
              class="font-semibold text-gray-900 truncate text-[11px]"
              :title="item.norm"
            >
              {{ item.norm }}
            </span>
            <div class="shrink-0 flex items-center gap-1">
              <button
                v-if="account.model_cooldowns && account.model_cooldowns[item.rawKey]"
                type="button"
                class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-rose-50 text-rose-700 hover:bg-rose-100 border border-rose-200 cursor-pointer flex items-center gap-0.5"
                title="点击重置该模型锁定"
                @click="emit('clearModel', item.rawKey)"
              >
                <RotateCcw class="w-2.5 h-2.5" />
                <span>429 ({{ account.model_cooldowns[item.rawKey] }}s)</span>
              </button>
              <span
                v-else-if="account.model_drip_mode && account.model_drip_mode[item.rawKey]"
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-blue-50 text-blue-700 border border-blue-200"
              >
                滴灌
              </span>
              <span
                v-else-if="account.model_rate_limited && account.model_rate_limited[item.rawKey]"
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-50 text-amber-700 border border-amber-200"
              >
                429: {{ account.model_rate_limited[item.rawKey] }}
              </span>
              <span
                v-else
                class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200"
              >
                就绪
              </span>
            </div>
          </div>

          <!-- Usage & Quota Progress Bar -->
          <div
            v-if="getModelDetail(item.rawKey)"
            class="mt-2 space-y-1 font-mono text-[10px]"
          >
            <div class="flex justify-between text-gray-500">
              <span>今日调用: <strong>{{ getModelReqCount(item.rawKey) }}</strong> / {{ getModelDetail(item.rawKey)!.configured_quota }} 次</span>
              <span>{{ Math.round(getModelDetail(item.rawKey)!.quota_used_percent) }}%</span>
            </div>
            <div
              v-if="getModelDetail(item.rawKey)!.configured_token_quota"
              class="flex justify-between text-gray-500"
            >
              <span>今日 Token: <strong>{{ formatTokenCount(getModelDetail(item.rawKey)!.total_tokens) }}</strong> / {{ formatTokenCount(getModelDetail(item.rawKey)!.configured_token_quota) }}</span>
              <span>{{ Math.round(getModelDetail(item.rawKey)!.token_quota_used_percent || 0) }}%</span>
            </div>
            <div
              v-else-if="getModelDetail(item.rawKey)!.total_tokens > 0"
              class="flex justify-between text-gray-400"
            >
              <span>今日 Token: {{ formatTokenCount(getModelDetail(item.rawKey)!.total_tokens) }}</span>
              <span>不限</span>
            </div>
            <div class="w-full bg-gray-100 rounded-full h-1.5 overflow-hidden">
              <div
                class="h-1.5 rounded-full transition-all duration-300"
                :class="[
                  getModelDetail(item.rawKey)!.quota_used_percent >= 100
                    ? 'bg-amber-500'
                    : getModelDetail(item.rawKey)!.quota_used_percent >= 80
                      ? 'bg-amber-400'
                      : 'bg-brand-500',
                ]"
                :style="{ width: `${Math.min(100, Math.round(getModelDetail(item.rawKey)!.quota_used_percent))}%` }"
              />
            </div>
          </div>
          <div
            v-else
            class="mt-1.5 text-[10px] text-gray-500 font-mono"
          >
            今日调用: <strong>{{ getModelReqCount(item.rawKey) }}</strong> 次
          </div>
        </div>

        <!-- Token breakdown pills if available -->
        <div
          v-if="getModelDetail(item.rawKey) && (getModelDetail(item.rawKey)!.reasoning_tokens > 0 || getModelDetail(item.rawKey)!.cached_tokens > 0)"
          class="pt-1.5 border-t border-gray-100 flex items-center gap-1.5 flex-wrap font-mono text-[10px]"
        >
          <span
            v-if="getModelDetail(item.rawKey)!.reasoning_tokens > 0"
            class="inline-flex items-center gap-0.5 text-purple-700 bg-purple-50 px-1.5 py-0.2 rounded border border-purple-200/50"
            title="思考推理 Token"
          >
            <Brain class="w-2.5 h-2.5" />
            <span>{{ getModelDetail(item.rawKey)!.reasoning_tokens.toLocaleString() }}</span>
          </span>
          <span
            v-if="getModelDetail(item.rawKey)!.cached_tokens > 0"
            class="inline-flex items-center gap-0.5 text-teal-700 bg-teal-50 px-1.5 py-0.2 rounded border border-teal-200/50"
            title="命中缓存 Token"
          >
            <Database class="w-2.5 h-2.5" />
            <span>{{ getModelDetail(item.rawKey)!.cached_tokens.toLocaleString() }}</span>
          </span>
        </div>

        <!-- Per-Model Route Scope (跟随 / 通用 / 仅本地 / 仅中转) -->
        <div
          class="pt-1.5 border-t border-gray-100 flex items-center justify-between gap-1.5"
          :class="{ 'opacity-50 pointer-events-none': savingModelKey === item.norm }"
        >
          <span class="text-[10px] text-gray-400 shrink-0">用途</span>
          <div class="inline-flex rounded-md overflow-hidden border border-gray-200 bg-white">
            <button
              type="button"
              class="px-1.5 py-0.5 text-[10px] font-medium cursor-pointer transition-colors"
              :class="getModelScopeOverride(item.norm) === null ? 'bg-gray-600 text-white' : 'text-gray-500 hover:bg-gray-50'"
              :title="`跟随账号默认（当前：${accountScopeLabel}）`"
              @click="setModelScope(item.norm, null)"
            >跟随</button>
            <button
              type="button"
              class="px-1.5 py-0.5 text-[10px] font-medium cursor-pointer transition-colors border-l border-gray-200"
              :class="getModelScopeOverride(item.norm) === 'both' ? 'bg-gray-700 text-white' : 'text-gray-500 hover:bg-gray-50'"
              @click="setModelScope(item.norm, 'both')"
            >通用</button>
            <button
              type="button"
              class="px-1.5 py-0.5 text-[10px] font-medium cursor-pointer transition-colors border-l border-gray-200"
              :class="getModelScopeOverride(item.norm) === 'local' ? 'bg-purple-600 text-white' : 'text-gray-500 hover:bg-gray-50'"
              @click="setModelScope(item.norm, 'local')"
            >仅本地</button>
            <button
              type="button"
              class="px-1.5 py-0.5 text-[10px] font-medium cursor-pointer transition-colors border-l border-gray-200"
              :class="getModelScopeOverride(item.norm) === 'relay' ? 'bg-blue-600 text-white' : 'text-gray-500 hover:bg-gray-50'"
              @click="setModelScope(item.norm, 'relay')"
            >仅中转</button>
          </div>
        </div>
      </div>
    </div>
    <div
      v-else
      class="text-[11px] text-gray-400 italic py-1"
    >
      今日暂无模型调用记录（可在下方提前为指定模型设定本地/中转用途）
    </div>

    <!-- Quick Add Per-Model Route Scope Rule -->
    <div class="pt-2 border-t border-gray-200/70 flex flex-wrap items-center gap-2 text-[11px]">
      <span class="text-gray-500 font-medium">单独设模型用途:</span>
      <input
        v-model="newModelName"
        :list="`model-scope-presets-${account.id}`"
        type="text"
        placeholder="输入或选择模型（如 gemini-4-carbon）"
        class="px-2 py-1 rounded-lg border border-gray-200 bg-white text-[11px] font-mono w-56 outline-none focus:border-brand-500"
        @keydown.enter.prevent="addModelScopeRule"
      >
      <datalist :id="`model-scope-presets-${account.id}`">
        <option v-for="m in COMMON_MODELS" :key="m" :value="m" />
      </datalist>
      <select
        v-model="newModelScope"
        class="px-2 py-1 rounded-lg border border-gray-200 bg-white text-[11px] text-gray-700 cursor-pointer"
      >
        <option value="local">仅本地直连</option>
        <option value="relay">仅中转站</option>
        <option value="both">通用（本地+中转）</option>
      </select>
      <button
        type="button"
        class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-brand-600 text-white hover:bg-brand-700 disabled:opacity-50 cursor-pointer font-medium transition-colors"
        :disabled="!newModelName.trim() || savingModelKey !== null"
        @click="addModelScopeRule"
      >
        <Plus class="w-3 h-3" />
        <span>设定</span>
      </button>
    </div>
  </div>
</template>
