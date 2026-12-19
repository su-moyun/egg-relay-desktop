<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Modal from '@/components/ui/Modal.vue'
import { request } from '@/api/client.ts'
import {
  Check,
  Loader2,
  Play,
  Sparkles,
  Star,
  Trash2,
} from 'lucide-vue-next'

export interface TemplateCandidate {
  id: string
  displayName: string
  is_starred: boolean
  is_custom: boolean
  released_at: number | null
  major_series: string
  series_label: string
  summary: string
}

interface QuotaRow {
  daily_limit: number
  daily_token_limit: number | null
  rule_key: string | null
}

interface ModelProfile {
  id: string
  displayName: string
  description: string
  released_at: number | null
  version: string
  major_series: string
  series_label: string
  series_override: string
  trial_blocked: boolean
  access_tiers: string[]
  paid_rule_key: string | null
  quotas: Record<string, QuotaRow>
  thinking_level: string
  thinking_default: string
  in_whitelist: boolean
  is_starred: boolean
  is_custom: boolean
  is_custom_only: boolean
  is_configured: boolean
}

// 界面展示层级：Ultra（5X 与 20X 权益一致）合并为单一 Ultra 展示，保存时仍同步写入 Ultra 与 Ultra_20X
const DISPLAY_TIERS = [
  { key: 'Free', label: 'Free（免费）', shortLabel: 'Free', mirrorKeys: [] as string[] },
  { key: 'Plus', label: 'Plus', shortLabel: 'Plus', mirrorKeys: [] as string[] },
  { key: 'Pro_Trial', label: 'Pro 试用', shortLabel: 'Pro 试用', mirrorKeys: [] as string[] },
  { key: 'Pro', label: 'Pro（正式）', shortLabel: 'Pro', mirrorKeys: [] as string[] },
  { key: 'Ultra', label: 'Ultra', shortLabel: 'Ultra', mirrorKeys: ['Ultra_20X'] as string[] },
] as const

const ALL_BACKEND_TIERS = ['Free', 'Plus', 'Pro_Trial', 'Pro', 'Ultra', 'Ultra_20X'] as const

const BASE_SERIES_OPTIONS = [
  { value: '9系', label: '9 系' },
  { value: '8系', label: '8 系' },
  { value: '7系', label: '7 系' },
  { value: '6系', label: '6 系' },
  { value: '5系', label: '5 系' },
  { value: '4系', label: '4 系' },
  { value: '3系', label: '3 系' },
  { value: '2系', label: '2 系' },
  { value: '1系', label: '1 系' },
  { value: '其他', label: '其他分类' },
] as const

const THINKING_OPTIONS = [
  { value: '', label: '沿用全局默认' },
  { value: 'off', label: '关闭 (off)' },
  { value: 'minimal', label: '最小 (minimal)' },
  { value: 'low', label: '低 (low)' },
  { value: 'medium', label: '中 (medium)' },
  { value: 'high', label: '高 (high)' },
] as const

interface Props {
  modelValue: boolean
  modelId?: string
  isNewCreate?: boolean
  templates?: TemplateCandidate[]
  customGroups?: string[]
}

const props = withDefaults(defineProps<Props>(), {
  modelId: '',
  isNewCreate: false,
  templates: () => [],
  customGroups: () => [],
})

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  saved: [catalog: Record<string, unknown>]
  deleted: [modelId: string]
  'starred-changed': [starred: string[], templates: TemplateCandidate[]]
}>()

const open = computed({
  get: () => props.modelValue,
  set: (v: boolean) => emit('update:modelValue', v),
})

const loadingProfile = ref(false)
const applyingRef = ref(false)
const saving = ref(false)
const deleting = ref(false)
const probing = ref(false)
const togglingRefStar = ref(false)

const error = ref('')
const notice = ref('')
const probeResult = ref<{
  ok: boolean
  status: number
  latency_ms: number
  preview?: string
  error?: string
} | null>(null)

// 表单状态
const editableId = ref('')
const displayName = ref('')
const seriesOverride = ref('')
const customSeriesInput = ref('')
const autoSeriesLabel = ref('')
const releaseDateStr = ref('')
const thinkingLevel = ref('')
const thinkingDefault = ref('low')
const addToWhitelist = ref(true)
const starred = ref(false)
const isCustomOnly = ref(false)
const isConfigured = ref(false)
const trialBlocked = ref(false)

const accessTiers = ref<string[]>(['Free', 'Plus', 'Pro_Trial', 'Pro', 'Ultra', 'Ultra_20X'])
const quotasForm = ref<Record<string, { daily_limit: number; token_wan: string; rule_key: string | null }>>({})

const localTemplates = ref<TemplateCandidate[]>([])
const localCustomGroups = ref<string[]>([])
const selectedRefId = ref('')

const seriesDropdownOptions = computed(() => {
  const customOpts = localCustomGroups.value
    .filter((g) => !BASE_SERIES_OPTIONS.some((b) => b.value.toLowerCase() === g.toLowerCase()))
    .map((g) => ({ value: g, label: `${g}（自建分组）` }))
  return [
    { value: '', label: '自动识别代际（默认）' },
    ...customOpts,
    ...BASE_SERIES_OPTIONS,
    { value: '__custom__', label: '新建 / 自定义分组…' },
  ]
})

const knownSeriesValues = computed(
  () => new Set<string>(seriesDropdownOptions.value.map((o) => o.value).filter((v) => v !== '__custom__'))
)
const applyMode = ref<'copy' | 'merge_group'>('copy')
const autoRefHint = ref('')

const starredTemplates = computed(() => localTemplates.value.filter((t) => t.is_starred))
const otherTemplates = computed(() => localTemplates.value.filter((t) => !t.is_starred))
const selectedRefObj = computed(() => localTemplates.value.find((t) => t.id === selectedRefId.value) || null)

const modalTitle = computed(() => {
  if (props.isNewCreate) return '手动新增并接入新模型'
  return `模型接入与配额配置 · ${props.modelId}`
})

function unixToDateInput(ts: number | null | undefined): string {
  if (!ts || ts <= 0) return ''
  const d = new Date(ts * 1000)
  const yyyy = d.getUTCFullYear()
  const mm = String(d.getUTCMonth() + 1).padStart(2, '0')
  const dd = String(d.getUTCDate()).padStart(2, '0')
  return `${yyyy}-${mm}-${dd}`
}

function dateInputToUnix(val: string): number | null {
  const s = val.trim()
  if (!s) return null
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s)
  if (!m) return null
  return Math.floor(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])) / 1000)
}

function todayDateStr(): string {
  const now = new Date()
  const yyyy = now.getFullYear()
  const mm = String(now.getMonth() + 1).padStart(2, '0')
  const dd = String(now.getDate()).padStart(2, '0')
  return `${yyyy}-${mm}-${dd}`
}

function formatWan(tokens: number | null | undefined): string {
  if (tokens === null || tokens === undefined || tokens <= 0) return ''
  const wan = tokens / 10000
  return Number.isInteger(wan) ? String(wan) : String(Math.round(wan * 100) / 100)
}

function parseWanToTokens(raw: string): number | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  const num = Number(trimmed)
  if (!Number.isFinite(num) || num <= 0) return null
  return Math.max(1, Math.round(num * 10000))
}

function normalizeAccessTiers(raw: string[] | undefined): string[] {
  const base = raw?.length ? [...raw] : [...ALL_BACKEND_TIERS]
  const set = new Set(base)
  if (set.has('Ultra') || set.has('Ultra_20X')) {
    set.add('Ultra')
    set.add('Ultra_20X')
  }
  return ALL_BACKEND_TIERS.filter((k) => set.has(k))
}

function initEmptyQuotas() {
  const next: Record<string, { daily_limit: number; token_wan: string; rule_key: string | null }> = {}
  for (const t of DISPLAY_TIERS) {
    next[t.key] = { daily_limit: 50, token_wan: '', rule_key: null }
  }
  quotasForm.value = next
}

function applyProfileQuotasAndAccess(p: ModelProfile, { applyThinking = true } = {}) {
  accessTiers.value = normalizeAccessTiers(p.access_tiers)
  const nextQ: Record<string, { daily_limit: number; token_wan: string; rule_key: string | null }> = {}
  for (const t of DISPLAY_TIERS) {
    const q = p.quotas?.[t.key] || (t.key === 'Ultra' ? p.quotas?.['Ultra_20X'] : undefined)
    nextQ[t.key] = {
      daily_limit: q?.daily_limit ?? 50,
      token_wan: formatWan(q?.daily_token_limit),
      rule_key: q?.rule_key ?? null,
    }
  }
  quotasForm.value = nextQ
  if (applyThinking) {
    thinkingLevel.value = p.thinking_level || ''
  }
}

async function loadInitial() {
  error.value = ''
  notice.value = ''
  probeResult.value = null
  autoRefHint.value = ''
  applyMode.value = 'copy'
  localTemplates.value = [...(props.templates || [])]
  localCustomGroups.value = [...(props.customGroups || [])]
  initEmptyQuotas()

  loadingProfile.value = true
  try {
    const lookupId = props.isNewCreate ? '__new_template__' : props.modelId
    const data = await request<{
      profile: ModelProfile
      templates: TemplateCandidate[]
      suggested_reference: string | null
      custom_groups?: string[]
    }>(`/models/catalog/${encodeURIComponent(lookupId)}`)

    localTemplates.value = data.templates || []
    if (Array.isArray(data.custom_groups)) {
      localCustomGroups.value = data.custom_groups
    }
    const p = data.profile
    thinkingDefault.value = p.thinking_default || 'low'

    if (props.isNewCreate) {
      editableId.value = ''
      displayName.value = ''
      seriesOverride.value = ''
      customSeriesInput.value = ''
      autoSeriesLabel.value = '根据模型名自动判断'
      releaseDateStr.value = todayDateStr()
      addToWhitelist.value = true
      starred.value = false
      isCustomOnly.value = true
      isConfigured.value = false
      trialBlocked.value = false
      applyProfileQuotasAndAccess(p)

      const fallbackRef =
        data.suggested_reference ||
        localTemplates.value.find((t) => t.is_starred)?.id ||
        localTemplates.value[0]?.id ||
        ''
      if (fallbackRef) {
        selectedRefId.value = fallbackRef
        await applyReferenceTemplate(fallbackRef, { isAuto: true })
      } else {
        selectedRefId.value = ''
      }
    } else {
      editableId.value = p.id
      displayName.value = p.displayName === p.id ? '' : p.displayName
      const ov = p.series_override || ''
      if (knownSeriesValues.value.has(ov)) {
        seriesOverride.value = ov
        customSeriesInput.value = ''
      } else {
        seriesOverride.value = '__custom__'
        customSeriesInput.value = ov
      }
      autoSeriesLabel.value = p.series_label || '自动'
      releaseDateStr.value = unixToDateInput(p.released_at)
      addToWhitelist.value = p.in_whitelist || !p.is_configured
      starred.value = !!p.is_starred
      isCustomOnly.value = !!p.is_custom_only
      isConfigured.value = !!p.is_configured
      trialBlocked.value = !!p.trial_blocked
      applyProfileQuotasAndAccess(p)

      if (!p.is_configured && data.suggested_reference) {
        selectedRefId.value = data.suggested_reference
        await applyReferenceTemplate(data.suggested_reference, { isAuto: true })
      } else {
        selectedRefId.value = ''
      }
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loadingProfile.value = false
  }
}

async function applyReferenceTemplate(refId: string, { isAuto = false } = {}) {
  if (!refId) {
    autoRefHint.value = ''
    return
  }
  applyingRef.value = true
  error.value = ''
  try {
    const data = await request<{ profile: ModelProfile }>(
      `/models/catalog/${encodeURIComponent(refId)}`
    )
    applyProfileQuotasAndAccess(data.profile, { applyThinking: true })
    const refMeta = localTemplates.value.find((t) => t.id === refId)
    const starMark = refMeta?.is_starred ? '★ ' : ''
    autoRefHint.value = isAuto
      ? `已智能按默认参考「${starMark}${refId}」预填，可在下方任意改数值`
      : `已套用参考「${starMark}${refId}」的参数`
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    applyingRef.value = false
  }
}

function handleRefChange() {
  if (selectedRefId.value) {
    applyReferenceTemplate(selectedRefId.value, { isAuto: false })
  } else {
    autoRefHint.value = ''
  }
}

async function toggleSelectedRefStar() {
  const refObj = selectedRefObj.value
  if (!refObj) return
  togglingRefStar.value = true
  error.value = ''
  try {
    const nextStar = !refObj.is_starred
    const resp = await request<{ ok: boolean; starred: string[]; templates: TemplateCandidate[] }>(
      '/models/star',
      {
        method: 'POST',
        body: JSON.stringify({ model_id: refObj.id, starred: nextStar }),
      }
    )
    localTemplates.value = resp.templates || []
    if (refObj.id === editableId.value.trim()) {
      starred.value = nextStar
    }
    emit('starred-changed', resp.starred || [], localTemplates.value)
    notice.value = nextStar
      ? `已将「${refObj.id}」设为参考模板`
      : `已取消「${refObj.id}」参考标星（保留其既有配额与规则）`
    setTimeout(() => (notice.value = ''), 3500)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    togglingRefStar.value = false
  }
}

function toggleTier(tierKey: string) {
  const meta = DISPLAY_TIERS.find((t) => t.key === tierKey)
  const group = meta ? [meta.key, ...meta.mirrorKeys] : [tierKey]
  const currentlyOn = group.some((k) => accessTiers.value.includes(k))
  if (currentlyOn) {
    const remainingDisplay = DISPLAY_TIERS.filter(
      (t) => t.key !== tierKey && (accessTiers.value.includes(t.key) || t.mirrorKeys.some((mk) => accessTiers.value.includes(mk)))
    )
    if (remainingDisplay.length === 0) return
    accessTiers.value = accessTiers.value.filter((k) => !group.includes(k))
  } else {
    const set = new Set([...accessTiers.value, ...group])
    accessTiers.value = ALL_BACKEND_TIERS.filter((k) => set.has(k))
  }
}

function setAccessPreset(tiers: string[]) {
  accessTiers.value = [...tiers]
}

async function runProbe() {
  const targetId = editableId.value.trim().replace(/^models\//i, '')
  if (!targetId) {
    error.value = '请先填写模型 ID 再发起探测'
    return
  }
  probing.value = true
  probeResult.value = null
  error.value = ''
  try {
    probeResult.value = await request('/models/probe', {
      method: 'POST',
      body: JSON.stringify({ model_id: targetId }),
    })
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    probing.value = false
  }
}

async function handleSave() {
  const targetId = editableId.value.trim().replace(/^models\//i, '')
  if (!targetId) {
    error.value = '模型 ID 不能为空（例如 gemini-5-flash）'
    return
  }
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const quotasPayload: Record<string, { daily_limit: number; daily_token_limit: number | null }> = {}
    for (const t of DISPLAY_TIERS) {
      const row = quotasForm.value[t.key] || { daily_limit: 50, token_wan: '', rule_key: null }
      const entry = {
        daily_limit: Math.max(1, Number(row.daily_limit) || 1),
        daily_token_limit: parseWanToTokens(row.token_wan),
      }
      quotasPayload[t.key] = entry
      for (const mk of t.mirrorKeys) {
        quotasPayload[mk] = { ...entry }
      }
    }
    const normalizedAccess = normalizeAccessTiers(accessTiers.value)

    const finalSeriesOverride =
      seriesOverride.value === '__custom__'
        ? customSeriesInput.value.trim()
        : seriesOverride.value

    const resp = await request<{ ok: boolean; profile: ModelProfile; catalog: Record<string, unknown> }>(
      '/models/onboard',
      {
        method: 'POST',
        body: JSON.stringify({
          model_id: targetId,
          display_name: displayName.value.trim() || null,
          series_override: finalSeriesOverride || '',
          released_at: dateInputToUnix(releaseDateStr.value),
          is_custom: props.isNewCreate || isCustomOnly.value,
          add_to_whitelist: addToWhitelist.value,
          access_tiers: normalizedAccess,
          mode: selectedRefId.value ? applyMode.value : 'copy',
          reference_model: selectedRefId.value || null,
          quotas: quotasPayload,
          thinking_level: thinkingLevel.value,
          starred: starred.value,
        }),
      }
    )
    emit('saved', resp.catalog)
    open.value = false
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

async function handleDeleteCustom() {
  const targetId = editableId.value.trim()
  if (!targetId || props.isNewCreate) return
  if (!window.confirm(`确认移除手动添加的模型「${targetId}」吗？\n（仅移除手动登记条目，不删除已有历史统计）`)) {
    return
  }
  deleting.value = true
  error.value = ''
  try {
    await request(`/models/custom/${encodeURIComponent(targetId)}`, { method: 'DELETE' })
    emit('deleted', targetId)
    open.value = false
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    deleting.value = false
  }
}

watch(
  () => [props.modelValue, props.modelId, props.isNewCreate] as const,
  ([val]) => {
    if (val) loadInitial()
  }
)
</script>

<template>
  <Modal v-model="open" :title="modalTitle" max-width="2xl">
    <div v-if="loadingProfile" class="py-12 text-center text-sm text-gray-400">
      <Loader2 class="w-5 h-5 animate-spin inline mr-2" />正在读取模型画像与配额规则…
    </div>

    <div v-else class="space-y-4 text-xs">
      <!-- 基本标识 & 标星 -->
      <div class="grid grid-cols-1 sm:grid-cols-12 gap-3 bg-gray-50/80 border border-gray-200/80 rounded-xl p-3.5">
        <div class="sm:col-span-5">
          <label class="block text-[11px] font-medium text-gray-500 mb-1">
            模型 ID <span class="text-rose-500">*</span>
          </label>
          <input
            v-if="isNewCreate"
            v-model="editableId"
            type="text"
            placeholder="如：gemini-5-pro 或 gemini-4.5-flash"
            class="w-full px-2.5 py-1.5 font-mono text-xs bg-white border border-gray-300 rounded-lg outline-none focus:border-brand-500"
          />
          <div
            v-else
            class="px-2.5 py-1.5 font-mono text-xs bg-white border border-gray-200 rounded-lg text-gray-800 truncate"
            :title="editableId"
          >
            {{ editableId }}
          </div>
        </div>

        <div class="sm:col-span-4">
          <label class="block text-[11px] font-medium text-gray-500 mb-1">
            显示名称（可选）
          </label>
          <input
            v-model="displayName"
            type="text"
            placeholder="留空则沿用上游名称或 ID"
            class="w-full px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
          />
        </div>

        <div class="sm:col-span-3 flex items-end">
          <button
            type="button"
            class="w-full px-2.5 py-1.5 rounded-lg border font-medium cursor-pointer transition-colors flex items-center justify-center gap-1"
            :class="
              starred
                ? 'bg-amber-50 border-amber-300 text-amber-700 hover:bg-amber-100'
                : 'bg-white border-gray-200 text-gray-600 hover:bg-gray-50'
            "
            title="开启后，该模型将加入默认参考模板池，供后续新模型直接套用；随时可取消"
            @click="starred = !starred"
          >
            <Star class="w-3.5 h-3.5" :class="starred ? 'fill-amber-400 text-amber-500' : 'text-gray-400'" />
            {{ starred ? '已设为参考模板' : '设为参考模板' }}
          </button>
        </div>
      </div>

      <!-- 一键参考模板选择 & 套用模式 -->
      <div class="border border-brand-200/80 bg-brand-50/30 rounded-xl p-3.5 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-semibold text-gray-800 flex items-center gap-1.5">
            <Sparkles class="w-3.5 h-3.5 text-brand-600" />
            参考模型默认值（任选已标星或已接入的模型作为预填）
          </span>
          <span v-if="applyingRef" class="text-[11px] text-brand-600 flex items-center gap-1">
            <Loader2 class="w-3 h-3 animate-spin" />正在读取模板…
          </span>
        </div>

        <div class="flex flex-col sm:flex-row gap-2">
          <select
            v-model="selectedRefId"
            class="flex-1 min-w-0 px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
            @change="handleRefChange"
          >
            <option value="">— 不套用模板（保持当前数值 / 自由设置）—</option>
            <optgroup v-if="starredTemplates.length" label="★ 已标星参考模板（可随时取消标星）">
              <option v-for="t in starredTemplates" :key="t.id" :value="t.id">
                ★ {{ t.id }}（{{ t.series_label }}｜{{ t.summary }}）
              </option>
            </optgroup>
            <optgroup v-if="otherTemplates.length" label="近期已配置模型（非标星也可作参考）">
              <option v-for="t in otherTemplates" :key="t.id" :value="t.id">
                {{ t.id }}（{{ t.series_label }}｜{{ t.summary }}）
              </option>
            </optgroup>
          </select>

          <button
            v-if="selectedRefObj"
            type="button"
            class="px-2.5 py-1.5 rounded-lg border text-[11px] shrink-0 cursor-pointer flex items-center gap-1"
            :class="
              selectedRefObj.is_starred
                ? 'border-amber-300 bg-amber-50 text-amber-700 hover:bg-amber-100'
                : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'
            "
            :disabled="togglingRefStar"
            title="立即标星或取消标星此参考模型（不影响其配额规则）"
            @click="toggleSelectedRefStar"
          >
            <Star
              class="w-3.5 h-3.5"
              :class="selectedRefObj.is_starred ? 'fill-amber-400 text-amber-500' : 'text-gray-400'"
            />
            {{ selectedRefObj.is_starred ? '取消该模板标星' : '标星此模板' }}
          </button>
        </div>

        <div v-if="selectedRefId" class="flex flex-wrap items-center gap-3 text-[11px] pt-0.5">
          <span class="text-gray-500">套用方式：</span>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="applyMode" type="radio" value="copy" class="accent-brand-600" />
            <span>复制为独立配置（只写入本模型，后续互不影响）</span>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="applyMode" type="radio" value="merge_group" class="accent-brand-600" />
            <span>并入同规则组（数值一致的层级与参考模型共享规则）</span>
          </label>
        </div>

        <div v-if="autoRefHint" class="text-[11px] text-brand-700">
          {{ autoRefHint }}
        </div>
      </div>

      <!-- 分类、出场时间、思考与白名单 -->
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
        <div>
          <label class="block text-[11px] font-medium text-gray-500 mb-1">
            代际归类（{{ autoSeriesLabel }}）
          </label>
          <select
            v-model="seriesOverride"
            class="w-full px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
          >
            <option v-for="opt in seriesDropdownOptions" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
          <input
            v-if="seriesOverride === '__custom__'"
            v-model="customSeriesInput"
            type="text"
            maxlength="32"
            placeholder="输入新分组名（如：主力、生图、10系）"
            class="mt-1.5 w-full px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
          />
        </div>

        <div>
          <label class="block text-[11px] font-medium text-gray-500 mb-1">
            模型出场时间（用于排序）
          </label>
          <input
            v-model="releaseDateStr"
            type="date"
            class="w-full px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
          />
        </div>

        <div>
          <label class="block text-[11px] font-medium text-gray-500 mb-1">
            默认思考强度
          </label>
          <select
            v-model="thinkingLevel"
            class="w-full px-2.5 py-1.5 text-xs bg-white border border-gray-200 rounded-lg outline-none focus:border-brand-500"
          >
            <option v-for="opt in THINKING_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.value === '' ? `沿用全局 (${thinkingDefault})` : opt.label }}
            </option>
          </select>
        </div>
      </div>

      <label class="inline-flex items-center gap-2 cursor-pointer text-xs text-gray-700">
        <input v-model="addToWhitelist" type="checkbox" class="rounded accent-brand-600" />
        <span>保存后自动加入 OpenAI 白名单（在 <code class="text-gray-600">/v1/models</code> 中输出）</span>
      </label>

      <!-- 订阅准入层级 -->
      <div class="border border-gray-200 rounded-xl p-3.5 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-semibold text-gray-800">订阅准入层级（哪些账号可以调用此模型）</span>
          <div class="flex items-center gap-1.5 text-[11px]">
            <button
              type="button"
              class="px-2 py-0.5 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
              @click="setAccessPreset(['Free', 'Plus', 'Pro_Trial', 'Pro', 'Ultra', 'Ultra_20X'])"
            >全放开</button>
            <button
              type="button"
              class="px-2 py-0.5 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
              @click="setAccessPreset(['Pro_Trial', 'Pro', 'Ultra', 'Ultra_20X'])"
            >Pro 试用+</button>
            <button
              type="button"
              class="px-2 py-0.5 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
              @click="setAccessPreset(['Pro', 'Ultra', 'Ultra_20X'])"
            >仅正式 Pro+</button>
            <button
              type="button"
              class="px-2 py-0.5 rounded border border-gray-200 hover:bg-gray-50 cursor-pointer"
              @click="setAccessPreset(['Ultra', 'Ultra_20X'])"
            >仅 Ultra</button>
          </div>
        </div>

        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="t in DISPLAY_TIERS"
            :key="t.key"
            type="button"
            class="px-2.5 py-1 rounded-lg border text-[11px] font-medium cursor-pointer transition-colors flex items-center gap-1"
            :class="
              accessTiers.includes(t.key)
                ? 'bg-brand-500 text-white border-brand-500'
                : 'bg-white text-gray-600 border-gray-200 hover:bg-gray-50'
            "
            @click="toggleTier(t.key)"
          >
            <Check v-if="accessTiers.includes(t.key)" class="w-3 h-3" />
            {{ t.label }}
          </button>
        </div>

        <div v-if="trialBlocked" class="text-[11px] text-amber-700">
          提示：上游已标记该模型默认不支持试用账号（trialBlocked），如需对 Pro 试用号放行或拦截请核对上方选项。
        </div>
      </div>

      <!-- 订阅层级每日配额（Ultra 5X/20X 合并为 Ultra，保存时同步写入） -->
      <div class="border border-gray-200 rounded-xl overflow-hidden">
        <div class="px-3.5 py-2.5 bg-gray-50 border-b border-gray-200 flex items-center justify-between">
          <span class="font-semibold text-gray-800">各订阅层级每日配额（次数 / 万 Token 任一耗尽即触发调度分流）</span>
          <span class="text-[11px] text-gray-400">Token 留空 = 不限</span>
        </div>
        <div class="divide-y divide-gray-100">
          <div
            v-for="t in DISPLAY_TIERS"
            :key="t.key"
            class="px-3.5 py-2 grid grid-cols-12 items-center gap-2 transition-opacity"
            :class="accessTiers.includes(t.key) ? '' : 'opacity-45 bg-gray-50/50'"
          >
            <div class="col-span-4 sm:col-span-3 flex items-center gap-1.5">
              <span class="font-semibold text-gray-800">{{ t.shortLabel }}</span>
              <span
                v-if="!accessTiers.includes(t.key)"
                class="text-[10px] px-1 py-0.5 rounded bg-gray-200 text-gray-600"
              >未准入</span>
            </div>
            <div class="col-span-4 sm:col-span-4 flex items-center gap-1.5">
              <input
                v-model.number="quotasForm[t.key].daily_limit"
                type="number"
                min="1"
                class="w-20 px-2 py-1 text-xs bg-white border border-gray-200 rounded-md outline-none focus:border-brand-500"
              />
              <span class="text-[11px] text-gray-500">次/日</span>
            </div>
            <div class="col-span-4 sm:col-span-5 flex items-center gap-1.5">
              <input
                v-model="quotasForm[t.key].token_wan"
                type="number"
                step="any"
                min="0"
                placeholder="不限"
                class="w-24 px-2 py-1 text-xs bg-white border border-gray-200 rounded-md outline-none focus:border-brand-500"
              />
              <span class="text-[11px] text-gray-500">万 Token</span>
            </div>
          </div>
        </div>
      </div>

      <!-- 连通性探测结果 -->
      <div class="flex flex-wrap items-center justify-between gap-2 bg-gray-50 border border-gray-200 rounded-xl px-3.5 py-2.5">
        <div class="text-[11px] text-gray-600">
          可用当前在线账号试发一条极简探活请求，确认真实可用状态：
        </div>
        <button
          type="button"
          class="px-3 py-1 rounded-lg border border-gray-300 bg-white text-gray-700 hover:bg-gray-50 cursor-pointer flex items-center gap-1.5 text-xs font-medium disabled:opacity-50"
          :disabled="probing"
          @click="runProbe"
        >
          <Loader2 v-if="probing" class="w-3.5 h-3.5 animate-spin" />
          <Play v-else class="w-3.5 h-3.5 text-brand-600" />
          {{ probing ? '探测中…' : '试发探测 (hi)' }}
        </button>
      </div>

      <div
        v-if="probeResult"
        class="rounded-lg px-3 py-2 border text-[11px]"
        :class="
          probeResult.ok
            ? 'bg-emerald-50 border-emerald-200 text-emerald-800'
            : 'bg-rose-50 border-rose-200 text-rose-800'
        "
      >
        <div class="font-semibold">
          {{ probeResult.ok ? '探测成功' : '探测失败' }} · HTTP {{ probeResult.status }} · {{ probeResult.latency_ms }} ms
        </div>
        <div class="mt-0.5 break-all font-mono">
          {{ probeResult.ok ? probeResult.preview : probeResult.error }}
        </div>
      </div>

      <div v-if="error" class="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
        {{ error }}
      </div>
      <div v-if="notice" class="text-xs text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2">
        {{ notice }}
      </div>
    </div>

    <template #footer>
      <div class="w-full flex items-center justify-between gap-3">
        <div>
          <button
            v-if="isCustomOnly && !isNewCreate"
            type="button"
            class="text-xs px-3 py-1.5 rounded-lg border border-rose-200 text-rose-600 hover:bg-rose-50 cursor-pointer flex items-center gap-1 disabled:opacity-50"
            :disabled="deleting || saving"
            @click="handleDeleteCustom"
          >
            <Loader2 v-if="deleting" class="w-3.5 h-3.5 animate-spin" />
            <Trash2 v-else class="w-3.5 h-3.5" />
            移除自定义模型
          </button>
        </div>

        <div class="flex items-center gap-2">
          <button
            type="button"
            class="text-xs px-3.5 py-2 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-100 cursor-pointer"
            @click="open = false"
          >取消</button>
          <button
            type="button"
            class="text-xs px-4 py-2 rounded-lg bg-brand-500 text-white font-medium hover:bg-brand-600 cursor-pointer flex items-center gap-1.5 disabled:opacity-50"
            :disabled="saving || loadingProfile"
            @click="handleSave"
          >
            <Loader2 v-if="saving" class="w-3.5 h-3.5 animate-spin" />
            <Check v-else class="w-3.5 h-3.5" />
            {{ saving ? '保存并热重载中…' : '保存并生效' }}
          </button>
        </div>
      </div>
    </template>
  </Modal>
</template>
