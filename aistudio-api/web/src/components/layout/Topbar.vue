<script setup lang="ts">
import { computed } from 'vue'
import { Menu, Key, RefreshCw, ShieldAlert, ShieldCheck, Sun, Moon, Palette } from 'lucide-vue-next'
import { useAuthStore } from '@/stores/auth.ts'
import { useThemeStore } from '@/stores/theme.ts'

const props = defineProps<{
  title: string
  refreshing?: boolean
  embedded?: boolean
}>()

const emit = defineEmits<{
  toggleSidebar: []
  openTokenModal: []
  openThemeModal: []
  refresh: []
}>()

const authStore = useAuthStore()
const theme = useThemeStore()

// 内嵌在 Egg Relay 控制台（/admin）时由外层统一同步主题，隐藏重复的主题/外观入口；
// 独立访问 :8080 时保持原样显示。
const hideThemeControls = computed(() => {
  if (props.embedded) return true
  if (typeof window === 'undefined') return false
  try {
    if (window.self !== window.top) return true
  } catch {
    return true
  }
  return window.location.pathname.startsWith('/upstream')
})
</script>

<template>
  <header class="h-16 bg-white border-b border-gray-200/80 px-4 sm:px-6 flex items-center justify-between sticky top-0 z-30">
    <div class="flex items-center gap-3">
      <button
        v-if="!embedded"
        type="button"
        class="lg:hidden p-2 rounded-xl text-gray-600 hover:bg-gray-100 transition-colors cursor-pointer"
        @click="emit('toggleSidebar')"
      >
        <Menu class="w-5 h-5" />
      </button>
      <h1 class="text-base sm:text-lg font-bold text-gray-900 tracking-tight">
        {{ title }}
      </h1>
    </div>

    <div class="flex items-center gap-2 sm:gap-3">
      <!-- Auth State Badge -->
      <div
        v-if="!authStore.authEnabled"
        class="hidden md:flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-amber-50 border border-amber-200/70 text-[11px] font-medium text-amber-800"
        title="服务端未设置 AISTUDIO_WEB_PASSWORD，当前处于免密公开访问模式"
      >
        <ShieldAlert class="w-3.5 h-3.5 text-amber-600 shrink-0" />
        <span>免密模式</span>
      </div>
      <div
        v-else
        class="hidden md:flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-emerald-50 border border-emerald-200/70 text-[11px] font-medium text-emerald-800"
        title="服务端已启用 AISTUDIO_WEB_PASSWORD 控制台鉴权"
      >
        <ShieldCheck class="w-3.5 h-3.5 text-emerald-600 shrink-0" />
        <span>鉴权已启用</span>
      </div>

      <button
        v-if="!hideThemeControls"
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-medium text-gray-700 bg-gray-100 hover:bg-gray-200/80 rounded-xl transition-colors cursor-pointer"
        :title="theme.state.mode === 'dark' ? '一键切换白天模式' : '一键切换暗夜模式'"
        @click="theme.toggleMode()"
      >
        <Sun v-if="theme.state.mode === 'dark'" class="w-3.5 h-3.5 text-amber-400" />
        <Moon v-else class="w-3.5 h-3.5 text-gray-600" />
        <span class="hidden sm:inline">{{ theme.state.mode === 'dark' ? '白天' : '暗夜' }}</span>
      </button>

      <button
        v-if="!hideThemeControls"
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-medium text-gray-700 bg-gray-100 hover:bg-gray-200/80 rounded-xl transition-colors cursor-pointer"
        title="自定义背景图片、主题颜色与毛玻璃效果"
        @click="emit('openThemeModal')"
      >
        <Palette class="w-3.5 h-3.5 text-brand-600" />
        <span class="hidden sm:inline">外观</span>
      </button>

      <button
        type="button"
        :disabled="refreshing"
        class="p-2 text-gray-500 hover:text-gray-800 hover:bg-gray-100 rounded-xl transition-colors cursor-pointer disabled:opacity-50"
        title="刷新数据"
        @click="emit('refresh')"
      >
        <RefreshCw
          class="w-4 h-4 transition-transform"
          :class="{ 'animate-spin text-brand-600': refreshing }"
        />
      </button>

      <button
        v-if="authStore.authEnabled"
        type="button"
        class="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-gray-700 bg-gray-100 hover:bg-gray-200/80 rounded-xl transition-colors cursor-pointer"
        @click="emit('openTokenModal')"
      >
        <Key class="w-3.5 h-3.5 text-gray-500" />
        <span class="hidden sm:inline">密码设置</span>
        <span class="sm:hidden">密码</span>
      </button>
    </div>
  </header>
</template>
