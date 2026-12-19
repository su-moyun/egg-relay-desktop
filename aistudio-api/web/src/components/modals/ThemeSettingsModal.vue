<script setup lang="ts">
import { ref } from 'vue'
import { Sun, Moon, RotateCcw, ImagePlus, Palette, Sparkles, X } from 'lucide-vue-next'
import Modal from '@/components/ui/Modal.vue'
import { useThemeStore, BRAND_PRESETS, type BgMode } from '@/stores/theme.ts'
import { useToastStore } from '@/stores/toast.ts'

defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
}>()

const theme = useThemeStore()
const toast = useToastStore()
const fileInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)

const bgTabs: { id: BgMode; label: string }[] = [
  { id: 'default', label: '默认干净' },
  { id: 'solid', label: '自定义纯色' },
  { id: 'gradient', label: '双色渐变' },
  { id: 'image', label: '背景图片' },
]

function compressImageToDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('读取图片失败'))
    reader.onload = () => {
      const img = new Image()
      img.onerror = () => reject(new Error('无法解析该图片格式'))
      img.onload = () => {
        const maxSide = 1600
        let w = img.naturalWidth || 1280
        let h = img.naturalHeight || 720
        if (w > maxSide || h > maxSide) {
          const scale = maxSide / Math.max(w, h)
          w = Math.round(w * scale)
          h = Math.round(h * scale)
        }
        const canvas = document.createElement('canvas')
        canvas.width = w
        canvas.height = h
        const ctx = canvas.getContext('2d')
        if (!ctx) {
          resolve(String(reader.result || ''))
          return
        }
        ctx.drawImage(img, 0, 0, w, h)
        try {
          resolve(canvas.toDataURL('image/jpeg', 0.84))
        } catch {
          resolve(String(reader.result || ''))
        }
      }
      img.src = String(reader.result || '')
    }
    reader.readAsDataURL(file)
  })
}

async function handleFileUpload(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  uploading.value = true
  try {
    const dataUrl = await compressImageToDataUrl(file)
    theme.state.bgMode = 'image'
    theme.state.bgImage = dataUrl
    toast.success('背景图片已应用并保存在本地浏览器')
  } catch (e: unknown) {
    toast.error(e instanceof Error ? e.message : '图片处理失败')
  } finally {
    uploading.value = false
    input.value = ''
  }
}

function triggerFilePick() {
  fileInput.value?.click()
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="外观、暗夜模式与自定义背景"
    size="lg"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-5">
      <!-- Light / Dark Toggle -->
      <div class="flex flex-wrap items-center justify-between gap-3 p-4 rounded-2xl bg-gray-50 border border-gray-200/80">
        <div>
          <div class="text-sm font-semibold text-gray-900">明暗外观模式</div>
          <div class="text-xs text-gray-500 mt-0.5">支持顶部栏一键切换白天 / 暗夜模式</div>
        </div>
        <div class="inline-flex p-1 rounded-xl bg-white border border-gray-200 gap-1">
          <button
            type="button"
            :class="[
              'inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-medium cursor-pointer transition-colors',
              theme.state.mode === 'light'
                ? 'bg-brand-600 text-white shadow-xs'
                : 'text-gray-600 hover:bg-gray-100',
            ]"
            @click="theme.setMode('light')"
          >
            <Sun class="w-3.5 h-3.5" />
            白天
          </button>
          <button
            type="button"
            :class="[
              'inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-medium cursor-pointer transition-colors',
              theme.state.mode === 'dark'
                ? 'bg-brand-600 text-white shadow-xs'
                : 'text-gray-600 hover:bg-gray-100',
            ]"
            @click="theme.setMode('dark')"
          >
            <Moon class="w-3.5 h-3.5" />
            暗夜
          </button>
        </div>
      </div>

      <!-- Brand Accent Color -->
      <div class="space-y-2.5">
        <div class="flex items-center justify-between">
          <label class="text-sm font-semibold text-gray-900 flex items-center gap-1.5">
            <Palette class="w-4 h-4 text-brand-600" />
            主题强调色
          </label>
          <span class="text-xs font-mono text-gray-500">{{ theme.state.brandColor }}</span>
        </div>
        <div class="flex flex-wrap items-center gap-2.5">
          <button
            v-for="p in BRAND_PRESETS"
            :key="p.hex"
            type="button"
            :title="p.name"
            :class="[
              'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border text-xs font-medium cursor-pointer transition-all',
              theme.state.brandColor.toLowerCase() === p.hex
                ? 'border-brand-500 ring-2 ring-brand-500/20 bg-brand-50 text-brand-700'
                : 'border-gray-200 bg-white text-gray-700 hover:bg-gray-50',
            ]"
            @click="theme.state.brandColor = p.hex"
          >
            <span class="w-3.5 h-3.5 rounded-full border border-black/10 shrink-0" :style="{ backgroundColor: p.hex }" />
            {{ p.name }}
          </button>
          <label class="inline-flex items-center gap-2 px-3 py-1.5 rounded-xl border border-gray-200 bg-white text-xs font-medium text-gray-700 cursor-pointer">
            <span>自由取色</span>
            <input
              v-model="theme.state.brandColor"
              type="color"
              class="w-6 h-5 p-0 border-0 bg-transparent cursor-pointer"
            />
          </label>
        </div>
      </div>

      <!-- Background Mode -->
      <div class="space-y-3">
        <label class="text-sm font-semibold text-gray-900 flex items-center gap-1.5">
          <Sparkles class="w-4 h-4 text-brand-600" />
          页面背景风格
        </label>
        <div class="flex flex-wrap gap-2">
          <button
            v-for="t in bgTabs"
            :key="t.id"
            type="button"
            :class="[
              'px-3.5 py-1.5 rounded-xl text-xs font-medium border cursor-pointer transition-colors',
              theme.state.bgMode === t.id
                ? 'bg-brand-600 text-white border-brand-600'
                : 'bg-white text-gray-700 border-gray-200 hover:bg-gray-50',
            ]"
            @click="theme.state.bgMode = t.id"
          >
            {{ t.label }}
          </button>
        </div>

        <!-- Solid -->
        <div v-if="theme.state.bgMode === 'solid'" class="flex flex-wrap items-center gap-3 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80">
          <label class="text-xs font-medium text-gray-700">背景主色</label>
          <input v-model="theme.state.bgColor" type="color" class="w-9 h-7 p-0 border border-gray-200 rounded cursor-pointer" />
          <input v-model="theme.state.bgColor" type="text" class="px-2.5 py-1 rounded-lg border border-gray-200 text-xs font-mono w-28" />
        </div>

        <!-- Gradient -->
        <div v-if="theme.state.bgMode === 'gradient'" class="grid grid-cols-1 sm:grid-cols-3 gap-3 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80">
          <div class="flex items-center gap-2">
            <label class="text-xs font-medium text-gray-700 shrink-0">起始色</label>
            <input v-model="theme.state.bgColor" type="color" class="w-8 h-7 p-0 border border-gray-200 rounded cursor-pointer" />
            <input v-model="theme.state.bgColor" type="text" class="px-2 py-1 rounded-lg border border-gray-200 text-xs font-mono w-22" />
          </div>
          <div class="flex items-center gap-2">
            <label class="text-xs font-medium text-gray-700 shrink-0">终止色</label>
            <input v-model="theme.state.bgGradientEnd" type="color" class="w-8 h-7 p-0 border border-gray-200 rounded cursor-pointer" />
            <input v-model="theme.state.bgGradientEnd" type="text" class="px-2 py-1 rounded-lg border border-gray-200 text-xs font-mono w-22" />
          </div>
          <div class="flex items-center gap-2">
            <label class="text-xs font-medium text-gray-700 shrink-0">角度 {{ theme.state.bgGradientAngle }}°</label>
            <input v-model.number="theme.state.bgGradientAngle" type="range" min="0" max="360" class="flex-1 accent-brand-600" />
          </div>
        </div>

        <!-- Image -->
        <div v-if="theme.state.bgMode === 'image'" class="space-y-3 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80">
          <div class="flex flex-wrap items-center gap-2">
            <input
              v-model="theme.state.bgImage"
              type="text"
              placeholder="粘贴背景图 URL（https://...）或点击右侧上传本地图片"
              class="flex-1 min-w-[200px] px-3 py-1.5 rounded-xl border border-gray-200 text-xs"
            />
            <input
              ref="fileInput"
              type="file"
              accept="image/*"
              class="hidden"
              @change="handleFileUpload"
            />
            <button
              type="button"
              :disabled="uploading"
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-white border border-gray-200 text-xs font-medium text-gray-700 hover:bg-gray-100 cursor-pointer"
              @click="triggerFilePick"
            >
              <ImagePlus class="w-3.5 h-3.5 text-brand-600" />
              {{ uploading ? '处理中...' : '上传本地图' }}
            </button>
            <button
              v-if="theme.state.bgImage"
              type="button"
              class="p-1.5 rounded-xl border border-gray-200 bg-white text-gray-500 hover:text-red-600 cursor-pointer"
              title="清除背景图片"
              @click="theme.state.bgImage = ''"
            >
              <X class="w-3.5 h-3.5" />
            </button>
          </div>
          <div class="flex items-center gap-3">
            <span class="text-xs font-medium text-gray-700 w-24 shrink-0">遮罩浓度 {{ Math.round(theme.state.bgOverlay * 100) }}%</span>
            <input v-model.number="theme.state.bgOverlay" type="range" min="0" max="0.85" step="0.05" class="flex-1 accent-brand-600" />
          </div>
        </div>

        <!-- Card Glass & Custom Text -->
        <div v-if="theme.state.bgMode !== 'default'" class="grid grid-cols-1 sm:grid-cols-2 gap-3 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80">
          <div class="flex items-center gap-3">
            <span class="text-xs font-medium text-gray-700 w-24 shrink-0">卡片不透明 {{ Math.round(theme.state.cardOpacity * 100) }}%</span>
            <input v-model.number="theme.state.cardOpacity" type="range" min="0.4" max="1" step="0.02" class="flex-1 accent-brand-600" />
          </div>
          <div class="flex items-center gap-3">
            <span class="text-xs font-medium text-gray-700 w-24 shrink-0">毛玻璃模糊 {{ theme.state.cardBlur }}px</span>
            <input v-model.number="theme.state.cardBlur" type="range" min="0" max="24" step="1" class="flex-1 accent-brand-600" />
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-3 p-3 rounded-xl bg-gray-50 border border-gray-200/80">
          <div class="flex items-center gap-2">
            <label class="text-xs font-medium text-gray-700">自定义主文字颜色（可选）</label>
            <input
              :value="theme.state.textColor || (theme.state.mode === 'dark' ? '#f1f5f9' : '#111827')"
              type="color"
              class="w-7 h-6 p-0 border border-gray-200 rounded cursor-pointer"
              @input="theme.state.textColor = ($event.target as HTMLInputElement).value"
            />
            <button
              v-if="theme.state.textColor"
              type="button"
              class="text-xs text-brand-600 hover:underline cursor-pointer"
              @click="theme.state.textColor = ''"
            >
              跟随明暗自动
            </button>
          </div>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-gray-200 bg-white text-xs font-medium text-gray-700 hover:bg-gray-100 cursor-pointer"
            @click="theme.resetAll()"
          >
            <RotateCcw class="w-3.5 h-3.5" />
            恢复默认外观
          </button>
        </div>
      </div>
    </div>

    <template #footer>
      <button
        type="button"
        class="px-4 py-2 rounded-xl bg-brand-600 text-white text-xs font-medium hover:bg-brand-700 cursor-pointer"
        @click="emit('update:modelValue', false)"
      >
        完成
      </button>
    </template>
  </Modal>
</template>
