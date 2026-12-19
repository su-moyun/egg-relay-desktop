<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { request } from '@/api/client.ts'
import { ChevronDown, ChevronRight, Loader2, Lock, RefreshCw, Save, Unlock } from 'lucide-vue-next'
import { useCollapse } from '@/composables/useCollapse.ts'

interface Acc {
  id: string
  email: string
  tier: string
  enabled: boolean
}
interface Group {
  version: string
  models: string[]
}
type AclEntry = { mode: 'all' | 'only'; models: string[] }

const loading = ref(true)
const saving = ref(false)
const error = ref('')
const notice = ref('')

const accounts = ref<Acc[]>([])
const groups = ref<Group[]>([])
const acl = ref<Record<string, AclEntry>>({})
const expanded = ref<Record<string, boolean>>({})

function entryOf(id: string): AclEntry {
  return acl.value[id] || { mode: 'all', models: [] }
}

function isLimited(id: string): boolean {
  return entryOf(id).mode === 'only'
}

function setMode(id: string, mode: 'all' | 'only') {
  const cur = entryOf(id)
  acl.value = { ...acl.value, [id]: { mode, models: cur.models } }
  if (mode === 'only') expanded.value = { ...expanded.value, [id]: true }
}

function toggleModel(id: string, model: string) {
  const cur = entryOf(id)
  const set = new Set(cur.models)
  if (set.has(model)) set.delete(model)
  else set.add(model)
  acl.value = { ...acl.value, [id]: { mode: 'only', models: [...set].sort() } }
}

function toggleVersion(id: string, g: Group) {
  const cur = entryOf(id)
  const set = new Set(cur.models)
  const allOn = g.models.every((m) => set.has(m))
  for (const m of g.models) {
    if (allOn) set.delete(m)
    else set.add(m)
  }
  acl.value = { ...acl.value, [id]: { mode: 'only', models: [...set].sort() } }
}

function versionState(id: string, g: Group): 'all' | 'some' | 'none' {
  const set = new Set(entryOf(id).models)
  const n = g.models.filter((m) => set.has(m)).length
  if (n === 0) return 'none'
  if (n === g.models.length) return 'all'
  return 'some'
}

function summaryOf(id: string): string {
  const e = entryOf(id)
  if (e.mode === 'all') return '全部模型'
  if (e.models.length === 0) return '未选任何模型（该号不会被派单）'
  return `仅 ${e.models.length} 个模型`
}

async function load(forceRefresh = false) {
  loading.value = true
  error.value = ''
  try {
    const endpoint = forceRefresh ? '/account-acl?refresh=1' : '/account-acl'
    const d = await request<{
      accounts: Acc[]
      model_groups: Group[]
      acl: Record<string, AclEntry>
      total_models: number
    }>(endpoint)
    accounts.value = d.accounts || []
    groups.value = d.model_groups || []
    acl.value = { ...(d.acl || {}) }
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
    // 全放开的不必上报，后端也会自动忽略
    const payload: Record<string, AclEntry> = {}
    for (const a of accounts.value) {
      const e = entryOf(a.id)
      if (e.mode === 'only' && e.models.length) payload[a.id] = e
    }
    await request('/account-acl', {
      method: 'PUT',
      body: JSON.stringify({ acl: payload }),
    })
    notice.value = '已保存，下次派单立即按新规则选号'
    setTimeout(() => (notice.value = ''), 4000)
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

const { collapsed, toggle } = useCollapse('account-acl')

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
        <h3 class="text-sm font-bold text-gray-900">账号 × 模型 权限</h3>
        <p class="text-xs text-gray-400 mt-0.5">
          指定每个号能接哪些模型。默认「全放开」；设成「仅限」后，
          没勾的模型就不会派给这个号（该号仍然服务其它模型）。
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

    <div v-else class="p-5 space-y-3">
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
        <span class="text-[11px] text-gray-400">保存后下次派单立即生效</span>
      </div>

      <div v-if="error" class="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-lg px-3 py-2">
        {{ error }}
      </div>
      <div v-if="notice" class="text-xs text-emerald-700 bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2">
        {{ notice }}
      </div>

      <div
        v-for="a in accounts"
        :key="a.id"
        class="border rounded-xl overflow-hidden"
        :class="isLimited(a.id) ? 'border-brand-200' : 'border-gray-200'"
      >
        <!-- 账号行 -->
        <div class="px-3 py-2.5 flex items-center gap-3 flex-wrap bg-gray-50/60">
          <component
            :is="expanded[a.id] ? ChevronDown : ChevronRight"
            class="w-3.5 h-3.5 text-gray-400 cursor-pointer shrink-0"
            @click="expanded = { ...expanded, [a.id]: !expanded[a.id] }"
          />
          <div class="min-w-0 flex-1">
            <div class="text-xs font-semibold text-gray-900 truncate">{{ a.email }}</div>
            <div class="text-[11px] text-gray-400 font-mono">
              {{ a.id }} · {{ a.tier }} · {{ a.enabled ? '启用' : '已停用' }}
            </div>
          </div>
          <span class="text-[11px] text-gray-500">{{ summaryOf(a.id) }}</span>
          <div class="flex rounded-lg overflow-hidden border border-gray-200 shrink-0">
            <button
              type="button"
              class="text-[11px] px-2.5 py-1 cursor-pointer flex items-center gap-1"
              :class="!isLimited(a.id) ? 'bg-brand-500 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'"
              @click="setMode(a.id, 'all')"
            >
              <Unlock class="w-3 h-3" /> 全放开
            </button>
            <button
              type="button"
              class="text-[11px] px-2.5 py-1 cursor-pointer flex items-center gap-1"
              :class="isLimited(a.id) ? 'bg-brand-500 text-white' : 'bg-white text-gray-600 hover:bg-gray-50'"
              @click="setMode(a.id, 'only')"
            >
              <Lock class="w-3 h-3" /> 仅限
            </button>
          </div>
        </div>

        <!-- 模型勾选 -->
        <div v-if="expanded[a.id] && isLimited(a.id)" class="px-3 py-3 space-y-2 max-h-72 overflow-y-auto">
          <div v-for="g in groups" :key="g.version">
            <button
              type="button"
              class="text-[11px] font-semibold mb-1 cursor-pointer hover:text-brand-600 flex items-center gap-1"
              :class="versionState(a.id, g) === 'all' ? 'text-brand-600' : 'text-gray-400'"
              @click="toggleVersion(a.id, g)"
            >
              {{ g.version }}
              <span class="font-normal">
                ({{ versionState(a.id, g) === 'all' ? '全选' : versionState(a.id, g) === 'some' ? '部分' : '未选' }})
              </span>
            </button>
            <div class="flex flex-wrap gap-1">
              <button
                v-for="m in g.models"
                :key="m"
                type="button"
                class="text-[10px] px-1.5 py-0.5 rounded border font-mono cursor-pointer transition-colors"
                :class="
                  entryOf(a.id).models.includes(m)
                    ? 'bg-brand-500 text-white border-brand-500'
                    : 'bg-white text-gray-500 border-gray-200 hover:bg-gray-50'
                "
                @click="toggleModel(a.id, m)"
              >{{ m }}</button>
            </div>
          </div>
        </div>
      </div>
    </div>
    </div>
  </div>
</template>
