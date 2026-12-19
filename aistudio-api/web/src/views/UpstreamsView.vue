<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import {
  RefreshCw,
  Save,
  Server,
  CheckCircle2,
  AlertCircle,
  Layers,
  Plus,
  Trash2,
  X,
} from 'lucide-vue-next'
import { request } from '@/api/client.ts'

interface UpstreamStats {
  in_flight: number
  total_requests: number
  success_count: number
  error_count: number
  last_latency_ms: number | null
  last_error: string
}

interface UpstreamItem {
  id: string
  name: string
  enabled: boolean
  base_url: string
  api_key_masked: string
  has_api_key: boolean
  prefix: string
  max_concurrency: number
  expose_native_wrappers: boolean
  models: string[]
  stats: UpstreamStats
}

interface EditDraft {
  name: string
  enabled: boolean
  base_url: string
  api_key: string
  prefix: string
  max_concurrency: number
  expose_native_wrappers: boolean
}

const loading = ref(true)
const upstreams = ref<UpstreamItem[]>([])
const drafts = reactive<Record<string, EditDraft>>({})
const savingId = ref<string | null>(null)
const refreshingId = ref<string | null>(null)
const deletingId = ref<string | null>(null)
const showCreate = ref(false)
const creating = ref(false)
const notice = ref<{ type: 'ok' | 'err'; text: string } | null>(null)

const createForm = reactive<EditDraft>({
  name: '',
  enabled: true,
  base_url: '',
  api_key: '',
  prefix: '',
  max_concurrency: 1,
  expose_native_wrappers: false,
})

function syncList(list: UpstreamItem[]) {
  upstreams.value = list
  for (const item of list) {
    drafts[item.id] = {
      name: item.name,
      enabled: item.enabled,
      base_url: item.base_url,
      api_key: '',
      prefix: item.prefix,
      max_concurrency: item.max_concurrency,
      expose_native_wrappers: Boolean(item.expose_native_wrappers),
    }
  }
}

async function fetchAll() {
  loading.value = true
  try {
    const res = await request<{ upstreams: UpstreamItem[] }>('/api/upstreams')
    syncList(res.upstreams)
  } catch (e: unknown) {
    notice.value = { type: 'err', text: e instanceof Error ? e.message : '加载失败' }
  } finally {
    loading.value = false
  }
}

async function handleCreate() {
  if (!createForm.base_url.trim() || !createForm.prefix.trim()) {
    notice.value = { type: 'err', text: 'Base URL 和模型前缀不能为空' }
    return
  }
  creating.value = true
  notice.value = null
  try {
    const res = await request<{ upstreams: UpstreamItem[] }>('/api/upstreams', {
      method: 'POST',
      body: JSON.stringify({
        name: createForm.name.trim() || createForm.prefix.trim().replace(/-+$/, ''),
        enabled: createForm.enabled,
        base_url: createForm.base_url.trim(),
        api_key: createForm.api_key.trim(),
        prefix: createForm.prefix.trim(),
        max_concurrency: Math.max(1, Number(createForm.max_concurrency) || 1),
        expose_native_wrappers: Boolean(createForm.expose_native_wrappers),
      }),
    })
    syncList(res.upstreams)
    showCreate.value = false
    createForm.name = ''
    createForm.base_url = ''
    createForm.api_key = ''
    createForm.prefix = ''
    createForm.max_concurrency = 1
    createForm.enabled = true
    createForm.expose_native_wrappers = false
    notice.value = { type: 'ok', text: '已新增独立上游并生效' }
  } catch (e: unknown) {
    notice.value = { type: 'err', text: e instanceof Error ? e.message : '新增失败' }
  } finally {
    creating.value = false
  }
}

function buildDraftPayload(d: EditDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    name: d.name.trim(),
    enabled: d.enabled,
    base_url: d.base_url.trim(),
    prefix: d.prefix.trim(),
    max_concurrency: Math.max(1, Number(d.max_concurrency) || 1),
    expose_native_wrappers: Boolean(d.expose_native_wrappers),
  }
  if (d.api_key.trim()) {
    payload.api_key = d.api_key.trim()
  }
  return payload
}

function hasUnsavedChanges(item: UpstreamItem): boolean {
  const d = drafts[item.id]
  if (!d) return false
  return (
    d.name.trim() !== item.name ||
    d.enabled !== item.enabled ||
    d.base_url.trim() !== item.base_url ||
    d.prefix.trim() !== item.prefix ||
    Number(d.max_concurrency) !== Number(item.max_concurrency) ||
    Boolean(d.expose_native_wrappers) !== Boolean(item.expose_native_wrappers) ||
    Boolean(d.api_key.trim())
  )
}

/** 拉取前先把表单里未保存的修改落库，避免「改了地址或开关但还在拉旧配置」。 */
async function syncDraftToServer(item: UpstreamItem): Promise<UpstreamItem> {
  const d = drafts[item.id]
  if (!d || !hasUnsavedChanges(item)) return item
  if (!d.base_url.trim() || !d.prefix.trim()) {
    throw new Error('请先填写 Base URL 与模型前缀再拉取')
  }
  const res = await request<{ upstreams: UpstreamItem[] }>(`/api/upstreams/${item.id}`, {
    method: 'PUT',
    body: JSON.stringify(buildDraftPayload(d)),
  })
  syncList(res.upstreams)
  return res.upstreams.find((u) => u.id === item.id) || item
}

async function handleSave(id: string) {
  const d = drafts[id]
  if (!d) return
  savingId.value = id
  notice.value = null
  try {
    const res = await request<{ upstreams: UpstreamItem[] }>(`/api/upstreams/${id}`, {
      method: 'PUT',
      body: JSON.stringify(buildDraftPayload(d)),
    })
    syncList(res.upstreams)
    notice.value = { type: 'ok', text: `上游「${d.name || id}」已保存并生效` }
  } catch (e: unknown) {
    notice.value = { type: 'err', text: e instanceof Error ? e.message : '保存失败' }
  } finally {
    savingId.value = null
  }
}

async function handleRefresh(item: UpstreamItem) {
  refreshingId.value = item.id
  notice.value = null
  try {
    const target = await syncDraftToServer(item)
    const res = await request<{
      ok: boolean
      count?: number
      latency_ms?: number
      error?: string
      upstream?: UpstreamItem
    }>(`/api/upstreams/${target.id}/refresh`, { method: 'POST' })
    if (res.upstream) {
      const idx = upstreams.value.findIndex((u) => u.id === target.id)
      if (idx >= 0) {
        upstreams.value[idx] = res.upstream
      }
    }
    if (res.ok) {
      notice.value = {
        type: 'ok',
        text: `「${target.name}」拉取成功：${res.count ?? 0} 个基础模型（${res.latency_ms ?? 0}ms）`,
      }
    } else {
      notice.value = { type: 'err', text: `「${target.name}」拉取失败：${res.error || '未知错误'}` }
    }
  } catch (e: unknown) {
    notice.value = { type: 'err', text: e instanceof Error ? e.message : '拉取失败' }
  } finally {
    refreshingId.value = null
  }
}

async function handleDelete(item: UpstreamItem) {
  deletingId.value = item.id
  notice.value = null
  try {
    const res = await request<{ upstreams: UpstreamItem[] }>(`/api/upstreams/${item.id}`, {
      method: 'DELETE',
    })
    syncList(res.upstreams)
    notice.value = { type: 'ok', text: `已删除上游「${item.name}」` }
  } catch (e: unknown) {
    notice.value = { type: 'err', text: e instanceof Error ? e.message : '删除失败' }
  } finally {
    deletingId.value = null
  }
}

onMounted(fetchAll)
</script>

<template>
  <div class="space-y-6">
    <!-- Header -->
    <div class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-2xl font-bold text-gray-900 tracking-tight flex items-center gap-2.5">
          <Server class="w-6 h-6 text-brand-600" />
          独立上游
        </h1>
        <p class="mt-1 text-sm text-gray-500">
          支持配置多个独立 OpenAI 兼容上游：完全不走本地 Cookie 凭证与账号轮换，按模型前缀路由并独立限制并发数。
        </p>
      </div>
      <div class="flex items-center gap-2.5">
        <button
          type="button"
          :disabled="loading"
          class="inline-flex items-center gap-2 px-4 py-2 rounded-xl border border-gray-200 bg-white text-sm font-medium text-gray-700 hover:bg-gray-50 cursor-pointer"
          @click="fetchAll"
        >
          <RefreshCw class="w-4 h-4" :class="{ 'animate-spin': loading }" />
          刷新状态
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-brand-600 text-white text-sm font-medium hover:bg-brand-700 cursor-pointer shadow-xs"
          @click="showCreate = !showCreate"
        >
          <Plus class="w-4 h-4" />
          新增独立上游
        </button>
      </div>
    </div>

    <!-- Notice -->
    <div
      v-if="notice"
      :class="[
        'flex items-center gap-2.5 px-4 py-3 rounded-xl text-sm border',
        notice.type === 'ok'
          ? 'bg-emerald-50 border-emerald-200 text-emerald-800'
          : 'bg-red-50 border-red-200 text-red-800',
      ]"
    >
      <CheckCircle2 v-if="notice.type === 'ok'" class="w-4 h-4 shrink-0" />
      <AlertCircle v-else class="w-4 h-4 shrink-0" />
      <span>{{ notice.text }}</span>
    </div>

    <!-- Create Form -->
    <div v-if="showCreate" class="bg-white rounded-2xl border-2 border-brand-200 p-6 shadow-xs space-y-4">
      <div class="flex items-center justify-between">
        <h2 class="text-base font-semibold text-gray-900">新增独立上游</h2>
        <button type="button" class="text-gray-400 hover:text-gray-600 cursor-pointer" @click="showCreate = false">
          <X class="w-5 h-5" />
        </button>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">上游名称</label>
          <input
            v-model="createForm.name"
            type="text"
            placeholder="例如：car2"
            class="w-full px-3.5 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">模型前缀（必填，唯一）</label>
          <input
            v-model="createForm.prefix"
            type="text"
            placeholder="例如：car2-"
            class="w-full px-3.5 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div class="md:col-span-2">
          <label class="block text-sm font-medium text-gray-700 mb-1">Base URL（必填）</label>
          <input
            v-model="createForm.base_url"
            type="text"
            placeholder="https://example.com（填根地址，无需带 /v1）"
            class="w-full px-3.5 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
          <p class="mt-1 text-xs text-gray-500">
            填根地址即可，系统会自动拼接 <code class="font-mono">/v1/models</code> 与 <code class="font-mono">/v1/chat/completions</code>；若误带末尾 <code class="font-mono">/v1</code> 或管理员私密路径 <code class="font-mono">/portal-&lt;令牌&gt;</code>，保存时会自动兼容去掉。
          </p>
        </div>
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">API Key</label>
          <input
            v-model="createForm.api_key"
            type="password"
            placeholder="sk-..."
            class="w-full px-3.5 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div>
          <label class="block text-sm font-medium text-gray-700 mb-1">最大并发数</label>
          <input
            v-model.number="createForm.max_concurrency"
            type="number"
            min="1"
            max="32"
            class="w-full px-3.5 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div class="md:col-span-2">
          <label class="inline-flex items-center gap-2 cursor-pointer select-none">
            <input v-model="createForm.expose_native_wrappers" type="checkbox" class="w-4 h-4 accent-brand-600 rounded" />
            <span class="text-sm font-medium text-gray-700">展开上游自带的扛截断/续写模型（expose_native_wrappers）</span>
          </label>
          <p class="mt-1 text-xs text-gray-500">
            开启后将在模型列表中保留上游原生返回的 <code class="font-mono">流式扛截断-</code> / <code class="font-mono">抗截断-</code> / <code class="font-mono">续写-</code> 模型名（不再二次叠包）。
          </p>
        </div>
      </div>
      <div class="flex justify-end gap-2.5 pt-2">
        <button
          type="button"
          class="px-4 py-2 rounded-xl border border-gray-200 text-sm text-gray-600 hover:bg-gray-50 cursor-pointer"
          @click="showCreate = false"
        >
          取消
        </button>
        <button
          type="button"
          :disabled="creating"
          class="px-4 py-2 rounded-xl bg-brand-600 text-white text-sm font-medium hover:bg-brand-700 disabled:opacity-50 cursor-pointer"
          @click="handleCreate"
        >
          {{ creating ? '创建中...' : '确认新增' }}
        </button>
      </div>
    </div>

    <!-- Empty -->
    <div
      v-if="!loading && upstreams.length === 0"
      class="bg-white rounded-2xl border border-gray-200/80 p-10 text-center text-sm text-gray-400"
    >
      暂无独立上游，点击右上角「新增独立上游」添加。
    </div>

    <!-- Upstream Cards -->
    <div v-for="item in upstreams" :key="item.id" class="bg-white rounded-2xl border border-gray-200/80 p-6 shadow-xs space-y-5">
      <!-- Card Header & Actions -->
      <div class="flex flex-wrap items-center justify-between gap-3 pb-4 border-b border-gray-100">
        <div class="flex items-center gap-3">
          <span class="font-semibold text-lg text-gray-900">{{ item.name }}</span>
          <span class="px-2.5 py-0.5 rounded-lg bg-brand-50 text-brand-700 text-xs font-mono border border-brand-200">
            前缀: {{ item.prefix }}
          </span>
          <span
            :class="[
              'px-2 py-0.5 rounded-lg text-xs font-medium',
              item.enabled ? 'bg-emerald-50 text-emerald-700' : 'bg-gray-100 text-gray-500',
            ]"
          >
            {{ item.enabled ? '启用中' : '已停用' }}
          </span>
        </div>

        <div class="flex items-center gap-2">
          <button
            type="button"
            :disabled="refreshingId === item.id"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-gray-200 text-xs font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-50 cursor-pointer"
            @click="handleRefresh(item)"
          >
            <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': refreshingId === item.id }" />
            {{ refreshingId === item.id ? '拉取中...' : '拉取模型' }}
          </button>
          <button
            type="button"
            :disabled="savingId === item.id"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-brand-600 text-white text-xs font-medium hover:bg-brand-700 disabled:opacity-50 cursor-pointer"
            @click="handleSave(item.id)"
          >
            <Save class="w-3.5 h-3.5" />
            {{ savingId === item.id ? '保存中...' : '保存' }}
          </button>
          <button
            type="button"
            :disabled="deletingId === item.id"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-red-200 text-xs font-medium text-red-600 hover:bg-red-50 disabled:opacity-50 cursor-pointer"
            @click="handleDelete(item)"
          >
            <Trash2 class="w-3.5 h-3.5" />
            删除
          </button>
        </div>
      </div>

      <!-- Mini Stats -->
      <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
        <div class="rounded-xl bg-gray-50 px-3.5 py-2.5">
          <div class="text-xs text-gray-500">当前并发 / 上限</div>
          <div class="mt-0.5 text-lg font-bold text-gray-900">
            {{ item.stats.in_flight }} <span class="text-sm font-normal text-gray-400">/ {{ item.max_concurrency }}</span>
          </div>
        </div>
        <div class="rounded-xl bg-gray-50 px-3.5 py-2.5">
          <div class="text-xs text-gray-500">累计请求 / 成功</div>
          <div class="mt-0.5 text-lg font-bold text-emerald-600">
            {{ item.stats.total_requests }} <span class="text-sm font-normal text-gray-400">/ {{ item.stats.success_count }}</span>
          </div>
        </div>
        <div class="rounded-xl bg-gray-50 px-3.5 py-2.5">
          <div class="text-xs text-gray-500">失败次数</div>
          <div class="mt-0.5 text-lg font-bold" :class="item.stats.error_count > 0 ? 'text-amber-600' : 'text-gray-900'">
            {{ item.stats.error_count }}
          </div>
        </div>
        <div class="rounded-xl bg-gray-50 px-3.5 py-2.5">
          <div class="text-xs text-gray-500">最近耗时</div>
          <div class="mt-0.5 text-lg font-bold text-gray-900">
            {{ item.stats.last_latency_ms !== null ? `${item.stats.last_latency_ms} ms` : '-' }}
          </div>
          <div v-if="item.stats.last_error" class="text-[11px] text-red-500 truncate" :title="item.stats.last_error">
            {{ item.stats.last_error }}
          </div>
        </div>
      </div>

      <!-- Edit Fields -->
      <div v-if="drafts[item.id]" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
        <div>
          <label class="block text-xs font-medium text-gray-600 mb-1">名称（日志凭证显示为「{{ drafts[item.id].name || item.id }}独立上游」）</label>
          <input
            v-model="drafts[item.id].name"
            type="text"
            class="w-full px-3 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div>
          <label class="block text-xs font-medium text-gray-600 mb-1">模型前缀</label>
          <input
            v-model="drafts[item.id].prefix"
            type="text"
            class="w-full px-3 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div>
          <label class="block text-xs font-medium text-gray-600 mb-1">最大并发数</label>
          <input
            v-model.number="drafts[item.id].max_concurrency"
            type="number"
            min="1"
            max="32"
            class="w-full px-3 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div class="flex items-end pb-2">
          <label class="inline-flex items-center gap-2 cursor-pointer select-none">
            <input v-model="drafts[item.id].enabled" type="checkbox" class="w-4 h-4 accent-brand-600 rounded" />
            <span class="text-sm font-medium text-gray-700">启用此上游</span>
          </label>
        </div>
        <div class="md:col-span-2">
          <label class="block text-xs font-medium text-gray-600 mb-1">Base URL</label>
          <input
            v-model="drafts[item.id].base_url"
            type="text"
            placeholder="https://example.com（无需带 /v1）"
            class="w-full px-3 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
          <p class="mt-1 text-xs text-gray-400">
            无需带末尾 <code class="font-mono">/v1</code> 或管理员 <code class="font-mono">/portal-&lt;令牌&gt;</code>（误带时保存会自动去掉并规范化）。
          </p>
        </div>
        <div class="md:col-span-2">
          <label class="block text-xs font-medium text-gray-600 mb-1">
            API Key
            <span v-if="item.api_key_masked" class="ml-1 text-gray-400">（当前 {{ item.api_key_masked }}，留空保留）</span>
          </label>
          <input
            v-model="drafts[item.id].api_key"
            type="password"
            placeholder="输入新密钥或留空"
            class="w-full px-3 py-2 rounded-xl border border-gray-200 text-sm focus:outline-none focus:ring-2 focus:ring-brand-500/20 focus:border-brand-500"
          />
        </div>
        <div class="md:col-span-4 pt-1">
          <label class="inline-flex items-center gap-2 cursor-pointer select-none">
            <input v-model="drafts[item.id].expose_native_wrappers" type="checkbox" class="w-4 h-4 accent-brand-600 rounded" />
            <span class="text-sm font-medium text-gray-700">展开上游自带的扛截断/续写模型（expose_native_wrappers）</span>
          </label>
          <p class="mt-1 text-xs text-gray-400">
            关闭时仅展示本反代合成的 <code class="font-mono">流式扛截断-{{ item.prefix }}…</code>（转发时会直接透传上游原生多轮处理）；开启后额外展开上游原生包装模型且避免二次加前缀。
          </p>
        </div>
      </div>

      <!-- Models -->
      <div class="pt-2">
        <div class="text-xs font-medium text-gray-500 mb-2 flex items-center gap-1.5">
          <Layers class="w-3.5 h-3.5 text-brand-600" />
          已暴露模型（{{ item.models.length }} 个基础模型，自动展开 抗截断- / 流式扛截断-）
        </div>
        <div v-if="item.models.length === 0" class="text-xs text-gray-400 py-2">
          暂无模型，点击右上角「拉取模型」
        </div>
        <div v-else class="flex flex-wrap gap-2">
          <span
            v-for="m in item.models"
            :key="m"
            class="px-2.5 py-1 rounded-lg bg-gray-50 border border-gray-200 text-xs font-mono text-gray-700"
          >
            {{ m }}
          </span>
        </div>
      </div>
    </div>
  </div>
</template>
