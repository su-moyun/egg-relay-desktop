<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RefreshCw, Gauge, Search } from 'lucide-vue-next'
import { request } from '@/api/client'

interface ModelQuotaRow {
  model: string
  eligible_accounts: number
  available_accounts: number
  total_calls: number
  used_calls: number
  remaining_calls: number
  error_calls?: number
  error_codes?: Record<string, number>
  has_token_limit: boolean
  total_tokens: number | null
  used_tokens: number
  remaining_tokens: number | null
}

interface QuotasPayload {
  enabled_accounts: number
  total_accounts: number
  tier_counts: Record<string, number>
  quota_reset_in_seconds: number
  quota_next_reset_at: string
  models: ModelQuotaRow[]
}

const loading = ref(false)
const error = ref('')
const data = ref<QuotasPayload | null>(null)
const keyword = ref('')
const onlyAvailable = ref(false)

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = await request<QuotasPayload>('/stats/quotas')
  } catch (e: unknown) {
    const err = e as { response?: { data?: { detail?: string } }; message?: string }
    error.value = err?.response?.data?.detail || err?.message || '加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(load)

const filteredModels = computed(() => {
  const rows = data.value?.models || []
  const kw = keyword.value.trim().toLowerCase()
  return rows.filter((r) => {
    if (onlyAvailable.value && r.available_accounts <= 0) return false
    if (kw && !r.model.toLowerCase().includes(kw)) return false
    return true
  })
})

function fmtNum(n: number | null | undefined): string {
  if (n === null || n === undefined) return '-'
  return n.toLocaleString('zh-CN')
}

function fmtTokens(n: number | null | undefined): string {
  if (n === null || n === undefined) return '无限制'
  if (n >= 100_000_000) return `${(n / 100_000_000).toFixed(2)} 亿`
  if (n >= 10_000) return `${Math.round(n / 10_000).toLocaleString('zh-CN')} 万`
  return n.toLocaleString('zh-CN')
}

function fmtCountdown(sec: number): string {
  const h = Math.floor(sec / 3600)
  const m = Math.floor((sec % 3600) / 60)
  return `${h} 小时 ${m} 分钟`
}

function errorCodeEntries(row: ModelQuotaRow): [string, number][] {
  return Object.entries(row.error_codes || {}).sort(
    (a, b) => b[1] - a[1] || Number(a[0]) - Number(b[0]),
  )
}

function pct(rem: number | null, total: number | null): number {
  if (!total || total <= 0 || rem === null) return 0
  return Math.max(0, Math.min(100, Math.round((rem / total) * 100)))
}
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h1 class="text-xl font-bold text-gray-900 flex items-center gap-2">
          <Gauge class="w-5 h-5 text-brand-600" />
          模型额度总量
        </h1>
        <p class="text-xs text-gray-500 mt-1">
          按当前所有已启用账号实时汇总每个模型的每日总额度与剩余可用额度（北京时间 16:00 重置）
        </p>
      </div>
      <button
        type="button"
        :disabled="loading"
        class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-medium bg-white border border-gray-200 text-gray-700 hover:bg-gray-50 disabled:opacity-50 cursor-pointer"
        @click="load"
      >
        <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': loading }" />
        刷新额度
      </button>
    </div>

    <div v-if="error" class="p-3 rounded-xl bg-red-50 border border-red-200 text-xs text-red-700">
      {{ error }}
    </div>

    <div v-if="data" class="grid grid-cols-1 sm:grid-cols-3 gap-4">
      <div class="bg-white border border-gray-200/80 rounded-2xl p-4">
        <div class="text-xs text-gray-500">已启用账号</div>
        <div class="text-2xl font-bold text-gray-900 mt-1">
          {{ data.enabled_accounts }} <span class="text-xs font-normal text-gray-400">/ {{ data.total_accounts }}</span>
        </div>
      </div>
      <div class="bg-white border border-gray-200/80 rounded-2xl p-4">
        <div class="text-xs text-gray-500">账号等级分布</div>
        <div class="flex flex-wrap gap-1.5 mt-2">
          <span
            v-for="(cnt, tier) in data.tier_counts"
            :key="tier"
            class="px-2 py-0.5 rounded-lg text-xs font-medium bg-brand-50 text-brand-700"
          >
            {{ tier }}: {{ cnt }}
          </span>
          <span v-if="!Object.keys(data.tier_counts).length" class="text-xs text-gray-400">暂无启用账号</span>
        </div>
      </div>
      <div class="bg-white border border-gray-200/80 rounded-2xl p-4">
        <div class="text-xs text-gray-500">距离下次额度重置</div>
        <div class="text-lg font-bold text-gray-900 mt-1">
          {{ fmtCountdown(data.quota_reset_in_seconds) }}
        </div>
        <div class="text-[11px] text-gray-400 mt-0.5">{{ data.quota_next_reset_at }}</div>
      </div>
    </div>

    <div class="bg-white border border-gray-200/80 rounded-2xl p-4 space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-3">
        <div class="relative w-64">
          <Search class="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            v-model="keyword"
            type="text"
            placeholder="筛选模型名..."
            class="w-full pl-9 pr-3 py-1.5 text-xs border border-gray-200 rounded-xl focus:outline-none focus:border-brand-500"
          />
        </div>
        <label class="inline-flex items-center gap-2 text-xs text-gray-600 cursor-pointer">
          <input v-model="onlyAvailable" type="checkbox" class="rounded border-gray-300" />
          只看当前有可用额度的模型
        </label>
      </div>

      <div class="overflow-x-auto">
        <table class="w-full text-left border-collapse text-xs">
          <thead>
            <tr class="border-b border-gray-100 text-gray-400">
              <th class="py-2.5 pr-4 font-medium">模型</th>
              <th class="py-2.5 px-3 font-medium">可用账号 / 适用账号</th>
              <th class="py-2.5 px-3 font-medium">调用次数（剩余 / 总量）</th>
              <th class="py-2.5 px-3 font-medium">Token 额度（剩余 / 总量）</th>
              <th class="py-2.5 pl-3 font-medium">状态</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100">
            <tr v-for="row in filteredModels" :key="row.model" class="hover:bg-gray-50/70">
              <td class="py-3 pr-4 font-mono font-medium text-gray-900">{{ row.model }}</td>
              <td class="py-3 px-3 text-gray-700">
                <span class="font-semibold">{{ row.available_accounts }}</span>
                <span class="text-gray-400"> / {{ row.eligible_accounts }}</span>
              </td>
              <td class="py-3 px-3">
                <div class="flex items-center justify-between gap-2 mb-1">
                  <span class="font-semibold text-gray-900">{{ fmtNum(row.remaining_calls) }}</span>
                  <span class="text-gray-400">/ {{ fmtNum(row.total_calls) }} 次（已用 {{ fmtNum(row.used_calls) }}）</span>
                </div>
                <div class="w-44 h-1.5 bg-gray-100 rounded-full overflow-hidden">
                  <div
                    class="h-full bg-brand-500 rounded-full transition-all"
                    :style="{ width: pct(row.remaining_calls, row.total_calls) + '%' }"
                  />
                </div>
                <div
                  v-if="row.error_calls"
                  class="mt-2 flex flex-wrap items-center gap-1 text-[11px] leading-none text-rose-600"
                >
                  <span class="font-medium">错误 {{ fmtNum(row.error_calls) }} 次</span>
                  <span
                    v-for="[code, cnt] in errorCodeEntries(row)"
                    :key="code"
                    class="inline-flex items-center px-1.5 py-0.5 rounded-md bg-rose-50 border border-rose-100 font-mono"
                    :title="`错误码 ${code}：${cnt} 次`"
                  >{{ code }}×{{ cnt }}</span>
                </div>
              </td>
              <td class="py-3 px-3">
                <template v-if="row.has_token_limit">
                  <div class="flex items-center justify-between gap-2 mb-1">
                    <span class="font-semibold text-gray-900">{{ fmtTokens(row.remaining_tokens) }}</span>
                    <span class="text-gray-400">/ {{ fmtTokens(row.total_tokens) }}（已用 {{ fmtTokens(row.used_tokens) }}）</span>
                  </div>
                  <div class="w-44 h-1.5 bg-gray-100 rounded-full overflow-hidden">
                    <div
                      class="h-full bg-emerald-500 rounded-full transition-all"
                      :style="{ width: pct(row.remaining_tokens, row.total_tokens) + '%' }"
                    />
                  </div>
                </template>
                <span v-else class="text-gray-400">仅按次数限制（已用 {{ fmtTokens(row.used_tokens) }}）</span>
              </td>
              <td class="py-3 pl-3">
                <span
                  v-if="row.available_accounts > 0"
                  class="inline-flex px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-50 text-emerald-700"
                >
                  可用
                </span>
                <span
                  v-else-if="row.eligible_accounts > 0"
                  class="inline-flex px-2 py-0.5 rounded-full text-[11px] font-medium bg-amber-50 text-amber-700"
                >
                  已耗尽 / 冷却中
                </span>
                <span
                  v-else
                  class="inline-flex px-2 py-0.5 rounded-full text-[11px] font-medium bg-gray-100 text-gray-500"
                >
                  无适用账号
                </span>
              </td>
            </tr>
            <tr v-if="!filteredModels.length">
              <td colspan="5" class="py-8 text-center text-gray-400">暂无匹配的模型数据</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>
