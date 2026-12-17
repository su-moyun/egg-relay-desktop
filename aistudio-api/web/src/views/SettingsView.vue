<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import type { SystemConfig } from '@/types/system.ts'
import ApiKeyManagerCard from '@/components/settings/ApiKeyManagerCard.vue'
import LogConfigCard from '@/components/settings/LogConfigCard.vue'
import VisualConfigEditor from '@/components/config/VisualConfigEditor.vue'
import {
  Server,
  CheckCircle2,
  AlertCircle,
  Cpu,
  Globe,
  Lock,
} from 'lucide-vue-next'
import ModelFilterCard from '@/components/settings/ModelFilterCard.vue'
import AccountAclCard from '@/components/settings/AccountAclCard.vue'
import ThinkingCard from '@/components/settings/ThinkingCard.vue'
import SearchCard from '@/components/settings/SearchCard.vue'

const toast = useToastStore()

const config = ref<SystemConfig | null>(null)
const loading = ref(false)

async function loadConfig() {
  loading.value = true
  try {
    config.value = await systemApi.getConfig()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '获取系统配置失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void loadConfig()
})
</script>

<template>
  <div class="space-y-5">
    <!-- 运行状态概览 -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
      <div class="bg-white border border-gray-200/80 rounded-2xl px-4 py-3 shadow-xs">
        <div class="flex items-center gap-2 text-xs font-semibold text-gray-500 uppercase tracking-wider mb-1.5">
          <Server class="w-4 h-4 text-blue-600" />
          <span>服务端口</span>
        </div>
        <div class="text-base font-bold text-gray-900 font-mono">
          :{{ config?.port || 8080 }}
        </div>
        <div
          class="text-[11px] mt-1"
          :class="config?.signer_ready ? 'text-emerald-600' : 'text-amber-600'"
        >
          WAA 本地 IPC: {{ config?.signer_ready ? '已就绪' : '未编译' }}
        </div>
      </div>

      <div class="bg-white border border-gray-200/80 rounded-2xl px-4 py-3 shadow-xs">
        <div class="flex items-center gap-2 text-xs font-semibold text-gray-500 uppercase tracking-wider mb-1.5">
          <Cpu class="w-4 h-4 text-emerald-600" />
          <span>日志输出模式</span>
        </div>
        <div class="text-base font-bold text-gray-900 font-mono">
          {{ config?.log_level || 'INFO' }}
        </div>
        <div class="text-[11px] text-gray-400 mt-1">
          报文持久化: {{ config?.dump_to_file ? '已启用' : '未启用' }}
        </div>
      </div>

      <div class="bg-white border border-gray-200/80 rounded-2xl px-4 py-3 shadow-xs">
        <div class="flex items-center gap-2 text-xs font-semibold text-gray-500 uppercase tracking-wider mb-1.5">
          <Globe class="w-4 h-4 text-amber-600" />
          <span>网络代理状态</span>
        </div>
        <div class="text-base font-bold text-gray-900">
          <span
            v-if="config?.proxy_configured"
            class="text-emerald-600 flex items-center gap-1"
          >
            <CheckCircle2 class="w-4 h-4" /> 已配置代理
          </span>
          <span
            v-else
            class="text-gray-400 text-sm"
          >直连 (未配代理)</span>
        </div>
        <div class="text-[11px] text-gray-400 mt-1">
          支持 HTTP / SOCKS5 出口代理
        </div>
      </div>

      <div class="bg-white border border-gray-200/80 rounded-2xl px-4 py-3 shadow-xs">
        <div class="flex items-center gap-2 text-xs font-semibold text-gray-500 uppercase tracking-wider mb-1.5">
          <Lock class="w-4 h-4 text-rose-600" />
          <span>控制台鉴权状态</span>
        </div>
        <div class="text-base font-bold">
          <span
            v-if="config?.auth_enabled"
            class="text-emerald-600 flex items-center gap-1"
          >
            <CheckCircle2 class="w-4 h-4" /> 鉴权已启用
          </span>
          <span
            v-else
            class="text-amber-600 flex items-center gap-1"
          >
            <AlertCircle class="w-4 h-4" /> 免密开放模式
          </span>
        </div>
        <div class="text-[11px] text-gray-400 mt-1">
          {{ config?.auth_enabled ? '已受 AISTUDIO_WEB_PASSWORD 保护' : '未配置 AISTUDIO_WEB_PASSWORD' }}
        </div>
      </div>
    </div>

    <!-- 控制台处于免密模式时的提醒 -->
    <div
      v-if="config && !config.auth_enabled"
      class="px-4 py-3 bg-amber-50/70 border border-amber-200/80 rounded-xl flex items-center justify-between gap-3 text-xs text-amber-900"
    >
      <div class="flex items-center gap-2">
        <AlertCircle class="w-4 h-4 text-amber-600 shrink-0" />
        <span>控制台当前处于免密访问模式。公网部署建议配置环境变量 <code>AISTUDIO_WEB_PASSWORD</code> 启用鉴权。</span>
      </div>
    </div>

    <!-- 高频入口：客户端 API 密钥（置顶，便于随时创建 / 复制） -->
    <ApiKeyManagerCard />

    <!-- 常用配置：左右两列独立堆叠，展开一侧不会把另一侧撑高 -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-5 items-start">
      <div class="space-y-5 min-w-0">
        <SearchCard />
        <ThinkingCard />
        <LogConfigCard
          v-if="config"
          :initial-config="config"
          @saved="loadConfig"
        />
      </div>
      <div class="space-y-5 min-w-0">
        <ModelFilterCard />
        <AccountAclCard />
      </div>
    </div>

    <!-- 高级：调度、额度与模型规则 YAML（整宽置底） -->
    <VisualConfigEditor
      v-if="config"
      :initial-yaml="config.yaml_content"
      @saved="loadConfig"
    />
  </div>
</template>
