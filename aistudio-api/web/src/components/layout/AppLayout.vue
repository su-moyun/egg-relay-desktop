<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Sidebar from './Sidebar.vue'
import Topbar from './Topbar.vue'
import TokenSettingsModal from '@/components/modals/TokenSettingsModal.vue'
import ThemeSettingsModal from '@/components/modals/ThemeSettingsModal.vue'
import ToastContainer from '@/components/ui/ToastContainer.vue'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import { isEmbeddedMode } from '@/utils/basePath.ts'

const route = useRoute()
const router = useRouter()
const accountsStore = useAccountsStore()
const systemStore = useSystemStore()
const toast = useToastStore()

const sidebarOpen = ref(false)
const tokenModalOpen = ref(false)
const themeModalOpen = ref(false)
const refreshing = ref(false)
const embedded = ref(isEmbeddedMode())

function handleParentMessage(ev: MessageEvent) {
  if (ev.origin && ev.origin !== window.location.origin) return
  const data = ev.data
  if (data && typeof data === 'object' && data.type === 'egg-nav' && typeof data.path === 'string') {
    if (route.path !== data.path) {
      void router.push(data.path)
    }
  }
}

onMounted(() => {
  embedded.value = isEmbeddedMode()
  window.addEventListener('message', handleParentMessage)
})

onUnmounted(() => {
  window.removeEventListener('message', handleParentMessage)
})

const currentTitle = computed(() => {
  const t = route.meta.title
  return typeof t === 'string' ? t.replace(' - AI Studio Proxy', '') : 'AI Studio Proxy'
})

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await Promise.allSettled([
      accountsStore.fetchAll(),
      systemStore.fetchStats(),
      systemStore.fetchRotation(),
      systemStore.checkHealth(),
    ])
    toast.success('数据已刷新')
  } finally {
    refreshing.value = false
  }
}
</script>

<template>
  <div class="min-h-screen bg-gray-50 flex">
    <ToastContainer />

    <!-- Sidebar -->
    <Sidebar
      v-if="!embedded"
      :open="sidebarOpen"
      @update:open="sidebarOpen = $event"
      @open-token-modal="tokenModalOpen = true"
    />

    <!-- Main Content Area -->
    <div :class="['flex-1 flex flex-col min-w-0', embedded ? '' : 'lg:pl-64']">
      <Topbar
        :title="currentTitle"
        :refreshing="refreshing"
        :embedded="embedded"
        @toggle-sidebar="sidebarOpen = !sidebarOpen"
        @open-token-modal="tokenModalOpen = true"
        @open-theme-modal="themeModalOpen = true"
        @refresh="handleRefresh"
      />

      <main class="flex-1 p-4 sm:p-6 lg:p-8 max-w-7xl w-full mx-auto">
        <slot />
      </main>
    </div>

    <!-- Global Token Settings Modal -->
    <TokenSettingsModal v-model="tokenModalOpen" />
    <ThemeSettingsModal v-model="themeModalOpen" />
  </div>
</template>
