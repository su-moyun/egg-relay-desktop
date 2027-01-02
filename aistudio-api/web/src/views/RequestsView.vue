<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { request } from '@/api/client.ts'
import { usePolling } from '@/composables/usePolling.ts'
import StatCard from '@/components/ui/StatCard.vue'
import {
  Activity,
  AlertTriangle,
  Timer,
  Zap,
  ArrowUpDown,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Calendar,
  Trash2,
} from 'lucide-vue-next'

interface RequestEntry {
  id: number
  ts: number
  time: string
  method: string
  path: string
  model: string
  status: number
  ok: boolean
  duration_ms: number
  account: string
  tier: string
  stream: boolean
  channel: string
  source?: string
  error: string | null
  error_detail?: string | null
  state: string
  tokens_in: number | null
  tokens_out: number | null
  tokens_reasoning?: number | null
  ttft_ms: number | null
}

interface RequestStats {
  total: number
  ok: number
  errors: number
  avg_ms: number
  avg_ttft_ms: number | null
  capacity: number
  persisted?: boolean
  storage?: string
  cycle_reset_hour?: number
  current_cycle?: string
}

const entries = ref<RequestEntry[]>([])
const stats = ref<RequestStats>({
  total: 0,
  ok: 0,
  errors: 0,
  avg_ms: 0,
  avg_ttft_ms: null,
  capacity: 1000,
  cycle_reset_hour: 16,
})
const loadError = ref('')
const cycleFilter = ref<string>('all')
const modelFilter = ref<string>('all')
const accountFilter = ref<string>('all')
const statusFilter = ref<'all' | 'ok' | 'bad'>('all')
const sourceFilter = ref<'all' | '本地直连' | '中转站'>('all')
const expandedId = ref<number | null>(null)

// 凭证遮罩：按**行**控制（点哪行解哪行），不是按账号
const revealedRows = ref<Set<number>>(new Set())
function isRevealed(rowId: number): boolean {
  return revealedRows.value.has(rowId)
}
function revealRow(rowId: number) {
  const next = new Set(revealedRows.value)
  next.add(rowId)
  revealedRows.value = next
}
function hideRow(rowId: number) {
  const next = new Set(revealedRows.value)
  next.delete(rowId)
  revealedRows.value = next
}

// 遮罩上的搞怪表情 + 俏皮话，按行 id 稳定挑一组（同一行永远不变）
const MASK_STYLES = [
  { face: '😛', text: '就不给你看' },
  { face: '😜', text: '猜猜我是谁' },
  { face: '🤪', text: '有本事点我' },
  { face: '😝', text: '哼～不给看' },
  { face: '🤭', text: '隐私，懂？' },
  { face: '🫣', text: '点我试试嘛' },
  { face: '😏', text: '想得美哦' },
  { face: '🤫', text: '秘密啦' },
]
function maskStyle(rowId: number) {
  return MASK_STYLES[Math.abs(rowId) % MASK_STYLES.length]
}

// ---- 分区折叠（记住用户选择，存 localStorage）----
type SectionKey = 'stats' | 'byModel' | 'cache' | 'detail' | 'pool'
const SECTIONS_KEY = 'aistudio.requests.sections'
const collapsed = ref<Record<SectionKey, boolean>>({
  stats: false,
  byModel: false,
  cache: false,
  detail: false,
  pool: false,
})

function loadCollapsed() {
  try {
    const raw = localStorage.getItem(SECTIONS_KEY)
    if (!raw) return
    const data = JSON.parse(raw)
    if (data && typeof data === 'object') {
      for (const k of Object.keys(collapsed.value) as SectionKey[]) {
        if (typeof data[k] === 'boolean') collapsed.value[k] = data[k]
      }
    }
  } catch {
    // 忽略损坏的本地存储
  }
}

function toggleSection(key: SectionKey) {
  collapsed.value[key] = !collapsed.value[key]
  try {
    localStorage.setItem(SECTIONS_KEY, JSON.stringify(collapsed.value))
  } catch {
    // 隐私模式下可能写不进去，忽略
  }
}

function expandAll() {
  for (const k of Object.keys(collapsed.value) as SectionKey[]) collapsed.value[k] = false
  try {
    localStorage.setItem(SECTIONS_KEY, JSON.stringify(collapsed.value))
  } catch { /* 忽略 */ }
}

function collapseAll() {
  for (const k of Object.keys(collapsed.value) as SectionKey[]) collapsed.value[k] = true
  try {
    localStorage.setItem(SECTIONS_KEY, JSON.stringify(collapsed.value))
  } catch { /* 忽略 */ }
}

const sortKey = ref<'time' | 'duration_ms' | 'ttft_ms' | 'tokens_in' | 'tokens_out'>('time')
const sortAsc = ref(false)

interface ModelStat {
  requests: number
  success: number
  cooldown_remaining: number
  rate_limited: number
}
interface AccountLite {
  id: string
  email: string
  tier: string
  is_available?: boolean
  today_models?: Record<string, ModelStat>
}
const poolIds = ref<string[]>([])
const modelCursors = ref<Record<string, string>>({})
const accountsById = ref<Record<string, AccountLite>>({})

interface CacheItem {
  model: string
  chars: number
  entry_id: number | null
  saved_at: number
  armed: boolean
  preview: string
}
const cacheItems = ref<CacheItem[]>([])
const cacheBusy = ref<string | null>(null)

async function loadData() {
  try {
    const fetchLimit = Math.max(1000, stats.value.capacity || 1000)
    const data = await request<{ entries: RequestEntry[]; stats: RequestStats }>(
      `/api/requests?limit=${fetchLimit}`,
    )
    entries.value = data.entries || []
    if (data.stats) stats.value = data.stats
    loadError.value = ''
  } catch (err) {
    loadError.value = err instanceof Error ? err.message : String(err)
  }
  try {
    const rot = await request<{
      pool?: string[]
      model_cursors?: Record<string, string>
      accounts?: Record<string, AccountLite>
    }>('/rotation')
    poolIds.value = rot.pool || []
    modelCursors.value = rot.model_cursors || {}
    accountsById.value = rot.accounts || {}
  } catch {
    // 号池信息拿不到不影响主表
  }
  try {
    const cache = await request<{ items: CacheItem[] }>('/api/response-cache')
    cacheItems.value = cache.items || []
  } catch {
    // 缓存信息拿不到不影响主表
  }
}

usePolling(loadData, 2000, { key: 'request-log' })

const modelPoolRows = computed(() => {
  // 号池指针按**真实模型名**存（前缀已在上游调用前剥掉），
  // 所以这里也要归一化，否则「抗截断-xxx」和「xxx」会显示成两行，只有一行有指针。
  const models = new Set<string>()
  for (const m of Object.keys(modelCursors.value)) models.add(baseModel(m))
  for (const m of modelSummaries.value.map((x) => x.model)) models.add(baseModel(m))
  return [...models].sort().map((model) => ({
    model,
    cursor: modelCursors.value[model] || '',
  }))
})

function accountLabel(id: string): string {
  const acc = accountsById.value[id]
  if (!acc) return id
  return acc.email || acc.id
}

/** 该账号在该模型上的剩余冷却秒数（0 = 可参与轮换） */
function accountCooldown(accId: string, model: string): number {
  const stat = accountsById.value[accId]?.today_models?.[model]
  return stat?.cooldown_remaining || 0
}

function fmtCooldown(seconds: number): string {
  if (seconds <= 0) return ''
  const h = Math.floor(seconds / 3600)
  const m = Math.round((seconds % 3600) / 60)
  if (h > 0) return `${h}h${m > 0 ? m + 'm' : ''}`
  return `${m}m`
}

const cooldownBusy = ref<string | null>(null)

/** 手动把某号从「该模型冷却」里放出来 */
async function resetModelCooldown(accId: string, model: string) {
  const left = accountCooldown(accId, model)
  const label = accountLabel(accId)
  if (!window.confirm(
    `手动恢复「${label}」在 ${model} 上的配额冷却？\n\n` +
    `剩余 ${fmtCooldown(left)}。若 Google 那边配额确实还没刷新，下次调用会再次 429 并重新冷却。`
  )) return

  cooldownBusy.value = `${accId}:${model}`
  try {
    await request('/rotation/clear-cooldown', {
      method: 'POST',
      body: JSON.stringify({ account_id: accId, model }),
    })
    await loadData()
  } catch (err) {
    window.alert(err instanceof Error ? err.message : String(err))
  } finally {
    cooldownBusy.value = null
  }
}

const resetHour = computed(() => {
  const h = stats.value.cycle_reset_hour
  return typeof h === 'number' && h >= 0 && h <= 23 ? h : 16
})

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

function cycleKeyFromDate(d: Date, cutoffHour: number): string {
  const shifted = new Date(d.getTime())
  if (shifted.getHours() < cutoffHour) {
    shifted.setDate(shifted.getDate() - 1)
  }
  return `${shifted.getFullYear()}-${pad2(shifted.getMonth() + 1)}-${pad2(shifted.getDate())}`
}

function entryCycleKey(e: RequestEntry): string {
  if (typeof e.ts === 'number' && Number.isFinite(e.ts)) {
    return cycleKeyFromDate(new Date(e.ts * 1000), resetHour.value)
  }
  const d = new Date(e.time)
  if (!Number.isNaN(d.getTime())) {
    return cycleKeyFromDate(d, resetHour.value)
  }
  return ''
}

function formatCycleRange(cycleKey: string): string {
  const [y, m, d] = cycleKey.split('-').map(Number)
  if (!y || !m || !d) return cycleKey
  const start = new Date(y, m - 1, d)
  const end = new Date(y, m - 1, d + 1)
  const hh = `${pad2(resetHour.value)}:00`
  return `${pad2(start.getMonth() + 1)}-${pad2(start.getDate())} ${hh} ～ ${pad2(end.getMonth() + 1)}-${pad2(end.getDate())} ${hh}`
}

const currentCycleKey = computed(() =>
  stats.value.current_cycle || cycleKeyFromDate(new Date(), resetHour.value),
)

function accountKey(e: RequestEntry): string {
  return (e.account || '').trim() || '-'
}

function matchesStatusAndSource(e: RequestEntry): boolean {
  if (statusFilter.value === 'ok' && !e.ok) return false
  if (statusFilter.value === 'bad' && e.ok) return false
  if (sourceFilter.value !== 'all' && (e.source || '本地直连') !== sourceFilter.value) return false
  return true
}

const cycleFilterBaseEntries = computed(() =>
  entries.value.filter((e) => {
    if (modelFilter.value !== 'all' && baseModel(e.model) !== modelFilter.value) return false
    if (accountFilter.value !== 'all' && accountKey(e) !== accountFilter.value) return false
    return matchesStatusAndSource(e)
  }),
)

const cycleOptions = computed(() => {
  const counts = new Map<string, number>()
  for (const e of entries.value) {
    const k = entryCycleKey(e)
    if (k && !counts.has(k)) counts.set(k, 0)
  }
  for (const e of cycleFilterBaseEntries.value) {
    const k = entryCycleKey(e)
    if (!k) continue
    counts.set(k, (counts.get(k) || 0) + 1)
  }
  if (!counts.has(currentCycleKey.value)) {
    counts.set(currentCycleKey.value, 0)
  }
  return [...counts.entries()]
    .sort((a, b) => b[0].localeCompare(a[0]))
    .map(([key, count]) => ({
      key,
      count,
      isCurrent: key === currentCycleKey.value,
      rangeText: formatCycleRange(key),
      label: `${key === currentCycleKey.value ? '本周期 · ' : ''}${formatCycleRange(key)} (${count}条)`,
    }))
})

const cycleEntries = computed(() => {
  if (cycleFilter.value === 'all') return entries.value
  return entries.value.filter((e) => entryCycleKey(e) === cycleFilter.value)
})

const activeCycleOption = computed(() =>
  cycleOptions.value.find((o) => o.key === cycleFilter.value) || null,
)

function stepCycle(delta: -1 | 1) {
  const opts = cycleOptions.value
  if (!opts.length) return
  if (cycleFilter.value === 'all') {
    cycleFilter.value = opts[0].key
    return
  }
  const idx = opts.findIndex((o) => o.key === cycleFilter.value)
  if (idx === -1) {
    cycleFilter.value = opts[0].key
    return
  }
  // opts 按新到旧排序：delta=-1 往更早一天（idx+1），delta=+1 往更新一天（idx-1）
  const nextIdx = idx - delta
  if (nextIdx >= 0 && nextIdx < opts.length) {
    cycleFilter.value = opts[nextIdx].key
  }
}

const canStepPrevCycle = computed(() => {
  const opts = cycleOptions.value
  if (!opts.length) return false
  if (cycleFilter.value === 'all') return opts.length > 0
  const idx = opts.findIndex((o) => o.key === cycleFilter.value)
  return idx >= 0 && idx < opts.length - 1
})

const canStepNextCycle = computed(() => {
  if (cycleFilter.value === 'all') return false
  const idx = cycleOptions.value.findIndex((o) => o.key === cycleFilter.value)
  return idx > 0
})

const modelFilterBaseEntries = computed(() =>
  cycleEntries.value.filter((e) => {
    if (accountFilter.value !== 'all' && accountKey(e) !== accountFilter.value) return false
    return matchesStatusAndSource(e)
  }),
)

const models = computed(() => {
  // 按**真实模型名**聚合：抗截断-/流式扛截断-/-缓存等包装变体统一归到真实模型下，
  // 且数量与左侧日期/凭证/状态/来源筛选联动。
  const seen = new Map<string, number>()
  for (const e of modelFilterBaseEntries.value) {
    const key = baseModel(e.model)
    seen.set(key, (seen.get(key) || 0) + 1)
  }
  if (modelFilter.value !== 'all' && !seen.has(modelFilter.value)) {
    seen.set(modelFilter.value, 0)
  }
  return [...seen.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([name, count]) => ({ name, count }))
})

const accountFilterBaseEntries = computed(() =>
  cycleEntries.value.filter((e) => {
    if (modelFilter.value !== 'all' && baseModel(e.model) !== modelFilter.value) return false
    return matchesStatusAndSource(e)
  }),
)

const accounts = computed(() => {
  const seen = new Map<string, number>()
  for (const e of accountFilterBaseEntries.value) {
    const key = accountKey(e)
    seen.set(key, (seen.get(key) || 0) + 1)
  }
  if (accountFilter.value !== 'all' && !seen.has(accountFilter.value)) {
    seen.set(accountFilter.value, 0)
  }
  return [...seen.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([name, count]) => ({
      name,
      label: name === '-' ? '未归属凭证' : name,
      count,
    }))
})

interface ModelSummary {
  model: string
  total: number
  ok: number
  errors: number
  avgMs: number
  avgTtft: number | null
  tokensIn: number
  tokensOut: number
  streams: number
}

const modelSummaries = computed<ModelSummary[]>(() => {
  const map = new Map<string, { total: number; ok: number; ms: number; ttft: number[]; tin: number; tout: number; streams: number }>()
  for (const e of cycleEntries.value) {
    // 同样按真实模型名聚合
    const key = baseModel(e.model)
    const cur = map.get(key) || { total: 0, ok: 0, ms: 0, ttft: [] as number[], tin: 0, tout: 0, streams: 0 }
    cur.total++
    if (e.ok) cur.ok++
    cur.ms += e.duration_ms
    if (e.ttft_ms != null) cur.ttft.push(e.ttft_ms)
    if (e.tokens_in != null) cur.tin += e.tokens_in
    if (e.tokens_out != null) cur.tout += e.tokens_out
    if (e.stream) cur.streams++
    map.set(key, cur)
  }
  return [...map.entries()]
    .map(([model, v]) => ({
      model,
      total: v.total,
      ok: v.ok,
      errors: v.total - v.ok,
      avgMs: v.ms / v.total,
      avgTtft: v.ttft.length ? v.ttft.reduce((a, b) => a + b, 0) / v.ttft.length : null,
      tokensIn: v.tin,
      tokensOut: v.tout,
      streams: v.streams,
    }))
    .sort((a, b) => b.total - a.total)
})

const filtered = computed(() => {
  let list = cycleEntries.value
  // 筛选值也是真实模型名，所以要用 baseModel 比较
  if (modelFilter.value !== 'all')
    list = list.filter((e) => baseModel(e.model) === modelFilter.value)
  if (accountFilter.value !== 'all')
    list = list.filter((e) => accountKey(e) === accountFilter.value)
  if (statusFilter.value === 'ok') list = list.filter((e) => e.ok)
  if (statusFilter.value === 'bad') list = list.filter((e) => !e.ok)
  if (sourceFilter.value !== 'all')
    list = list.filter((e) => (e.source || '本地直连') === sourceFilter.value)

  const key = sortKey.value
  const dir = sortAsc.value ? 1 : -1
  return [...list].sort((a, b) => {
    const av = a[key]
    const bv = b[key]
    const an = av == null ? -1 : Number(av)
    const bn = bv == null ? -1 : Number(bv)
    return (an - bn) * dir
  })
})

function toggleSort(key: typeof sortKey.value) {
  if (sortKey.value === key) {
    sortAsc.value = !sortAsc.value
  } else {
    sortKey.value = key
    sortAsc.value = false
  }
}

function toggleRow(id: number) {
  expandedId.value = expandedId.value === id ? null : id
}

async function clearAll() {
  if (!window.confirm('清空内存中的请求记录？')) return
  try {
    await request('/api/requests', { method: 'DELETE' })
    await loadData()
  } catch {
    // 忽略，下轮轮询会同步真实状态
  }
}

function fmtDur(ms: number | null | undefined): string {
  if (ms == null) return '-'
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  const m = Math.floor(ms / 60000)
  const s = Math.round((ms % 60000) / 1000)
  return `${m}m${s}s`
}

function fmtNum(n: number | null | undefined): string {
  if (n == null) return '-'
  return n.toLocaleString()
}

/** 把错误报文里的 JSON 片段格式化，方便阅读 */
function prettyDetail(raw: string): string {
  const text = raw.trim()
  if (!text) return ''
  try {
    return JSON.stringify(JSON.parse(text), null, 2)
  } catch {
    return text
  }
}

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    // 非 https 环境下 clipboard 可能不可用，退回 textarea 方案
    const ta = document.createElement('textarea')
    ta.value = text
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
  }
}

/** 去掉抗截断/流式扛截断/缓存等包装前后缀，下拉筛选、汇总、缓存和号池均按实际底层模型对齐 */
function baseModel(model: string): string {
  let s = String(model || '').trim()
  const prefixRe = /^(?:流式扛截断-|流式抗截断-|扛截断-|抗截断-|续写-|stream-antitrunc-|stream-anti-truncation-|antitrunc-|anti-truncation-|continuation-|continue-|models\/)/i
  const suffixRe = /(?:-缓存|-cache)$/i
  while (true) {
    const next = s.replace(prefixRe, '').replace(suffixRe, '')
    if (next === s) break
    s = next
  }
  return s
}

async function armCache(model: string) {
  cacheBusy.value = model
  try {
    await request(`/api/response-cache/${encodeURIComponent(model)}/arm`, { method: 'POST' })
    await loadData()
  } catch (err) {
    window.alert(err instanceof Error ? err.message : String(err))
  } finally {
    cacheBusy.value = null
  }
}

async function toggleCache(c: CacheItem) {
  if (c.armed) {
    await disarmCache(c.model)
  } else {
    await armCache(c.model)
  }
}

// ---- 缓存全文悬浮窗 ----
// ---- 分页 ----
const PAGE_SIZES = [20, 50, 100, 200] as const
const pageSize = ref<number>(Number(localStorage.getItem('aistudio.req.pageSize') || 50))
const currentPage = ref(1)

const totalPages = computed(() => Math.max(1, Math.ceil(filtered.value.length / pageSize.value)))

const paginated = computed(() => {
  const start = (currentPage.value - 1) * pageSize.value
  return filtered.value.slice(start, start + pageSize.value)
})

const pageRange = computed(() => {
  const total = filtered.value.length
  if (!total) return '0'
  const start = (currentPage.value - 1) * pageSize.value + 1
  const end = Math.min(currentPage.value * pageSize.value, total)
  return `${start}–${end} / ${total}`
})

function goPage(p: number) {
  currentPage.value = Math.min(Math.max(1, p), totalPages.value)
}
function setPageSize(n: number) {
  pageSize.value = n
  localStorage.setItem('aistudio.req.pageSize', String(n))
  currentPage.value = 1
}

// 筛选/排序/每页条数变化时回到第一页
watch([cycleFilter, modelFilter, accountFilter, statusFilter, sourceFilter, sortKey, sortAsc, pageSize], () => {
  currentPage.value = 1
})
watch(cycleFilter, () => {
  if (
    modelFilter.value !== 'all'
    && !cycleEntries.value.some((e) => baseModel(e.model) === modelFilter.value)
  ) {
    modelFilter.value = 'all'
  }
})
watch(totalPages, (tp) => {
  if (currentPage.value > tp) currentPage.value = tp
})


const cacheModal = ref<{ model: string; text: string; chars: number; entryId: number | null } | null>(null)
const cacheModalLoading = ref(false)

async function openCacheText(model: string) {
  cacheModalLoading.value = true
  cacheModal.value = { model, text: '', chars: 0, entryId: null }
  try {
    const data = await request<{
      model: string
      text: string
      chars: number
      entry_id: number | null
    }>(`/api/response-cache/${encodeURIComponent(model)}`)
    cacheModal.value = {
      model: data.model || model,
      text: data.text || '',
      chars: data.chars || 0,
      entryId: data.entry_id ?? null,
    }
  } catch (err) {
    cacheModal.value = null
    window.alert(err instanceof Error ? err.message : String(err))
  } finally {
    cacheModalLoading.value = false
  }
}

function closeCacheModal() {
  cacheModal.value = null
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && cacheModal.value) closeCacheModal()
}

onMounted(() => {
  loadCollapsed()
  window.addEventListener('keydown', onKeydown)
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))

async function disarmCache(model: string) {
  cacheBusy.value = model
  try {
    await request(`/api/response-cache/${encodeURIComponent(model)}`, { method: 'DELETE' })
    await loadData()
  } catch {
    // 忽略
  } finally {
    cacheBusy.value = null
  }
}

const viewStats = computed(() => {
  if (cycleFilter.value === 'all') return stats.value
  const list = cycleEntries.value
  const total = list.length
  const ok = list.filter((e) => e.ok).length
  const errors = total - ok
  const avgMs = total ? Math.round((list.reduce((s, e) => s + e.duration_ms, 0) / total) * 10) / 10 : 0
  const ttfts = list.map((e) => e.ttft_ms).filter((v): v is number => v != null && v > 0)
  return {
    ...stats.value,
    total,
    ok,
    errors,
    avg_ms: avgMs,
    avg_ttft_ms: ttfts.length ? Math.round((ttfts.reduce((a, b) => a + b, 0) / ttfts.length) * 10) / 10 : null,
  }
})

const successRate = computed(() => {
  if (!viewStats.value.total) return '-'
  return `${Math.round((viewStats.value.ok / viewStats.value.total) * 100)}%`
})

const tokenTotals = computed(() => {
  let tin = 0
  let tout = 0
  for (const e of cycleEntries.value) {
    if (e.tokens_in != null) tin += e.tokens_in
    if (e.tokens_out != null) tout += e.tokens_out
  }
  return { tin, tout }
})
</script>

<template>
  <div class="space-y-6">
    <!-- 顶部周期筛选 + 一键折叠/展开所有分区 -->
    <div class="flex items-center justify-between gap-3 flex-wrap">
      <div class="flex items-center gap-2 flex-wrap">
        <span class="inline-flex items-center gap-1 text-xs text-gray-500 font-medium">
          <Calendar class="w-3.5 h-3.5 text-brand-600" />
          <span>周期（每天 {{ pad2(resetHour) }}:00 分界）：</span>
        </span>
        <button
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg border cursor-pointer transition-colors"
          :class="cycleFilter === 'all' ? 'bg-brand-500 border-brand-500 text-white' : 'border-gray-200 text-gray-600 hover:bg-gray-50 bg-white'"
          @click="cycleFilter = 'all'"
        >全部 ({{ stats.total }})</button>
        <button
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg border cursor-pointer transition-colors"
          :class="cycleFilter === currentCycleKey ? 'bg-brand-500 border-brand-500 text-white' : 'border-gray-200 text-gray-600 hover:bg-gray-50 bg-white'"
          @click="cycleFilter = currentCycleKey"
        >本周期</button>
        <div class="inline-flex items-center rounded-lg border border-gray-200 bg-white overflow-hidden">
          <button
            type="button"
            class="px-2 py-1.5 text-gray-500 hover:bg-gray-50 disabled:opacity-30 cursor-pointer disabled:cursor-not-allowed"
            title="上一周期"
            :disabled="!canStepPrevCycle"
            @click="stepCycle(-1)"
          >
            <ChevronLeft class="w-3.5 h-3.5" />
          </button>
          <select
            v-model="cycleFilter"
            class="text-xs px-2 py-1.5 bg-white text-gray-700 border-x border-gray-200 cursor-pointer focus:outline-none"
          >
            <option value="all">全部日期（最近 {{ stats.capacity }} 条）</option>
            <option v-for="opt in cycleOptions" :key="opt.key" :value="opt.key">{{ opt.label }}</option>
          </select>
          <button
            type="button"
            class="px-2 py-1.5 text-gray-500 hover:bg-gray-50 disabled:opacity-30 cursor-pointer disabled:cursor-not-allowed"
            title="下一周期"
            :disabled="!canStepNextCycle"
            @click="stepCycle(1)"
          >
            <ChevronRight class="w-3.5 h-3.5" />
          </button>
        </div>
        <span v-if="activeCycleOption" class="text-[11px] text-brand-700 bg-brand-50 px-2 py-1 rounded-md">
          {{ activeCycleOption.rangeText }}
        </span>
      </div>

      <div class="flex items-center gap-2">
        <span class="text-xs text-gray-400 mr-1">分区：</span>
        <button
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer"
          @click="expandAll"
        >全部展开</button>
        <button
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer"
          @click="collapseAll"
        >全部折叠</button>
      </div>
    </div>

    <!-- 统计卡 -->
    <div>
      <div
        class="flex items-center gap-2 cursor-pointer select-none group mb-3 -mx-2 px-2 py-1.5 rounded-lg hover:bg-gray-50"
        role="button"
        tabindex="0"
        @click="toggleSection('stats')"
        @keydown.enter.prevent="toggleSection('stats')"
        @keydown.space.prevent="toggleSection('stats')"
      >
        <component
          :is="collapsed.stats ? ChevronRight : ChevronDown"
          class="w-4 h-4 text-gray-400 group-hover:text-gray-600 shrink-0"
        />
        <h3 class="text-sm font-bold text-gray-900">统计概览</h3>
        <span v-if="collapsed.stats" class="text-xs text-gray-400">
          · 共 {{ viewStats.total }} 次，成功 {{ viewStats.ok }} / 失败 {{ viewStats.errors }}
        </span>
      </div>
      <div
        v-show="!collapsed.stats"
        class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4"
      >
      <StatCard
        label="请求总数"
        :value="viewStats.total"
        :sub-value="cycleFilter === 'all' ? (stats.persisted ? '已持久化 · 上限 ' + stats.capacity : '仅内存 · 上限 ' + stats.capacity) : '当前所选周期 · 库内共 ' + stats.total + '/' + stats.capacity"
      >
        <template #icon><Activity class="w-4 h-4 text-brand-600" /></template>
      </StatCard>
      <StatCard
        label="成功率"
        :value="successRate"
        :sub-value="`成功 ${viewStats.ok} / 失败 ${viewStats.errors}`"
        :color="viewStats.errors > 0 ? 'amber' : 'green'"
      >
        <template #icon><AlertTriangle class="w-4 h-4 text-amber-500" /></template>
      </StatCard>
      <StatCard label="平均耗时" :value="fmtDur(viewStats.avg_ms)" sub-value="含流式全程">
        <template #icon><Timer class="w-4 h-4 text-blue-600" /></template>
      </StatCard>
      <StatCard
        label="平均首字延迟"
        :value="viewStats.avg_ttft_ms != null ? fmtDur(viewStats.avg_ttft_ms) : '-'"
        :sub-value="`Token 入 ${fmtNum(tokenTotals.tin)} / 出 ${fmtNum(tokenTotals.tout)}`"
      >
        <template #icon><Zap class="w-4 h-4 text-purple-600" /></template>
      </StatCard>
      </div>
    </div>

    <!-- 按模型汇总 -->
    <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
      <div
        class="px-5 py-4 border-b border-gray-100 flex items-center justify-between gap-3 flex-wrap cursor-pointer select-none group hover:bg-gray-50/70 transition-colors"
        role="button"
        tabindex="0"
        @click="toggleSection('byModel')"
        @keydown.enter.prevent="toggleSection('byModel')"
        @keydown.space.prevent="toggleSection('byModel')"
      >
        <div class="flex items-start gap-2 text-left min-w-0">
          <component
            :is="collapsed.byModel ? ChevronRight : ChevronDown"
            class="w-4 h-4 mt-0.5 text-gray-400 group-hover:text-gray-600 shrink-0"
          />
          <div class="min-w-0">
            <h3 class="text-sm font-bold text-gray-900">按模型汇总</h3>
            <p class="text-xs text-gray-400 mt-0.5">点击任意一行可筛选下方明细</p>
          </div>
        </div>
        <button
          v-if="modelFilter !== 'all'"
          type="button"
          class="text-xs px-2.5 py-1.5 rounded-lg bg-brand-50 text-brand-700 font-medium cursor-pointer hover:bg-brand-100"
          @click.stop="modelFilter = 'all'"
        >
          清除筛选：{{ modelFilter }}
        </button>
      </div>
      <div v-show="!collapsed.byModel" class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead class="bg-gray-50/70 text-xs text-gray-500 uppercase tracking-wider">
            <tr>
              <th class="text-left font-semibold px-5 py-2.5">模型</th>
              <th class="text-right font-semibold px-3 py-2.5">请求</th>
              <th class="text-right font-semibold px-3 py-2.5">成功率</th>
              <th class="text-right font-semibold px-3 py-2.5">平均耗时</th>
              <th class="text-right font-semibold px-3 py-2.5">平均首字</th>
              <th class="text-right font-semibold px-3 py-2.5">输入 Token</th>
              <th class="text-right font-semibold px-3 py-2.5">输出 Token</th>
              <th class="text-right font-semibold px-5 py-2.5">流式</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!modelSummaries.length">
              <td colspan="8" class="text-center text-gray-400 py-10">暂无数据</td>
            </tr>
            <tr
              v-for="m in modelSummaries"
              :key="m.model"
              class="border-t border-gray-100 cursor-pointer transition-colors"
              :class="modelFilter === m.model ? 'bg-brand-50/60' : 'hover:bg-gray-50'"
              @click="modelFilter = modelFilter === m.model ? 'all' : m.model"
            >
              <td class="px-5 py-2.5 font-medium text-brand-700 truncate max-w-[220px]">{{ m.model }}</td>
              <td class="px-3 py-2.5 text-right tabular-nums text-gray-700">{{ m.total }}</td>
              <td class="px-3 py-2.5 text-right tabular-nums" :class="m.errors ? 'text-amber-600' : 'text-emerald-600'">
                {{ Math.round((m.ok / m.total) * 100) }}%
              </td>
              <td class="px-3 py-2.5 text-right tabular-nums text-gray-700">{{ fmtDur(m.avgMs) }}</td>
              <td class="px-3 py-2.5 text-right tabular-nums text-blue-600">{{ fmtDur(m.avgTtft) }}</td>
              <td class="px-3 py-2.5 text-right tabular-nums text-fuchsia-600">{{ fmtNum(m.tokensIn) }}</td>
              <td class="px-3 py-2.5 text-right tabular-nums text-emerald-600">{{ fmtNum(m.tokensOut) }}</td>
              <td class="px-5 py-2.5 text-right tabular-nums text-gray-500">{{ m.streams }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>


    <!-- 响应缓存：每个模型保留最新一次正文，可武装为「下次直接返回」 -->
    <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
      <div
        class="px-5 py-4 border-b border-gray-100 cursor-pointer select-none group hover:bg-gray-50/70 transition-colors"
        role="button"
        tabindex="0"
        @click="toggleSection('cache')"
        @keydown.enter.prevent="toggleSection('cache')"
        @keydown.space.prevent="toggleSection('cache')"
      >
        <div class="flex items-start gap-2 text-left w-full">
          <component
            :is="collapsed.cache ? ChevronRight : ChevronDown"
            class="w-4 h-4 mt-0.5 text-gray-400 group-hover:text-gray-600 shrink-0"
          />
          <div class="min-w-0">
            <h3 class="text-sm font-bold text-gray-900">响应缓存（每个模型最新一条）</h3>
            <p class="text-xs text-gray-400 mt-0.5">
              点右侧「武装」后，该模型的**下一次调用直接返回这份缓存正文**，不再请求 Google。
              只生效一次，30 分钟后自动失效。
              <span class="text-brand-600">带不带「抗截断-」前缀都命中同一份缓存。</span>
            </p>
          </div>
        </div>
      </div>
      <div v-show="!collapsed.cache" class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead class="bg-gray-50/70 text-xs text-gray-500 uppercase tracking-wider">
            <tr>
              <th class="text-left font-semibold px-5 py-2.5">模型</th>
              <th class="text-right font-semibold px-3 py-2.5 w-[90px]">字数</th>
              <th class="text-left font-semibold px-3 py-2.5">来源记录</th>
              <th class="text-left font-semibold px-3 py-2.5 w-[110px]">状态</th>
              <th class="text-right font-semibold px-5 py-2.5 w-[110px]">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!cacheItems.length">
              <td colspan="5" class="text-center text-gray-400 py-8">
                还没有缓存。先让某个模型成功返回一次，这里就会出现它。
              </td>
            </tr>
            <tr v-for="c in cacheItems" :key="c.model" class="border-t border-gray-100">
              <td class="px-5 py-2.5 font-medium text-brand-700">{{ c.model }}</td>
              <td class="px-3 py-2.5 text-right tabular-nums text-gray-700">{{ c.chars }}</td>
              <td class="px-3 py-2.5 text-xs">
                <button
                  type="button"
                  class="text-left w-full group cursor-pointer"
                  :title="'点击查看完整正文'"
                  @click="openCacheText(c.model)"
                >
                  <span class="font-mono text-gray-400 mr-2">#{{ c.entry_id ?? '-' }}</span>
                  <span class="text-gray-500 group-hover:text-brand-600 group-hover:underline">
                    {{ c.preview }}<span v-if="c.chars > c.preview.length" class="text-gray-300">…</span>
                  </span>
                </button>
              </td>
              <td class="px-3 py-2.5">
                <span
                  v-if="c.armed"
                  class="text-[11px] px-2 py-0.5 rounded font-semibold bg-amber-100 text-amber-700"
                >已武装 · 下次命中</span>
                <span v-else class="text-[11px] px-2 py-0.5 rounded bg-gray-100 text-gray-500">就绪</span>
              </td>
              <td class="px-5 py-2.5 text-right">
                <button
                  type="button"
                  class="text-[11px] px-2.5 py-1 rounded border font-medium cursor-pointer transition-colors"
                  :class="
                    c.armed
                      ? 'border-amber-300 bg-amber-50 text-amber-700 hover:bg-amber-100'
                      : 'border-brand-300 bg-brand-50 text-brand-700 hover:bg-brand-100'
                  "
                  :disabled="cacheBusy === c.model"
                  @click="toggleCache(c)"
                >
                  {{ cacheBusy === c.model ? '处理中…' : c.armed ? '取消武装' : '武装' }}
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 请求明细 -->
    <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
      <div
        class="px-5 py-4 border-b border-gray-100 flex items-center justify-between gap-3 flex-wrap cursor-pointer select-none group hover:bg-gray-50/70 transition-colors"
        role="button"
        tabindex="0"
        @click="toggleSection('detail')"
        @keydown.enter.prevent="toggleSection('detail')"
        @keydown.space.prevent="toggleSection('detail')"
      >
        <div class="flex items-start gap-2 text-left min-w-0">
          <component
            :is="collapsed.detail ? ChevronRight : ChevronDown"
            class="w-4 h-4 mt-0.5 text-gray-400 group-hover:text-gray-600 shrink-0"
          />
          <div class="min-w-0">
            <h3 class="text-sm font-bold text-gray-900">请求明细</h3>
            <p class="text-xs text-gray-400 mt-0.5">
              2 秒自动刷新，切到后台标签页自动暂停
              <span v-if="stats.persisted" class="text-emerald-600">
                · 已持久化，重启不丢（{{ stats.storage }}）
              </span>
              <span v-else class="text-amber-600">· 仅内存，重启后清空</span>
            </p>
          </div>
        </div>
        <div class="flex items-center gap-2 flex-wrap" @click.stop>
          <select
            v-model="cycleFilter"
            class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-gray-700 cursor-pointer"
            :title="'按每天 ' + pad2(resetHour) + ':00 分界查看'"
          >
            <option value="all">全部日期 ({{ cycleFilterBaseEntries.length }})</option>
            <option v-for="opt in cycleOptions" :key="opt.key" :value="opt.key">{{ opt.label }}</option>
          </select>
          <select
            v-model="modelFilter"
            class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-gray-700 cursor-pointer"
          >
            <option value="all">全部模型 ({{ modelFilterBaseEntries.length }})</option>
            <option v-for="m in models" :key="m.name" :value="m.name">{{ m.name }} ({{ m.count }})</option>
          </select>
          <select
            v-model="accountFilter"
            class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 bg-white text-gray-700 cursor-pointer max-w-[220px]"
          >
            <option value="all">全部凭证 ({{ accountFilterBaseEntries.length }})</option>
            <option v-for="a in accounts" :key="a.name" :value="a.name">{{ a.label }} ({{ a.count }})</option>
          </select>
          <div class="flex rounded-lg overflow-hidden border border-gray-200">
            <button
              v-for="opt in ([[ 'all', '全部' ], [ 'ok', '成功' ], [ 'bad', '失败' ]] as const)"
              :key="opt[0]"
              type="button"
              class="text-xs px-2.5 py-1.5 cursor-pointer transition-colors"
              :class="statusFilter === opt[0] ? 'bg-brand-500 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'"
              @click="statusFilter = opt[0]"
            >
              {{ opt[1] }}
            </button>
          </div>
          <div class="flex rounded-lg overflow-hidden border border-gray-200">
            <button
              v-for="opt in ([[ 'all', '全部来源' ], [ '本地直连', '本地直连' ], [ '中转站', '中转站' ]] as const)"
              :key="opt[0]"
              type="button"
              class="text-xs px-2.5 py-1.5 cursor-pointer transition-colors"
              :class="sourceFilter === opt[0] ? 'bg-blue-600 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'"
              @click="sourceFilter = opt[0]"
            >
              {{ opt[1] }}
            </button>
          </div>
          <button
            type="button"
            class="text-xs px-2.5 py-1.5 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer flex items-center gap-1"
            @click="clearAll"
          >
            <Trash2 class="w-3.5 h-3.5" /> 清空
          </button>
        </div>
      </div>

      <div v-if="loadError" class="px-5 py-3 text-xs text-rose-600 bg-rose-50 border-b border-rose-100">
        {{ loadError }}
      </div>

      <div v-show="!collapsed.detail" class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead class="bg-gray-50/70 text-xs text-gray-500 uppercase tracking-wider">
            <tr>
              <th class="w-8"></th>
              <th class="text-left font-semibold px-3 py-2.5">时间</th>
              <th class="text-left font-semibold px-3 py-2.5">模型</th>
              <th class="text-left font-semibold px-3 py-2.5">通道</th>
              <th class="text-left font-semibold px-3 py-2.5">来源</th>
              <th class="text-left font-semibold px-3 py-2.5">端点</th>
              <th class="text-left font-semibold px-3 py-2.5">状态</th>
              <th
                class="text-right font-semibold px-3 py-2.5 cursor-pointer select-none hover:text-gray-800"
                @click="toggleSort('duration_ms')"
              >
                <span class="inline-flex items-center gap-1">耗时 <ArrowUpDown class="w-3 h-3" /></span>
              </th>
              <th
                class="text-right font-semibold px-3 py-2.5 cursor-pointer select-none hover:text-gray-800"
                @click="toggleSort('ttft_ms')"
              >
                <span class="inline-flex items-center gap-1">首字 <ArrowUpDown class="w-3 h-3" /></span>
              </th>
              <th
                class="text-right font-semibold px-3 py-2.5 cursor-pointer select-none hover:text-gray-800"
                @click="toggleSort('tokens_in')"
              >
                <span class="inline-flex items-center gap-1">入 <ArrowUpDown class="w-3 h-3" /></span>
              </th>
              <th
                class="text-right font-semibold px-3 py-2.5 cursor-pointer select-none hover:text-gray-800"
                @click="toggleSort('tokens_out')"
              >
                <span class="inline-flex items-center gap-1">出 <ArrowUpDown class="w-3 h-3" /></span>
              </th>
              <th class="text-left font-semibold px-3 py-2.5">凭证</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!filtered.length">
              <td colspan="12" class="text-center text-gray-400 py-12">
                暂无请求记录。发起一次模型调用后会自动出现在这里。
              </td>
            </tr>
            <template v-for="e in paginated" :key="e.id">
              <tr class="border-t border-gray-100 hover:bg-gray-50/80 transition-colors">
                <td class="px-2 py-2.5 text-center">
                  <button
                    type="button"
                    class="text-gray-400 hover:text-gray-700 cursor-pointer"
                    @click="toggleRow(e.id)"
                  >
                    <ChevronDown v-if="expandedId === e.id" class="w-4 h-4" />
                    <ChevronRight v-else class="w-4 h-4" />
                  </button>
                </td>
                <td class="px-3 py-2.5 text-xs text-gray-500 tabular-nums whitespace-nowrap">{{ e.time }}</td>
                <td class="px-3 py-2.5 font-medium text-brand-700 truncate max-w-[180px]" :title="e.model">{{ e.model }}</td>
                <td class="px-3 py-2.5">
                  <span
                    class="text-[11px] px-1.5 py-0.5 rounded font-medium"
                    :class="e.channel === 'OpenAI' ? 'bg-emerald-50 text-emerald-700' : 'bg-blue-50 text-blue-700'"
                  >{{ e.channel }}</span>
                </td>
                <td class="px-3 py-2.5 whitespace-nowrap">
                  <span
                    class="text-[11px] px-1.5 py-0.5 rounded font-medium"
                    :class="(e.source || '本地直连') === '中转站' ? 'bg-indigo-50 text-indigo-700' : 'bg-gray-100 text-gray-700'"
                  >{{ e.source || '本地直连' }}</span>
                </td>
                <td class="px-3 py-2.5 text-xs text-gray-500 font-mono truncate max-w-[240px]">{{ e.path }}</td>
                <td class="px-3 py-2.5 whitespace-nowrap">
                  <span v-if="e.state === 'streaming'" class="text-amber-600 font-semibold">
                    <span class="inline-block w-1.5 h-1.5 rounded-full bg-amber-500 mr-1 animate-pulse" />进行中
                  </span>
                  <span v-else-if="e.ok" class="text-emerald-600 font-semibold">✓ {{ e.status }}</span>
                  <span v-else class="text-rose-600 font-semibold" :title="e.error || ''">
                    ✗ {{ e.status }}<template v-if="e.status === 200 && e.error"> · 上游报错</template>
                  </span>
                </td>
                <td class="px-3 py-2.5 text-right tabular-nums text-gray-700 whitespace-nowrap">{{ fmtDur(e.duration_ms) }}</td>
                <td class="px-3 py-2.5 text-right tabular-nums text-blue-600 whitespace-nowrap">{{ fmtDur(e.ttft_ms) }}</td>
                <td class="px-3 py-2.5 text-right tabular-nums text-fuchsia-600 whitespace-nowrap">{{ fmtNum(e.tokens_in) }}</td>
                <td class="px-3 py-2.5 text-right tabular-nums text-emerald-600 whitespace-nowrap">
                  <span>{{ fmtNum(e.tokens_out) }}</span>
                  <span
                    v-if="e.tokens_reasoning != null && e.tokens_reasoning > 0"
                    class="ml-1 text-[10px] px-1 py-0.5 rounded bg-violet-50 text-violet-600 font-medium"
                    :title="`其中思考 Token: ${fmtNum(e.tokens_reasoning)}`"
                  >思 {{ fmtNum(e.tokens_reasoning) }}</span>
                </td>
                <td class="px-3 py-2.5 text-xs text-gray-500 whitespace-nowrap">
                  <button
                    v-if="!isRevealed(e.id)"
                    type="button"
                    class="mask-chip px-2 py-0.5 rounded-md border border-dashed border-gray-300 bg-gradient-to-br from-gray-50 to-gray-200 text-gray-400 hover:border-brand-300 hover:text-brand-600 active:scale-95 transition-all cursor-pointer select-none"
                    title="点一下偷偷看"
                    @click.stop="revealRow(e.id)"
                  >
                    <span class="mask-emoji">{{ maskStyle(e.id).face }}</span>{{ maskStyle(e.id).text }}
                  </button>
                  <span
                    v-else
                    class="inline-flex items-center gap-1 cursor-pointer hover:text-brand-600 transition-colors"
                    title="再点一下藏回去"
                    @click.stop="hideRow(e.id)"
                  >
                    {{ e.account }}<span v-if="e.tier && e.tier !== '-'" class="text-gray-400"> · {{ e.tier }}</span>
                    <span class="text-[10px] text-gray-300">👁</span>
                  </span>
                </td>
              </tr>
              <tr v-if="expandedId === e.id" class="bg-gray-50/70 border-t border-gray-100">
                <td colspan="12" class="px-6 py-4">
                  <div class="grid grid-cols-2 sm:grid-cols-4 gap-x-6 gap-y-2 text-xs">
                    <div><span class="text-gray-400">记录号</span><div class="font-mono text-gray-800">#{{ e.id }}</div></div>
                    <div><span class="text-gray-400">方法</span><div class="font-mono text-gray-800">{{ e.method }}</div></div>
                    <div><span class="text-gray-400">流式</span><div class="text-gray-800">{{ e.stream ? '是' : '否' }}</div></div>
                    <div><span class="text-gray-400">状态</span><div class="text-gray-800">{{ e.status }} {{ e.ok ? '(成功)' : '(失败)' }}</div></div>
                    <div><span class="text-gray-400">提示输入</span><div class="font-mono text-fuchsia-600 tabular-nums">{{ fmtNum(e.tokens_in) }}</div></div>
                    <div>
                      <span class="text-gray-400">输出正文</span>
                      <div class="font-mono text-emerald-600 tabular-nums">
                        {{ e.tokens_out != null ? fmtNum(Math.max(0, e.tokens_out - (e.tokens_reasoning || 0))) : '-' }}
                      </div>
                    </div>
                    <div>
                      <span class="text-gray-400">思考 Token</span>
                      <div class="font-mono text-violet-600 tabular-nums font-medium">
                        {{ e.tokens_reasoning != null ? fmtNum(e.tokens_reasoning) : '-' }}
                      </div>
                    </div>
                    <div><span class="text-gray-400">输出合计</span><div class="font-mono text-gray-800 tabular-nums">{{ fmtNum(e.tokens_out) }}</div></div>
                    <div class="col-span-2 sm:col-span-4">
                      <span class="text-gray-400">模型</span>
                      <div class="flex items-center gap-2 flex-wrap mt-0.5">
                        <span class="font-mono font-medium text-brand-700 break-all">{{ e.model }}</span>
                        <button
                          type="button"
                          class="text-[11px] px-1.5 py-0.5 rounded border border-gray-200 text-gray-600 hover:bg-gray-100 cursor-pointer shrink-0"
                          @click.stop="copyText(e.model)"
                        >复制</button>
                      </div>
                    </div>
                    <div class="col-span-2"><span class="text-gray-400">端点</span><div class="font-mono text-gray-800 break-all">{{ e.path }}</div></div>
                    <div class="col-span-2">
                      <span class="text-gray-400">凭证</span>
                      <div class="text-gray-800">
                        <button
                          v-if="!isRevealed(e.id)"
                          type="button"
                          class="mask-chip px-2 py-0.5 rounded-md border border-dashed border-gray-300 bg-gradient-to-br from-gray-50 to-gray-200 text-gray-400 hover:border-brand-300 hover:text-brand-600 active:scale-95 transition-all cursor-pointer select-none text-[11px]"
                          @click.stop="revealRow(e.id)"
                        ><span class="mask-emoji">{{ maskStyle(e.id).face }}</span>{{ maskStyle(e.id).text }}</button>
                        <span v-else class="cursor-pointer hover:text-brand-600" title="再点一下藏回去" @click.stop="hideRow(e.id)">{{ e.account }} · {{ e.tier }} <span class="text-[10px] text-gray-300">👁</span></span>
                      </div>
                    </div>
                  </div>
                  <div
                    v-if="e.error"
                    class="mt-3 rounded-lg bg-rose-50 border border-rose-100 overflow-hidden"
                  >
                    <div class="px-3 py-2 flex items-start gap-2">
                      <span class="text-xs font-semibold text-rose-700 shrink-0">错误</span>
                      <span class="text-xs text-rose-700 break-words flex-1">{{ e.error }}</span>
                      <button
                        type="button"
                        class="text-[11px] px-2 py-0.5 rounded border border-rose-200 text-rose-600 hover:bg-rose-100 cursor-pointer shrink-0"
                        @click="copyText(e.error_detail || e.error || '')"
                      >复制</button>
                    </div>
                    <pre
                      v-if="e.error_detail"
                      class="px-3 pb-3 text-[11px] leading-relaxed text-rose-800/90 whitespace-pre-wrap break-all max-h-64 overflow-y-auto font-mono"
                    >{{ prettyDetail(e.error_detail) }}</pre>
                  </div>
                  <div
                    v-else-if="!e.ok && e.status === 200"
                    class="mt-3 px-3 py-2 rounded-lg bg-amber-50 border border-amber-100 text-xs text-amber-700"
                  >HTTP 200 但未产出内容（可能是流式被上游中断，或该请求在记录改版前发生）</div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <!-- 分页 -->
      <div
        class="px-5 py-3 border-t border-gray-100 flex items-center justify-between gap-3 flex-wrap bg-gray-50/40"
      >
        <div class="text-[11px] text-gray-500">
          显示 <span class="text-gray-800 font-medium">{{ pageRange }}</span> 条
          <span v-if="filtered.length !== entries.length" class="text-gray-400">
            （已筛选，共 {{ entries.length }} 条）
          </span>
        </div>

        <div class="flex items-center gap-3 flex-wrap">
          <div class="flex items-center gap-1.5">
            <span class="text-[11px] text-gray-400">每页</span>
            <div class="flex rounded-lg overflow-hidden border border-gray-200">
              <button
                v-for="s in PAGE_SIZES"
                :key="s"
                type="button"
                class="text-[11px] px-2 py-1 cursor-pointer"
                :class="
                  pageSize === s
                    ? 'bg-brand-500 text-white'
                    : 'bg-white text-gray-600 hover:bg-gray-50'
                "
                @click="setPageSize(s)"
              >{{ s }}</button>
            </div>
          </div>

          <div class="flex items-center gap-1">
            <button
              type="button"
              class="px-2 py-1 rounded-md border border-gray-200 text-[11px] text-gray-600 hover:bg-white disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              :disabled="currentPage <= 1"
              @click="goPage(1)"
            >«</button>
            <button
              type="button"
              class="px-2 py-1 rounded-md border border-gray-200 text-[11px] text-gray-600 hover:bg-white disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              :disabled="currentPage <= 1"
              @click="goPage(currentPage - 1)"
            >‹</button>

            <span class="text-[11px] text-gray-600 px-1 tabular-nums">
              {{ currentPage }} / {{ totalPages }}
            </span>

            <button
              type="button"
              class="px-2 py-1 rounded-md border border-gray-200 text-[11px] text-gray-600 hover:bg-white disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              :disabled="currentPage >= totalPages"
              @click="goPage(currentPage + 1)"
            >›</button>
            <button
              type="button"
              class="px-2 py-1 rounded-md border border-gray-200 text-[11px] text-gray-600 hover:bg-white disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              :disabled="currentPage >= totalPages"
              @click="goPage(totalPages)"
            >»</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 分模型号池：每个模型独立指针 -->
    <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
      <div
        class="px-5 py-4 border-b border-gray-100 cursor-pointer select-none group hover:bg-gray-50/70 transition-colors"
        role="button"
        tabindex="0"
        @click="toggleSection('pool')"
        @keydown.enter.prevent="toggleSection('pool')"
        @keydown.space.prevent="toggleSection('pool')"
      >
        <div class="flex items-start gap-2 text-left w-full">
          <component
            :is="collapsed.pool ? ChevronRight : ChevronDown"
            class="w-4 h-4 mt-0.5 text-gray-400 group-hover:text-gray-600 shrink-0"
          />
          <div class="min-w-0">
            <h3 class="text-sm font-bold text-gray-900">分模型号池</h3>
            <p class="text-xs text-gray-400 mt-0.5">
              每个模型各有独立指针。某个模型调用一次后只有它自己前进，其它模型不受影响。
              高亮框是「下次该用的号」。
              <span class="text-rose-500">红色划掉的号 = 该号在这个模型上配额耗尽、已移出轮换池，第二天自动恢复。</span>
              点它可以手动恢复。
            </p>
          </div>
        </div>
      </div>
      <div v-show="!collapsed.pool" class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead class="bg-gray-50/70 text-xs text-gray-500 uppercase tracking-wider">
            <tr>
              <th class="text-left font-semibold px-5 py-2.5 w-[240px]">模型</th>
              <th class="text-left font-semibold px-3 py-2.5">号池顺序（下次该用 → 依次）</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!modelPoolRows.length">
              <td colspan="2" class="text-center text-gray-400 py-8">还没有调用记录，号池指针尚未分配</td>
            </tr>
            <tr v-for="row in modelPoolRows" :key="row.model" class="border-t border-gray-100">
              <td class="px-5 py-3 font-medium text-brand-700 truncate max-w-[240px]">{{ row.model }}</td>
              <td class="px-3 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <template v-for="(accId, idx) in poolIds" :key="accId">
                    <span v-if="idx > 0" class="text-gray-300 text-xs">→</span>
                    <span
                      class="text-[11px] px-2 py-1 rounded-md border font-mono transition-colors"
                      :class="[
                        accId === row.cursor
                          ? 'bg-brand-500 text-white border-brand-500 font-semibold'
                          : accountCooldown(accId, row.model) > 0
                            ? 'bg-rose-50 text-rose-500 border-rose-200 line-through cursor-pointer hover:bg-rose-100'
                            : accountsById[accId]?.is_available === false
                              ? 'bg-gray-50 text-gray-400 border-gray-200 line-through'
                              : 'bg-white text-gray-600 border-gray-200',
                        cooldownBusy === `${accId}:${row.model}` ? 'opacity-50' : '',
                      ]"
                      :title="
                        accountCooldown(accId, row.model) > 0
                          ? `${accId}\n该号在 ${row.model} 上配额耗尽，已移出轮换池\n剩余 ${fmtCooldown(accountCooldown(accId, row.model))}\n点击手动恢复`
                          : accId
                      "
                      @click="
                        accountCooldown(accId, row.model) > 0 &&
                        resetModelCooldown(accId, row.model)
                      "
                    >
                      {{ accountLabel(accId) }}<span
                        v-if="accountCooldown(accId, row.model) > 0"
                        class="ml-1 text-[10px] no-underline"
                      >· {{ fmtCooldown(accountCooldown(accId, row.model)) }}</span>
                    </span>
                  </template>
                  <span v-if="!row.cursor" class="text-[11px] text-amber-600 font-medium ml-1">
                    （首次调用将从第一个开始）
                  </span>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

  </div>

  <!-- 缓存全文悬浮窗 -->
  <Teleport to="body">
    <div
      v-if="cacheModal"
      class="fixed inset-0 z-50 flex items-center justify-center p-4 sm:p-8"
      @click.self="closeCacheModal"
    >
      <div class="absolute inset-0 bg-gray-900/40 backdrop-blur-[2px]" @click="closeCacheModal" />
      <div
        class="relative w-full max-w-4xl max-h-[80vh] bg-white rounded-2xl shadow-2xl flex flex-col overflow-hidden"
      >
        <div class="px-5 py-4 border-b border-gray-100 flex items-start gap-3">
          <div class="min-w-0 flex-1">
            <h3 class="text-sm font-bold text-gray-900 truncate">
              {{ cacheModal.model }}
              <span class="text-gray-400 font-normal ml-2">
                {{ cacheModal.chars }} 字<template v-if="cacheModal.entryId"> · 来源 #{{ cacheModal.entryId }}</template>
              </span>
            </h3>
            <p class="text-xs text-gray-400 mt-0.5">该模型缓存的完整正文（下一次调用会原样返回）</p>
          </div>
          <button
            type="button"
            class="text-xs px-2.5 py-1 rounded border border-gray-200 text-gray-600 hover:bg-gray-50 cursor-pointer shrink-0"
            @click="copyText(cacheModal.text)"
          >复制</button>
          <button
            type="button"
            class="text-gray-400 hover:text-gray-700 cursor-pointer shrink-0 text-lg leading-none px-1"
            @click="closeCacheModal"
          >✕</button>
        </div>
        <div class="flex-1 overflow-y-auto px-5 py-4">
          <div v-if="cacheModalLoading" class="text-sm text-gray-400">加载中…</div>
          <pre
            v-else
            class="text-sm leading-relaxed text-gray-800 whitespace-pre-wrap break-words font-sans"
          >{{ cacheModal.text }}</pre>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
/* 凭证遮罩的小动效 */
.mask-chip .mask-emoji {
  display: inline-block;
  margin-right: 0.2rem;
  transition: transform 0.18s ease;
}
.mask-chip:hover .mask-emoji {
  transform: scale(1.3) rotate(-14deg);
}
@keyframes mask-wiggle {
  0%, 100% { transform: rotate(-6deg); }
  50% { transform: rotate(6deg); }
}
.mask-chip:active .mask-emoji {
  animation: mask-wiggle 0.3s ease-in-out 2;
}
</style>
