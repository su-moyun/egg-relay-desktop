<script setup lang="ts">
import { computed } from 'vue'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { usePolling } from '@/composables/usePolling.ts'
import StatCard from '@/components/ui/StatCard.vue'
import ModelStatsTable from '@/components/dashboard/ModelStatsTable.vue'
import QuickApiExamples from '@/components/dashboard/QuickApiExamples.vue'
import {
  RefreshCw,
  Users,
  Activity,
  AlertTriangle,
  Brain,
  Database,
} from 'lucide-vue-next'

const accountsStore = useAccountsStore()
const systemStore = useSystemStore()

const poolStats = computed(() => {
  let ready = 0
  let cooldown = 0
  let expired = 0
  let disabled = 0
  for (const acc of accountsStore.accountRows) {
    if (acc.enabled === false) {
      disabled += 1
      continue
    }
    if (acc.session_expired) {
      expired += 1
      continue
    }
    if (acc.is_available === false || (acc.cooldown_remaining || 0) > 0) {
      cooldown += 1
      continue
    }
    ready += 1
  }
  const total = accountsStore.accountRows.length
  return {
    total,
    ready,
    cooldown,
    expired,
    disabled,
    readyPercent: total > 0 ? Math.round((ready / total) * 100) : 0,
  }
})

const poolSummaryDisplay = computed(() => {
  const { ready, cooldown, expired, disabled } = poolStats.value
  const parts = [`可用 ${ready}`, `冷却 ${cooldown}`, `失效 ${expired}`]
  if (disabled > 0) parts.push(`停用 ${disabled}`)
  return parts.join(' · ')
})

const poolColor = computed<'default' | 'green' | 'amber' | 'red'>(() => {
  const { total, ready } = poolStats.value
  if (total === 0) return 'default'
  if (ready === 0) return 'red'
  if (ready === total) return 'green'
  return 'amber'
})

const totalAccountsCount = computed(() => accountsStore.accountRows.length)

const availableAccountsCount = computed(() => {
  const total = totalAccountsCount.value
  if (total === 0) return 0
  const available = accountsStore.accountRows.filter((a) => a.is_available !== false && a.enabled !== false).length
  return Math.min(available, total)
})

const reasoningTokensDisplay = computed(() => {
  const tokens = systemStore.stats?.totals?.reasoning_tokens || 0
  return tokens.toLocaleString()
})

const cachedTokensDisplay = computed(() => {
  const tokens = systemStore.stats?.totals?.cached_tokens || 0
  return tokens.toLocaleString()
})

async function loadData() {
  await Promise.all([
    accountsStore.fetchAll(),
    systemStore.fetchStats(),
  ])
}

usePolling(loadData, 10000)
</script>

<template>
  <div class="space-y-6">
    <!-- Stat Cards Grid -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
      <StatCard
        label="轮询池就绪率"
        :value="`${poolStats.readyPercent}%`"
        :sub-value="poolSummaryDisplay"
        :color="poolColor"
      >
        <template #icon>
          <RefreshCw class="w-4 h-4 text-emerald-600" />
        </template>
      </StatCard>

      <StatCard
        label="可用账号"
        :value="`${availableAccountsCount} / ${totalAccountsCount}`"
        color="default"
      >
        <template #icon>
          <Users class="w-4 h-4 text-brand-600" />
        </template>
      </StatCard>

      <StatCard
        label="总请求数"
        :value="systemStore.totalRequests"
        :sub-value="`成功 ${systemStore.totalSuccess}`"
        color="default"
      >
        <template #icon>
          <Activity class="w-4 h-4 text-blue-600" />
        </template>
      </StatCard>

      <StatCard
        label="429 配额耗尽"
        :value="systemStore.totalRateLimited"
        :color="systemStore.totalRateLimited > 0 ? 'amber' : 'default'"
      >
        <template #icon>
          <AlertTriangle class="w-4 h-4 text-amber-500" />
        </template>
      </StatCard>

      <StatCard
        label="思考 Tokens"
        :value="reasoningTokensDisplay"
        color="default"
      >
        <template #icon>
          <Brain class="w-4 h-4 text-purple-600" />
        </template>
      </StatCard>

      <StatCard
        label="缓存 Tokens"
        :value="cachedTokensDisplay"
        color="default"
      >
        <template #icon>
          <Database class="w-4 h-4 text-teal-600" />
        </template>
      </StatCard>
    </div>

    <!-- Model Statistics Table with Account Breakdown Accordion -->
    <ModelStatsTable
      :stats="systemStore.stats?.models || {}"
    />

    <!-- Quick API Reference Snippets -->
    <QuickApiExamples />
  </div>
</template>
