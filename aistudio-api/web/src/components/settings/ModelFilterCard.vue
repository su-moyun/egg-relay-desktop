<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { request } from '@/api/client.ts'
import {
  ArrowUpDown,
  Check,
  ChevronDown,
  ChevronRight,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  SlidersHorizontal,
  Sparkles,
  Star,
  X,
} from 'lucide-vue-next'
import { useCollapse } from '@/composables/useCollapse.ts'
import ModelOnboardModal, { type TemplateCandidate } from './ModelOnboardModal.vue'

interface FilterConfig {
  mode: 'versions' | 'explicit' | 'all'
  versions: string[]
  models: string[]
  sort_by?: 'released_desc' | 'version_desc'
  apply_order_to_v1?: boolean
}

interface Group {
  version: string
  models: string[]
}

interface SeriesGroup {
  series_key: string
  label: string
  wildcard: string
  is_custom_group?: boolean
  versions: string[]
  models: string[]
}

export interface ModelMeta {
  id: string
  displayName: string
  released_at: number | null
  version: string
  major_series: string
  series_label: string
  series_override: string
  is_starred: boolean
  is_new: boolean
  is_custom: boolean
  is_custom_only: boolean
  is_configured: boolean
  trial_blocked: boolean
  access_tiers: string[]
  in_whitelist: boolean
}

interface CatalogPayload {
  config: FilterConfig
  groups: Group[]
  series_groups?: SeriesGroup[]
  custom_groups?: string[]
  models_meta?: ModelMeta[]
  new_models?: ModelMeta[]
  templates?: TemplateCandidate[]
  total_models: number
}

const loading = ref(true)
const saving = ref(false)
const dismissingNew = ref(false)
const togglingStarId = ref('')
const error = ref('')
const notice = ref('')

const mode = ref<FilterConfig['mode']>('versions')
const selectedVersions = ref<string[]>([])
const selectedModels = ref<string[]>([])
const sortBy = ref<'released_desc' | 'version_desc'>('released_desc')
const applyOrderToV1 = ref(false)

const groups = ref<Group[]>([])
const seriesGroups = ref<SeriesGroup[]>([])
const customGroups = ref<string[]>([])
const newGroupName = ref('')
const managingGroup = ref(false)
const modelsMeta = ref<ModelMeta[]>([])
const newModels = ref<ModelMeta[]>([])
const templates = ref<TemplateCandidate[]>([])
const totalModels = ref(0)
const modelSearch = ref('')

// 弹窗状态
const modalOpen = ref(false)
const modalTargetId = ref('')
const modalCreateMode = ref(false)

const metaMap = computed(() => {
  const m = new Map<string, ModelMeta>()
  for (const item of modelsMeta.value) m.set(item.id, item)
  return m
})

const parentSeriesMap = computed(() => {
  const m = new Map<string, string>()
  for (const sg of seriesGroups.value) {
    for (const v of sg.versions) m.set(v, sg.wildcard)
  }
  return m
})

const starredTemplates = computed(() => templates.value.filter((t) => t.is_starred))

const filteredModelsByRelease = computed(() => {
  const kw = modelSearch.value.trim().toLowerCase()
  const sorted = [...modelsMeta.value].sort((a, b) => {
    const ra = a.released_at ?? 0
    const rb = b.released_at ?? 0
    if (rb !== ra) return rb - ra
    return a.id.localeCompare(b.id)
  })
  if (!kw) return sorted
  return sorted.filter(
    (m) =>
      m.id.toLowerCase().includes(kw) ||
      m.displayName.toLowerCase().includes(kw) ||
      m.series_label.toLowerCase().includes(kw) ||
      m.version.toLowerCase().includes(kw)
  )
})

const orderedGroups = computed(() => {
  if (sortBy.value === 'version_desc') return groups.value
  return [...groups.value]
    .map((g) => {
      const sortedModels = [...g.models].sort((a, b) => {
        const ra = metaMap.value.get(a)?.released_at ?? 0
        const rb = metaMap.value.get(b)?.released_at ?? 0
        if (rb !== ra) return rb - ra
        return a.localeCompare(b)
      })
      const maxRel = Math.max(0, ...sortedModels.map((id) => metaMap.value.get(id)?.released_at ?? 0))
      return { version: g.version, models: sortedModels, _maxRel: maxRel }
    })
    .sort((a, b) => b._maxRel - a._maxRel)
    .map(({ version, models }) => ({ version, models }))
})

const filteredGroups = computed(() => {
  const kw = modelSearch.value.trim().toLowerCase()
  if (!kw) return orderedGroups.value
  return orderedGroups.value
    .map((g) => ({
      version: g.version,
      models: g.models.filter((m) => {
        const meta = metaMap.value.get(m)
        return (
          m.toLowerCase().includes(kw) ||
          g.version.toLowerCase().includes(kw) ||
          (meta?.series_label.toLowerCase().includes(kw) ?? false) ||
          (meta?.displayName.toLowerCase().includes(kw) ?? false)
        )
      }),
    }))
    .filter((g) => g.models.length > 0)
})

const allowedCount = computed(() => {
  if (mode.value === 'all') return totalModels.value
  if (mode.value === 'explicit') return selectedModels.value.length
  const verSet = new Set(selectedVersions.value)
  if (modelsMeta.value.length > 0) {
    return modelsMeta.value.filter(
      (m) =>
        verSet.has(m.version) ||
        verSet.has(m.major_series) ||
        (m.major_series === '其他' && verSet.has('其他'))
    ).length
  }
  return groups.value
    .filter((g) => verSet.has(g.version))
    .reduce((n, g) => n + g.models.length, 0)
})

function formatReleaseDate(ts: number | null | undefined): string {
  if (!ts || ts <= 0) return ''
  const d = new Date(ts * 1000)
  const yy = String(d.getUTCFullYear()).slice(-2)
  const mm = String(d.getUTCMonth() + 1).padStart(2, '0')
  const dd = String(d.getUTCDate()).padStart(2, '0')
  return `${yy}-${mm}-${dd}`
}

function applyCatalogPayload(data: CatalogPayload) {
  mode.value = data.config?.mode || 'versions'
  selectedVersions.value = [...(data.config?.versions || [])]
  selectedModels.value = [...(data.config?.models || [])]
  sortBy.value = data.config?.sort_by === 'version_desc' ? 'version_desc' : 'released_desc'
  applyOrderToV1.value = !!data.config?.apply_order_to_v1
  groups.value = data.groups || []
  seriesGroups.value = data.series_groups || []
  customGroups.value = data.custom_groups || []
  modelsMeta.value = data.models_meta || []
  newModels.value = data.new_models || []
  templates.value = data.templates || []
  totalModels.value = data.total_models || 0
}

async function load(forceRefresh = false) {
  loading.value = true
  error.value = ''
  try {
    const endpoint = forceRefresh ? '/model-filter?refresh=1' : '/model-filter'
    const data = await request<CatalogPayload>(endpoint)
    applyCatalogPayload(data)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

function selectAllVisibleModels() {
  const next = new Set(selectedModels.value)
  if (sortBy.value === 'released_desc') {
    for (const m of filteredModelsByRelease.value) next.add(m.id)
  } else {
    for (const g of filteredGroups.value) {
      for (const m of g.models) next.add(m)
    }
  }
  selectedModels.value = [...next].sort()
}

function clearVisibleModels() {
  const toRemove = new Set<string>()
  if (sortBy.value === 'released_desc') {
    for (const m of filteredModelsByRelease.value) toRemove.add(m.id)
  } else {
    for (const g of filteredGroups.value) {
      for (const m of g.models) toRemove.add(m)
    }
  }
  selectedModels.value = selectedModels.value.filter((m) => !toRemove.has(m))
}

async function save() {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    await request('/model-filter', {
      method: 'PUT',
      body: JSON.stringify({
        mode: mode.value,
        versions: selectedVersions.value,
        models: selectedModels.value,
        sort_by: sortBy.value,
        apply_order_to_v1: applyOrderToV1.value,
      }),
    })
    notice.value = '已保存，刷新客户端模型列表即可看到变化'
    setTimeout(() => (notice.value = ''), 4000)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

function toggleVersion(v: string) {
  const i = selectedVersions.value.indexOf(v)
  if (i >= 0) selectedVersions.value.splice(i, 1)
  else selectedVersions.value.push(v)
}

function toggleModel(m: string) {
  const i = selectedModels.value.indexOf(m)
  if (i >= 0) selectedModels.value.splice(i, 1)
  else selectedModels.value.push(m)
}

function selectOnly(target: string[]) {
  selectedVersions.value = [...target]
  mode.value = 'versions'
}

function modernSeriesWildcards(minMajor = 4): string[] {
  const set = new Set<string>()
  for (const sg of seriesGroups.value) {
    const m = /^(\d+)系$/.exec(sg.wildcard)
    if (m && Number(m[1]) >= minMajor) set.add(sg.wildcard)
  }
  for (let n = minMajor; n <= 9; n += 1) {
    set.add(`${n}系`)
  }
  return [...set].sort((a, b) => Number(b.replace(/\D/g, '')) - Number(a.replace(/\D/g, '')))
}

function allowAll() {
  mode.value = 'all'
}

function openCreateModal() {
  modalCreateMode.value = true
  modalTargetId.value = ''
  modalOpen.value = true
}

function openEditModal(id: string) {
  modalCreateMode.value = false
  modalTargetId.value = id
  modalOpen.value = true
}

async function toggleStar(modelId: string, nextVal?: boolean) {
  const meta = metaMap.value.get(modelId)
  const tpl = templates.value.find((t) => t.id === modelId)
  const curStar = meta?.is_starred ?? tpl?.is_starred ?? false
  const targetStar = nextVal !== undefined ? nextVal : !curStar
  togglingStarId.value = modelId
  error.value = ''
  try {
    const resp = await request<{ ok: boolean; starred: string[]; templates: TemplateCandidate[] }>(
      '/models/star',
      {
        method: 'POST',
        body: JSON.stringify({ model_id: modelId, starred: targetStar }),
      }
    )
    syncStarState(resp.starred || [], resp.templates || [])
    notice.value = targetStar
      ? `已将「${modelId}」设为默认参考模板`
      : `已取消「${modelId}」标星（既有配额与规则保持不变）`
    setTimeout(() => (notice.value = ''), 3500)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    togglingStarId.value = ''
  }
}

function syncStarState(starredList: string[], nextTemplates: TemplateCandidate[]) {
  const starSet = new Set(starredList.map((s) => s.toLowerCase()))
  templates.value = nextTemplates
  modelsMeta.value = modelsMeta.value.map((m) => ({
    ...m,
    is_starred: starSet.has(m.id.toLowerCase()),
  }))
  newModels.value = newModels.value.map((m) => ({
    ...m,
    is_starred: starSet.has(m.id.toLowerCase()),
  }))
}

async function dismissAllNew() {
  if (!newModels.value.length) return
  dismissingNew.value = true
  error.value = ''
  try {
    const ids = newModels.value.map((m) => m.id)
    await request('/models/dismiss-new', {
      method: 'POST',
      body: JSON.stringify({ model_ids: ids }),
    })
    const dismissedSet = new Set(ids.map((id) => id.toLowerCase()))
    newModels.value = []
    modelsMeta.value = modelsMeta.value.map((m) =>
      dismissedSet.has(m.id.toLowerCase()) ? { ...m, is_new: false } : m
    )
    notice.value = `已将 ${ids.length} 个新模型标记为已知`
    setTimeout(() => (notice.value = ''), 3000)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    dismissingNew.value = false
  }
}

function handleModalSaved(catalog: Record<string, unknown>) {
  if (catalog && typeof catalog === 'object' && 'config' in catalog) {
    applyCatalogPayload(catalog as unknown as CatalogPayload)
  } else {
    load(false)
  }
  notice.value = '已保存模型接入配置、配额与白名单，立即生效'
  setTimeout(() => (notice.value = ''), 4500)
}

function handleModalDeleted(deletedId: string) {
  load(false)
  notice.value = `已移除自定义模型「${deletedId}」`
  setTimeout(() => (notice.value = ''), 3500)
}

async function createCustomGroup() {
  const name = newGroupName.value.trim()
  if (!name) {
    error.value = '请先输入自建分组名称（如：主力、生图、TTS、10系）'
    return
  }
  managingGroup.value = true
  error.value = ''
  try {
    const resp = await request<{ ok: boolean; custom_groups: string[]; catalog: CatalogPayload }>(
      '/models/groups',
      {
        method: 'POST',
        body: JSON.stringify({ name }),
      }
    )
    if (resp.catalog) {
      applyCatalogPayload(resp.catalog)
    } else {
      customGroups.value = resp.custom_groups || []
    }
    newGroupName.value = ''
    notice.value = `已创建自建分组「${name}」（点击模型右侧 ⚙ 可将该模型归入此分组）`
    setTimeout(() => (notice.value = ''), 4500)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    managingGroup.value = false
  }
}

async function deleteCustomGroup(groupName: string) {
  if (!window.confirm(`确认删除自建分组「${groupName}」吗？\n（仅移除分组，原归属此分组的模型将恢复为自动识别代际）`)) {
    return
  }
  managingGroup.value = true
  error.value = ''
  try {
    const resp = await request<{ ok: boolean; custom_groups: string[]; catalog: CatalogPayload }>(
      `/models/groups/${encodeURIComponent(groupName)}`,
      { method: 'DELETE' }
    )
    if (resp.catalog) {
      applyCatalogPayload(resp.catalog)
    } else {
      customGroups.value = resp.custom_groups || []
    }
    selectedVersions.value = selectedVersions.value.filter(
      (v) => v.toLowerCase() !== groupName.toLowerCase()
    )
    notice.value = `已删除自建分组「${groupName}」`
    setTimeout(() => (notice.value = ''), 3500)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    managingGroup.value = false
  }
}

const { collapsed, toggle } = useCollapse('model-filter')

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
          <h3 class="text-sm font-bold text-gray-900">OpenAI 模型白名单与新模型接入</h3>
          <p class="text-xs text-gray-400 mt-0.5">
            只有允许的模型会出现在 <code class="text-gray-600">/v1/models</code> 里；支持自动识别任意代际（3系～9系及更高）与新模型一键配额接入。当前允许
            <span class="text-brand-600 font-semibold">{{ allowedCount }}</span> / {{ totalModels }} 个。
          </p>
        </div>
      </div>

      <div class="flex items-center gap-2 shrink-0">
        <button
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg border border-brand-200 bg-brand-50 text-brand-700 hover:bg-brand-100 cursor-pointer flex items-center gap-1 font-medium"
          title="手动新增一个尚未在列表出现的新模型并配置配额与白名单"
          @click.stop="openCreateModal()"
        >
          <Plus class="w-3.5 h-3.5" /> 手动新增模型
        </button>
        <button
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer flex items-center gap-1"
          :disabled="loading"
          title="强制向 Google 上游重新拉取最新可用模型列表"
          @click.stop="load(true)"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="loading ? 'animate-spin' : ''" /> 重新读取
        </button>
      </div>
    </div>

    <div v-show="!collapsed">
      <div v-if="loading" class="px-5 py-8 text-center text-sm text-gray-400">
        <Loader2 class="w-4 h-4 animate-spin inline mr-2" />加载中…
      </div>

      <div v-else class="p-5 space-y-4">
        <!-- 保存（置顶，展开即可直接保存） -->
        <div class="flex flex-wrap items-center gap-3 pb-3 border-b border-gray-100">
          <button
            type="button"
            class="text-xs px-4 py-2 rounded-lg bg-brand-500 text-white font-medium hover:bg-brand-600 cursor-pointer flex items-center gap-1.5 disabled:opacity-50"
            :disabled="saving"
            @click="save"
          >
            <Loader2 v-if="saving" class="w-3.5 h-3.5 animate-spin" />
            <Save v-else class="w-3.5 h-3.5" />
            {{ saving ? '保存中…' : '保存' }}
          </button>
          <span class="text-[11px] text-gray-400">
            保存后立即生效，不需要重启服务
          </span>
        </div>

        <!-- 提示 -->
        <div v-if="error" class="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
          {{ error }}
        </div>
        <div v-if="notice" class="text-xs text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2">
          {{ notice }}
        </div>

        <!-- 自建分组快捷栏 -->
        <div class="rounded-xl border border-gray-200/80 bg-gray-50/60 px-3.5 py-2.5 space-y-2">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[11px] font-semibold text-gray-700 shrink-0">自建分组：</span>
            <input
              v-model="newGroupName"
              type="text"
              maxlength="32"
              placeholder="输入新分组名（如：主力、生图、TTS、10系）"
              class="flex-1 min-w-[12rem] px-2.5 py-1 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
              @keyup.enter="createCustomGroup"
            />
            <button
              type="button"
              class="text-xs px-2.5 py-1 rounded-lg border border-brand-200 bg-brand-50 text-brand-700 hover:bg-brand-100 cursor-pointer flex items-center gap-1 font-medium disabled:opacity-50 shrink-0"
              :disabled="managingGroup"
              @click="createCustomGroup"
            >
              <Loader2 v-if="managingGroup" class="w-3 h-3 animate-spin" />
              <Plus v-else class="w-3.5 h-3.5" />
              新建分组
            </button>
          </div>
          <div v-if="customGroups.length" class="flex flex-wrap gap-1.5">
            <span
              v-for="cg in customGroups"
              :key="cg"
              class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-white border border-brand-200 text-[11px] text-gray-800"
            >
              <span>{{ cg }}</span>
              <button
                type="button"
                class="text-gray-400 hover:text-rose-600 cursor-pointer"
                :disabled="managingGroup"
                title="删除此自建分组（模型将恢复自动识别代际）"
                @click="deleteCustomGroup(cg)"
              >
                <X class="w-3 h-3" />
              </button>
            </span>
          </div>
          <div v-else class="text-[11px] text-gray-400">
            暂未自建分组；新建后可在「按版本」中整组勾选，或在任意模型右侧 ⚙ 归入该分组。
          </div>
        </div>

        <!-- 发现新模型提示条 -->
        <div
          v-if="newModels.length > 0"
          class="rounded-xl border border-amber-200 bg-amber-50/70 px-3.5 py-2.5 space-y-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-xs font-semibold text-amber-900 flex items-center gap-1.5">
              <Sparkles class="w-3.5 h-3.5 text-amber-600" />
              发现 {{ newModels.length }} 个上游新增模型，可直接套用参考模板接入配额与权限：
            </span>
            <button
              type="button"
              class="text-[11px] px-2 py-0.5 rounded border border-amber-300 bg-white text-amber-800 hover:bg-amber-100 cursor-pointer disabled:opacity-50"
              :disabled="dismissingNew"
              @click="dismissAllNew"
            >
              {{ dismissingNew ? '处理中…' : '全部标记已知' }}
            </button>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <div
              v-for="nm in newModels"
              :key="nm.id"
              class="inline-flex items-center gap-1.5 bg-white border border-amber-200 rounded-lg px-2 py-1 text-[11px]"
            >
              <span class="font-mono text-gray-800">{{ nm.id }}</span>
              <span v-if="nm.released_at" class="text-[10px] text-gray-400">
                {{ formatReleaseDate(nm.released_at) }}
              </span>
              <button
                type="button"
                class="px-1.5 py-0.5 rounded bg-brand-500 text-white hover:bg-brand-600 cursor-pointer font-medium"
                @click="openEditModal(nm.id)"
              >一键接入</button>
            </div>
          </div>
        </div>

        <!-- 模式 & 排序控制 -->
        <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-2.5">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="text-xs text-gray-500 mr-1">模式：</span>
            <button
              v-for="opt in ([
                ['versions', '按版本'],
                ['explicit', '指定模型'],
                ['all', '全部放开'],
              ] as const)"
              :key="opt[0]"
              type="button"
              class="text-xs px-3 py-1.5 rounded-lg border cursor-pointer transition-colors"
              :class="
                mode === opt[0]
                  ? 'bg-brand-500 text-white border-brand-500'
                  : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'
              "
              @click="mode = opt[0]"
            >
              {{ opt[1] }}
            </button>
          </div>

          <div class="flex items-center gap-3 flex-wrap text-xs">
            <div class="inline-flex items-center gap-1.5">
              <ArrowUpDown class="w-3.5 h-3.5 text-gray-400" />
              <span class="text-gray-500">排序：</span>
              <button
                type="button"
                class="px-2.5 py-1 rounded-lg border cursor-pointer transition-colors"
                :class="
                  sortBy === 'released_desc'
                    ? 'bg-gray-900 text-white border-gray-900'
                    : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'
                "
                @click="sortBy = 'released_desc'"
              >按出场时间（最新在前）</button>
              <button
                type="button"
                class="px-2.5 py-1 rounded-lg border cursor-pointer transition-colors"
                :class="
                  sortBy === 'version_desc'
                    ? 'bg-gray-900 text-white border-gray-900'
                    : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'
                "
                @click="sortBy = 'version_desc'"
              >按代际版本</button>
            </div>

            <label
              class="inline-flex items-center gap-1.5 text-[11px] text-gray-600 cursor-pointer"
              title="勾选并保存后，客户端拉取 /v1/models 也会按模型出场时间由新到旧输出"
            >
              <input v-model="applyOrderToV1" type="checkbox" class="rounded accent-brand-600" />
              <span>同步排序到 /v1/models</span>
            </label>
          </div>
        </div>

        <!-- 快捷（按版本） -->
        <div v-if="mode === 'versions'" class="flex items-center gap-2 flex-wrap text-xs">
          <span class="text-gray-400">快捷：</span>
          <button
            type="button"
            class="px-2 py-1 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
            @click="selectOnly([...modernSeriesWildcards(4), '3.8', '3.6'])"
          >4系～9系+ 及 3.8/3.6</button>
          <button
            type="button"
            class="px-2 py-1 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
            @click="selectOnly(modernSeriesWildcards(4))"
          >仅 4系+（自动含 4.x～9.x+）</button>
          <button
            type="button"
            class="px-2 py-1 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
            @click="allowAll()"
          >全部放开</button>
        </div>

        <!-- 按版本勾选：先整系通配，再细分具体版本 -->
        <div v-if="mode === 'versions'" class="space-y-3">
          <div v-if="seriesGroups.length" class="space-y-1.5">
            <div class="text-[11px] font-medium text-gray-500">
              整系自动通配（勾选整系后，后续新出现的同系子版本如 4.x / 5.x / 6.x～9.x+ 将自动加入白名单）：
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2">
              <button
                v-for="sg in seriesGroups"
                :key="sg.wildcard"
                type="button"
                class="text-left px-3 py-2 rounded-lg border cursor-pointer transition-colors"
                :class="
                  selectedVersions.includes(sg.wildcard)
                    ? 'border-brand-400 bg-brand-50/80'
                    : 'border-gray-200 bg-white hover:bg-gray-50'
                "
                @click="toggleVersion(sg.wildcard)"
              >
                <div class="flex items-center gap-2">
                  <span
                    class="w-4 h-4 rounded border flex items-center justify-center shrink-0"
                    :class="
                      selectedVersions.includes(sg.wildcard)
                        ? 'bg-brand-500 border-brand-500'
                        : 'border-gray-300'
                    "
                  >
                    <Check v-if="selectedVersions.includes(sg.wildcard)" class="w-3 h-3 text-white" />
                  </span>
                  <span class="text-xs font-bold text-gray-900">{{ sg.label }}</span>
                  <span
                    v-if="sg.is_custom_group"
                    class="text-[10px] px-1 py-0.5 rounded bg-brand-50 text-brand-700 border border-brand-200"
                  >自建</span>
                  <span class="text-[11px] text-gray-400">{{ sg.models.length }} 个</span>
                </div>
                <div class="text-[10px] text-gray-400 mt-1 truncate pl-6">
                  {{ sg.models.length ? `含：${sg.models.slice(0, 3).join('、')}` : '暂无模型（点右侧 ⚙ 归入）' }}
                </div>
              </button>
            </div>
          </div>

          <div class="space-y-1.5">
            <div class="text-[11px] font-medium text-gray-500">
              细分具体版本（可精确到小版本，日期后缀模型会自动归入所属代际或「其他」）：
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
              <button
                v-for="g in orderedGroups"
                :key="g.version"
                type="button"
                class="text-left px-3 py-2 rounded-lg border cursor-pointer transition-colors"
                :class="
                  selectedVersions.includes(g.version)
                    ? 'border-brand-300 bg-brand-50/60'
                    : 'border-gray-200 bg-white hover:bg-gray-50'
                "
                @click="toggleVersion(g.version)"
              >
                <div class="flex items-center gap-2">
                  <span
                    class="w-4 h-4 rounded border flex items-center justify-center shrink-0"
                    :class="
                      selectedVersions.includes(g.version)
                        ? 'bg-brand-500 border-brand-500'
                        : 'border-gray-300'
                    "
                  >
                    <Check v-if="selectedVersions.includes(g.version)" class="w-3 h-3 text-white" />
                  </span>
                  <span class="text-sm font-semibold text-gray-900">{{ g.version }}</span>
                  <span class="text-[11px] text-gray-400">{{ g.models.length }} 个</span>
                  <span
                    v-if="parentSeriesMap.get(g.version) && selectedVersions.includes(parentSeriesMap.get(g.version)!)"
                    class="text-[10px] px-1.5 py-0.5 rounded bg-brand-100 text-brand-700"
                  >已被「{{ parentSeriesMap.get(g.version) }}」通配覆盖</span>
                </div>
                <div class="text-[11px] text-gray-400 mt-1 truncate pl-6">
                  {{ g.models.slice(0, 3).join('、') }}{{ g.models.length > 3 ? ' …' : '' }}
                </div>
              </button>
            </div>
          </div>
        </div>

        <!-- 指定模型 -->
        <div v-else-if="mode === 'explicit'" class="space-y-2.5">
          <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
            <input
              v-model="modelSearch"
              type="text"
              placeholder="搜索模型名、代际或分组（如 helium、4系、6系、9系、flash、其他）..."
              class="flex-1 min-w-0 px-3 py-1.5 text-xs bg-gray-50 border border-gray-200 rounded-lg outline-none focus:bg-white focus:border-brand-500"
            />
            <div class="flex items-center gap-2 text-[11px] shrink-0">
              <span class="text-gray-400">
                {{
                  sortBy === 'released_desc'
                    ? `共 ${filteredModelsByRelease.length} / ${totalModels} 个`
                    : `共 ${filteredGroups.length} 组 / ${totalModels} 个`
                }}
              </span>
              <button
                type="button"
                class="px-2 py-1 rounded border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer"
                @click="selectAllVisibleModels"
              >全选当前</button>
              <button
                type="button"
                class="px-2 py-1 rounded border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer"
                @click="clearVisibleModels"
              >清空</button>
            </div>
          </div>

          <div class="space-y-3 max-h-[30rem] overflow-y-auto border border-gray-200/80 rounded-xl p-3 bg-gray-50/30">
            <!-- 出场时间排序平铺列表 -->
            <template v-if="sortBy === 'released_desc'">
              <div v-if="!filteredModelsByRelease.length" class="text-xs text-gray-400 text-center py-4">
                没有匹配「{{ modelSearch }}」的模型
              </div>
              <div class="flex flex-wrap gap-1.5">
                <div
                  v-for="meta in filteredModelsByRelease"
                  :key="meta.id"
                  class="inline-flex items-center rounded-lg border text-[11px] transition-colors overflow-hidden"
                  :class="
                    selectedModels.includes(meta.id)
                      ? 'bg-brand-500 text-white border-brand-500'
                      : 'bg-white text-gray-700 border-gray-200 hover:border-gray-300'
                  "
                >
                  <button
                    type="button"
                    class="px-2 py-1 font-mono cursor-pointer flex items-center gap-1"
                    @click="toggleModel(meta.id)"
                  >
                    <span
                      v-if="meta.is_new"
                      class="text-[9px] px-1 rounded font-sans font-semibold"
                      :class="selectedModels.includes(meta.id) ? 'bg-white/25 text-white' : 'bg-amber-100 text-amber-800'"
                    >NEW</span>
                    <span>{{ meta.id }}</span>
                    <span
                      v-if="meta.released_at"
                      class="text-[10px] font-sans opacity-75"
                    >{{ formatReleaseDate(meta.released_at) }}</span>
                    <span
                      v-if="meta.is_custom_only"
                      class="text-[9px] px-1 rounded font-sans"
                      :class="selectedModels.includes(meta.id) ? 'bg-white/20 text-white' : 'bg-sky-50 text-sky-700'"
                    >自定义</span>
                  </button>
                  <button
                    type="button"
                    class="px-1 py-1 cursor-pointer transition-opacity"
                    :class="selectedModels.includes(meta.id) ? 'hover:bg-black/10' : 'hover:bg-amber-50'"
                    :disabled="togglingStarId === meta.id"
                    :title="meta.is_starred ? '取消参考模板标星' : '设为参考模板'"
                    @click.stop="toggleStar(meta.id)"
                  >
                    <Star
                      class="w-3 h-3"
                      :class="
                        meta.is_starred
                          ? 'fill-amber-400 text-amber-400'
                          : selectedModels.includes(meta.id)
                            ? 'text-white/70'
                            : 'text-gray-300'
                      "
                    />
                  </button>
                  <button
                    type="button"
                    class="px-1.5 py-1 border-l cursor-pointer"
                    :class="
                      selectedModels.includes(meta.id)
                        ? 'border-white/20 hover:bg-black/10 text-white'
                        : 'border-gray-100 hover:bg-gray-100 text-gray-500'
                    "
                    title="配置该模型的权限、配额、归类、出场时间与思考强度"
                    @click.stop="openEditModal(meta.id)"
                  >
                    <SlidersHorizontal class="w-3 h-3" />
                  </button>
                </div>
              </div>
            </template>

            <!-- 按代际分组列表 -->
            <template v-else>
              <div v-if="!filteredGroups.length" class="text-xs text-gray-400 text-center py-4">
                没有匹配「{{ modelSearch }}」的模型
              </div>
              <div v-for="g in filteredGroups" :key="g.version">
                <div class="text-[11px] font-semibold text-gray-500 mb-1">
                  {{ g.version }} <span class="font-normal text-gray-400">({{ g.models.length }})</span>
                </div>
                <div class="flex flex-wrap gap-1.5">
                  <div
                    v-for="m in g.models"
                    :key="m"
                    class="inline-flex items-center rounded-lg border text-[11px] transition-colors overflow-hidden"
                    :class="
                      selectedModels.includes(m)
                        ? 'bg-brand-500 text-white border-brand-500'
                        : 'bg-white text-gray-700 border-gray-200 hover:border-gray-300'
                    "
                  >
                    <button
                      type="button"
                      class="px-2 py-1 font-mono cursor-pointer flex items-center gap-1"
                      @click="toggleModel(m)"
                    >
                      <span>{{ m }}</span>
                      <span
                        v-if="metaMap.get(m)?.released_at"
                        class="text-[10px] font-sans opacity-75"
                      >{{ formatReleaseDate(metaMap.get(m)?.released_at) }}</span>
                    </button>
                    <button
                      type="button"
                      class="px-1 py-1 cursor-pointer"
                      :class="selectedModels.includes(m) ? 'hover:bg-black/10' : 'hover:bg-amber-50'"
                      :disabled="togglingStarId === m"
                      :title="metaMap.get(m)?.is_starred ? '取消参考模板标星' : '设为参考模板'"
                      @click.stop="toggleStar(m)"
                    >
                      <Star
                        class="w-3 h-3"
                        :class="
                          metaMap.get(m)?.is_starred
                            ? 'fill-amber-400 text-amber-400'
                            : selectedModels.includes(m)
                              ? 'text-white/70'
                              : 'text-gray-300'
                        "
                      />
                    </button>
                    <button
                      type="button"
                      class="px-1.5 py-1 border-l cursor-pointer"
                      :class="
                        selectedModels.includes(m)
                          ? 'border-white/20 hover:bg-black/10 text-white'
                          : 'border-gray-100 hover:bg-gray-100 text-gray-500'
                      "
                      title="配置该模型的权限、配额、归类、出场时间与思考强度"
                      @click.stop="openEditModal(m)"
                    >
                      <SlidersHorizontal class="w-3 h-3" />
                    </button>
                  </div>
                </div>
              </div>
            </template>
          </div>
        </div>

        <div v-else class="text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2">
          全部放开：所有 {{ totalModels }} 个模型都会出现在 <code>/v1/models</code> 里。
        </div>

        <!-- 已标星参考模板快速管理条（任何模式下均可见，支持后加入模型标星与可逆取消标星） -->
        <div class="rounded-xl border border-gray-200/80 bg-gray-50/70 px-3.5 py-2.5 space-y-1.5">
          <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <span class="font-semibold text-gray-700 flex items-center gap-1">
              <Star class="w-3.5 h-3.5 fill-amber-400 text-amber-500" />
              当前默认参考模板（新模型接入时优先按此类标星模板预填；任意内置或后加入模型均可标星 / 取消）：
            </span>
            <button
              v-if="mode !== 'explicit'"
              type="button"
              class="text-brand-600 hover:underline cursor-pointer"
              @click="mode = 'explicit'"
            >切到「指定模型」可对全部模型点 ☆ 标星或点 ⚙ 配置配额</button>
          </div>
          <div v-if="starredTemplates.length" class="flex flex-wrap gap-1.5">
            <div
              v-for="tpl in starredTemplates"
              :key="tpl.id"
              class="inline-flex items-center gap-1 bg-white border border-amber-200 rounded-lg px-2 py-1 text-[11px]"
              :title="tpl.summary"
            >
              <Star class="w-3 h-3 fill-amber-400 text-amber-500 shrink-0" />
              <button
                type="button"
                class="font-mono text-gray-800 hover:text-brand-600 cursor-pointer"
                @click="openEditModal(tpl.id)"
              >{{ tpl.id }}</button>
              <span class="text-[10px] text-gray-400">({{ tpl.summary }})</span>
              <button
                type="button"
                class="ml-0.5 text-gray-400 hover:text-rose-600 cursor-pointer p-0.5 rounded"
                :disabled="togglingStarId === tpl.id"
                title="取消标星（不删除此模型的任何规则或配额）"
                @click="toggleStar(tpl.id, false)"
              >
                <X class="w-3 h-3" />
              </button>
            </div>
          </div>
          <div v-else class="text-[11px] text-gray-400">
            当前暂无标星模板；可切到「指定模型」点任意模型右侧的 ☆ 或在接入弹窗中设为参考模板。
          </div>
        </div>
      </div>
    </div>

    <ModelOnboardModal
      v-model="modalOpen"
      :model-id="modalTargetId"
      :is-new-create="modalCreateMode"
      :templates="templates"
      :custom-groups="customGroups"
      @saved="handleModalSaved"
      @deleted="handleModalDeleted"
      @starred-changed="syncStarState"
    />
  </div>
</template>
