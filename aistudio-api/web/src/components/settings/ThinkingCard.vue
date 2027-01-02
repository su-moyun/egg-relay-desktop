<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { request } from '@/api/client.ts'
import { Brain, Loader2, RefreshCw, Save, X, ChevronDown, ChevronRight } from 'lucide-vue-next'
import { useCollapse } from '@/composables/useCollapse.ts'

const LEVELS = [
  { value: 'off', label: '关闭' },
  { value: 'minimal', label: '最小' },
  { value: 'low', label: '低' },
  { value: 'medium', label: '中' },
  { value: 'high', label: '高' },
] as const

interface Group {
  version: string
  models: string[]
}

const loading = ref(true)
const saving = ref(false)
const error = ref('')
const notice = ref('')

const activeSource = ref<'local' | 'relay'>('local')
const localDefault = ref('low')
const localModels = ref<Record<string, string>>({})
const relayDefault = ref('low')
const relayModels = ref<Record<string, string>>({})
const groups = ref<Group[]>([])
const showAll = ref(false)

const defaultLevel = computed({
  get: () => (activeSource.value === 'relay' ? relayDefault.value : localDefault.value),
  set: (v: string) => {
    if (activeSource.value === 'relay') relayDefault.value = v
    else localDefault.value = v
  },
})
const modelLevels = computed({
  get: () => (activeSource.value === 'relay' ? relayModels.value : localModels.value),
  set: (v: Record<string, string>) => {
    if (activeSource.value === 'relay') relayModels.value = v
    else localModels.value = v
  },
})

const LABEL: Record<string, string> = {
  off: '关闭',
  minimal: '最小',
  low: '低',
  medium: '中',
  high: '高',
}

function levelOf(m: string): string {
  return modelLevels.value[m] || defaultLevel.value
}
function isCustom(m: string): boolean {
  return !!modelLevels.value[m]
}

function setModel(m: string, lv: string) {
  if (lv === defaultLevel.value) {
    const cp = { ...modelLevels.value }
    delete cp[m]
    modelLevels.value = cp
  } else {
    modelLevels.value = { ...modelLevels.value, [m]: lv }
  }
}
function clearModel(m: string) {
  const cp = { ...modelLevels.value }
  delete cp[m]
  modelLevels.value = cp
}

const localCustomCount = computed(() => Object.keys(localModels.value).length)
const relayCustomCount = computed(() => Object.keys(relayModels.value).length)
const customCount = computed(() => Object.keys(modelLevels.value).length)

const visibleGroups = computed(() => {
  if (showAll.value) return groups.value
  // 默认只显示「有单独设置」的模型 + 常用系列（4 / 3.8 / 3.6）
  const common = new Set(['4', '3.8', '3.6'])
  return groups.value
    .map((g) => ({
      version: g.version,
      models: g.models.filter((m) => common.has(g.version) || isCustom(m)),
    }))
    .filter((g) => g.models.length > 0)
})

async function load(forceRefresh = false) {
  loading.value = true
  error.value = ''
  try {
    const endpoint = forceRefresh ? '/thinking-config?refresh=1' : '/thinking-config'
    const d = await request<{
      default: string
      models: Record<string, string>
      relay?: { default: string; models: Record<string, string> }
      levels: string[]
      model_groups: Group[]
    }>(endpoint)
    localDefault.value = d.default || 'low'
    localModels.value = { ...(d.models || {}) }
    relayDefault.value = d.relay?.default || localDefault.value
    relayModels.value = { ...(d.relay?.models || {}) }
    groups.value = d.model_groups || []
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

async function save() {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    await request('/thinking-config', {
      method: 'PUT',
      body: JSON.stringify({
        default: localDefault.value,
        models: localModels.value,
        relay: {
          default: relayDefault.value,
          models: relayModels.value,
        },
      }),
    })
    notice.value = '已保存（本地直连与中转站档位均立即生效）'
    setTimeout(() => (notice.value = ''), 4000)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

const { collapsed, toggle } = useCollapse('thinking')

onMounted(() => load(false))
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
    <div
      class="px-5 py-4 border-b border-gray-100 flex items-start justify-between gap-3 cursor-pointer select-none hover:bg-gray-50/70 transition-colors"
      :class="collapsed ? 'border-b-0' : ''"
      @click="toggle"
    >
      <div class="flex items-start gap-2">
        <component :is="collapsed ? ChevronRight : ChevronDown" class="w-4 h-4 mt-0.5 text-gray-400 shrink-0" />
        <div>
          <h3 class="text-sm font-bold text-gray-900 flex items-center gap-1.5">
            <Brain class="w-4 h-4 text-purple-500" />思考强度（按模型）
          </h3>
          <p class="text-xs text-gray-400 mt-0.5">
            支持「本地直连」与「中转站」分别设置默认档位和按模型覆盖。
            只在客户端没有自己传 <code class="text-gray-600">reasoningEffort</code> 时生效。
            本地直连默认 <span class="text-purple-600 font-semibold">{{ LABEL[localDefault] }}</span><template v-if="localCustomCount">（{{ localCustomCount }} 单独）</template>
            · 中转站默认 <span class="text-blue-600 font-semibold">{{ LABEL[relayDefault] }}</span><template v-if="relayCustomCount">（{{ relayCustomCount }} 单独）</template>。
          </p>
        </div>
      </div>
      <button
        type="button"
        class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer flex items-center gap-1 shrink-0"
        :disabled="loading"
        title="强制向 Google 上游重新拉取最新可用模型列表"
        @click.stop="load(true)"
      >
        <RefreshCw class="w-3.5 h-3.5" :class="loading ? 'animate-spin' : ''" /> 重新读取
      </button>
    </div>

    <div v-show="!collapsed">
    <div v-if="loading" class="px-5 py-8 text-center text-sm text-gray-400">
      <Loader2 class="w-4 h-4 animate-spin inline mr-2" />加载中…
    </div>

    <div v-else class="p-5 space-y-4">
      <!-- 来源切换 + 保存（置顶） -->
      <div class="flex flex-wrap items-center justify-between gap-3 pb-3 border-b border-gray-100">
        <div class="flex items-center gap-2 flex-wrap">
          <div class="flex rounded-lg overflow-hidden border border-gray-200">
            <button
              type="button"
              class="text-xs px-3 py-1.5 font-medium cursor-pointer transition-colors"
              :class="activeSource === 'local' ? 'bg-purple-500 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'"
              @click="activeSource = 'local'"
            >
              本地直连
              <span class="ml-1 text-[10px] opacity-85">({{ LABEL[localDefault] }}<template v-if="localCustomCount">/{{ localCustomCount }}</template>)</span>
            </button>
            <button
              type="button"
              class="text-xs px-3 py-1.5 font-medium cursor-pointer transition-colors"
              :class="activeSource === 'relay' ? 'bg-blue-600 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'"
              @click="activeSource = 'relay'"
            >
              中转站
              <span class="ml-1 text-[10px] opacity-85">({{ LABEL[relayDefault] }}<template v-if="relayCustomCount">/{{ relayCustomCount }}</template>)</span>
            </button>
          </div>
          <button
            type="button"
            class="text-xs px-4 py-1.5 rounded-lg bg-purple-500 text-white font-medium hover:bg-purple-600 cursor-pointer flex items-center gap-1.5 disabled:opacity-50"
            :disabled="saving"
            @click="save"
          >
            <Loader2 v-if="saving" class="w-3.5 h-3.5 animate-spin" />
            <Save v-else class="w-3.5 h-3.5" />
            {{ saving ? '保存中…' : '保存全部' }}
          </button>
        </div>
        <span class="text-[11px] text-gray-400">
          当前编辑：<span class="text-gray-700 font-medium">{{ activeSource === 'relay' ? '中转站（经 Egg Relay 转发）' : '本地直连（直连 :8080）' }}</span>
          · 默认 {{ LABEL[defaultLevel] }}<template v-if="customCount"> · 单独 {{ customCount }} 个</template>
        </span>
      </div>

      <div v-if="error" class="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
        {{ error }}
      </div>
      <div v-if="notice" class="text-xs text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2">
        {{ notice }}
      </div>

      <!-- 默认档位 -->
      <div class="flex items-center gap-2 flex-wrap">
        <span class="text-xs text-gray-500 mr-1">默认档位：</span>
        <button
          v-for="opt in LEVELS"
          :key="opt.value"
          type="button"
          class="text-xs px-3 py-1.5 rounded-lg border cursor-pointer transition-colors"
          :class="
            defaultLevel === opt.value
              ? 'bg-purple-500 text-white border-purple-500'
              : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'
          "
          @click="defaultLevel = opt.value"
        >{{ opt.label }}</button>
        <span class="text-[11px] text-gray-400 ml-1">（所有没单独设置的模型都用它）</span>
      </div>

      <!-- 按模型 -->
      <div class="flex items-center justify-between">
        <span class="text-xs text-gray-500">按模型覆盖：</span>
        <button
          type="button"
          class="text-[11px] px-2 py-1 rounded border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer"
          @click="showAll = !showAll"
        >{{ showAll ? '只看常用' : '展开全部模型' }}</button>
      </div>

      <div class="space-y-3 max-h-[28rem] overflow-y-auto pr-1">
        <div v-for="g in visibleGroups" :key="g.version">
          <div class="text-[11px] font-semibold text-gray-400 mb-1">{{ g.version }}</div>
          <div class="space-y-1">
            <div
              v-for="m in g.models"
              :key="m"
              class="flex items-center gap-2 flex-wrap px-2 py-1.5 rounded-lg"
              :class="isCustom(m) ? 'bg-purple-50/60' : 'hover:bg-gray-50'"
            >
              <span class="text-[11px] font-mono text-gray-700 min-w-[15rem]">{{ m }}</span>
              <div class="flex rounded-md overflow-hidden border border-gray-200">
                <button
                  v-for="opt in LEVELS"
                  :key="opt.value"
                  type="button"
                  class="text-[10px] px-1.5 py-0.5 cursor-pointer"
                  :class="
                    levelOf(m) === opt.value
                      ? 'bg-purple-500 text-white'
                      : 'bg-white text-gray-500 hover:bg-gray-50'
                  "
                  @click="setModel(m, opt.value)"
                >{{ opt.label }}</button>
              </div>
              <span v-if="isCustom(m)" class="text-[10px] text-purple-600">单独设置</span>
              <button
                v-if="isCustom(m)"
                type="button"
                class="text-gray-400 hover:text-rose-500 cursor-pointer"
                title="恢复默认"
                @click="clearModel(m)"
              >
                <X class="w-3 h-3" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
    </div>
  </div>
</template>
