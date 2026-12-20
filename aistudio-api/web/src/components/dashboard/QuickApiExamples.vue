<script setup lang="ts">
import { computed } from 'vue'
import { Code2, Terminal, Copy, Check, Info } from 'lucide-vue-next'
import { useClipboard } from '@/composables/useClipboard.ts'

const { copied, copy } = useClipboard()

const isEmbedded = computed(() => {
  if (typeof window === 'undefined') return false
  try {
    if (window.self !== window.top) return true
  } catch {
    return true
  }
  return window.location.pathname.startsWith('/upstream')
})

const baseUrl = computed(() => {
  if (typeof window === 'undefined') return 'http://localhost:8080'
  if (isEmbedded.value) {
    // 内嵌在 Egg Relay 控制台时 window.location.origin 是网关端口 (:3001)，
    // 下方示例仅适用于直连底层 aistudio-api，因此指向其默认端口 :8080。
    const host = window.location.hostname || '<主机>'
    return `http://${host}:8080`
  }
  return window.location.origin || 'http://localhost:8080'
})

const apiKeyPlaceholder = computed(() => '<你的 aistudio-api API Key>')

const codeSnippets = computed(() => [
  {
    title: 'cURL (标准 HTTP)',
    lang: 'bash',
    code: `curl ${baseUrl.value}/v1beta/models/gemini-3.8-flash:generateContent \\
  -H "x-goog-api-key: ${apiKeyPlaceholder.value}" \\
  -H "Content-Type: application/json" \\
  -d '{"contents": [{"role": "user", "parts": [{"text": "Hello"}]}]}'`,
  },
  {
    title: 'Python (Google GenAI SDK)',
    lang: 'python',
    code: `from google import genai

client = genai.Client(
    api_key="${apiKeyPlaceholder.value}",
    http_options={
        "api_version": "v1beta",
        "base_url": "${baseUrl.value}",
    },
)

response = client.models.generate_content(
    model="gemini-3.8-flash",
    contents="Hello"
)
print(response.text)`,
  },
])

function handleCopy(code: string, index: number) {
  void copy(code, index, '已复制调用示例到剪贴板')
}
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl p-6 shadow-xs space-y-4">
    <div class="flex items-center gap-2 border-b border-gray-100 pb-3">
      <Code2 class="w-4 h-4 text-brand-600" />
      <h3 class="font-semibold text-gray-900 text-sm">
        快速调用示例
      </h3>
    </div>

    <div
      v-if="isEmbedded"
      class="flex items-start gap-2.5 rounded-xl border border-amber-200/80 bg-amber-50/80 px-3.5 py-3 text-xs leading-relaxed text-amber-900"
    >
      <Info class="w-4 h-4 text-amber-600 shrink-0 mt-0.5" />
      <div>
        若通过 Egg Relay 网关统一接入（推荐，带配额与防 524），请使用网关
        <code class="px-1 py-0.5 rounded bg-amber-100/80 font-mono text-[11px]">http://&lt;主机&gt;:3001/v1</code>
        与
        <code class="px-1 py-0.5 rounded bg-amber-100/80 font-mono text-[11px]">/admin → 密钥与配额</code>
        的
        <code class="px-1 py-0.5 rounded bg-amber-100/80 font-mono text-[11px]">sk-...</code>
        密钥；下方示例仅适用于直连底层
        <code class="px-1 py-0.5 rounded bg-amber-100/80 font-mono text-[11px]">aistudio-api</code>
        端口。
      </div>
    </div>

    <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <div
        v-for="(snippet, idx) in codeSnippets"
        :key="idx"
        class="bg-gray-900 text-gray-100 rounded-xl p-4 flex flex-col justify-between overflow-hidden shadow-xs"
      >
        <div class="flex items-center justify-between pb-2 border-b border-gray-800 text-xs font-medium text-gray-400">
          <div class="flex items-center gap-1.5">
            <Terminal class="w-3.5 h-3.5 text-brand-400" />
            <span>{{ snippet.title }}</span>
          </div>
          <button
            type="button"
            class="flex items-center gap-1 text-[11px] text-gray-400 hover:text-white px-2 py-0.5 rounded bg-gray-800 hover:bg-gray-700 transition-colors cursor-pointer"
            @click="handleCopy(snippet.code, idx)"
          >
            <Check
              v-if="copied === idx"
              class="w-3 h-3 text-emerald-400"
            />
            <Copy
              v-else
              class="w-3 h-3"
            />
            <span>{{ copied === idx ? '已复制' : '复制' }}</span>
          </button>
        </div>

        <pre class="mt-3 text-xs font-mono overflow-x-auto text-gray-200 leading-relaxed"><code>{{ snippet.code }}</code></pre>
      </div>
    </div>
  </div>
</template>
