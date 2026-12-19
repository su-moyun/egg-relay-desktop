import { reactive, watch } from 'vue'
import { defineStore } from 'pinia'

export type ThemeMode = 'light' | 'dark'
export type BgMode = 'default' | 'solid' | 'gradient' | 'image'

export interface ThemeSettings {
  mode: ThemeMode
  brandColor: string
  bgMode: BgMode
  bgColor: string
  bgGradientEnd: string
  bgGradientAngle: number
  bgImage: string
  bgOverlay: number
  cardOpacity: number
  cardBlur: number
  textColor: string
}

const STORAGE_KEY = 'egg_aistudio_appearance_v1'
const SHARED_CHANNEL = 'egg-relay-theme'

export const BRAND_PRESETS = [
  { name: '翡翠绿', hex: '#10a37f' },
  { name: '经典蓝', hex: '#2563eb' },
  { name: '极光紫', hex: '#7c3aed' },
  { name: '珊瑚橙', hex: '#ea580c' },
  { name: '玫瑰红', hex: '#e11d48' },
  { name: '青黛蓝', hex: '#0891b2' },
]

export function defaultThemeSettings(mode: ThemeMode = 'light'): ThemeSettings {
  return {
    mode,
    brandColor: '#10a37f',
    bgMode: 'default',
    bgColor: mode === 'dark' ? '#0b1220' : '#f4f6fb',
    bgGradientEnd: mode === 'dark' ? '#1e1b4b' : '#e0f2fe',
    bgGradientAngle: 135,
    bgImage: '',
    bgOverlay: 0.28,
    cardOpacity: 0.88,
    cardBlur: 12,
    textColor: '',
  }
}

function clamp(v: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, v))
}

function normalizeHex(hex: string, fallback: string): string {
  const clean = String(hex || '').trim()
  if (/^#[0-9a-fA-F]{6}$/.test(clean)) return clean.toLowerCase()
  if (/^#[0-9a-fA-F]{3}$/.test(clean)) {
    return (
      '#' +
      clean[1] + clean[1] +
      clean[2] + clean[2] +
      clean[3] + clean[3]
    ).toLowerCase()
  }
  return fallback
}

function hexToRgb(hex: string): [number, number, number] {
  const norm = normalizeHex(hex, '#10a37f')
  return [
    parseInt(norm.slice(1, 3), 16),
    parseInt(norm.slice(3, 5), 16),
    parseInt(norm.slice(5, 7), 16),
  ]
}

function mixHex(a: string, b: string, ratio: number): string {
  const [r1, g1, b1] = hexToRgb(a)
  const [r2, g2, b2] = hexToRgb(b)
  const t = clamp(ratio, 0, 1)
  const r = Math.round(r1 + (r2 - r1) * t)
  const g = Math.round(g1 + (g2 - g1) * t)
  const bl = Math.round(b1 + (b2 - b1) * t)
  return '#' + [r, g, bl].map((n) => n.toString(16).padStart(2, '0')).join('')
}

function themeSignature(s: ThemeSettings): string {
  return JSON.stringify([
    s.mode,
    normalizeHex(s.brandColor, '#10a37f'),
    s.bgMode,
    s.bgColor,
    s.bgGradientEnd,
    Number(s.bgGradientAngle) || 135,
    s.bgImage,
    Number(s.bgOverlay) || 0,
    Number(s.cardOpacity) || 0.88,
    Number(s.cardBlur) || 0,
    s.textColor.trim().toLowerCase(),
  ])
}

let lastDomSig = ''

function applyPaletteToDom(settings: ThemeSettings) {
  if (typeof document === 'undefined') return
  const sig = themeSignature(settings)
  if (sig === lastDomSig) return
  lastDomSig = sig

  const root = document.documentElement
  const isDark = settings.mode === 'dark'

  root.classList.toggle('dark', isDark)
  root.setAttribute('data-theme', settings.mode)

  const brand = normalizeHex(settings.brandColor, '#10a37f')
  const shades: Record<string, string> = {
    '--color-brand': brand,
    '--color-brand-50': isDark ? mixHex(brand, '#090d16', 0.84) : mixHex(brand, '#ffffff', 0.92),
    '--color-brand-100': isDark ? mixHex(brand, '#090d16', 0.72) : mixHex(brand, '#ffffff', 0.82),
    '--color-brand-200': isDark ? mixHex(brand, '#090d16', 0.55) : mixHex(brand, '#ffffff', 0.65),
    '--color-brand-300': mixHex(brand, '#ffffff', 0.42),
    '--color-brand-400': mixHex(brand, '#ffffff', 0.2),
    '--color-brand-500': brand,
    '--color-brand-600': mixHex(brand, '#000000', 0.14),
    '--color-brand-700': mixHex(brand, '#000000', 0.28),
    '--color-brand-800': mixHex(brand, '#000000', 0.42),
    '--color-brand-900': mixHex(brand, '#000000', 0.56),
  }
  for (const [k, v] of Object.entries(shades)) {
    root.style.setProperty(k, v)
  }

  let bgLayer = 'none'
  let hasCustomBg = false
  if (settings.bgMode === 'solid') {
    bgLayer = normalizeHex(settings.bgColor, isDark ? '#0b1220' : '#f4f6fb')
    hasCustomBg = true
  } else if (settings.bgMode === 'gradient') {
    const c1 = normalizeHex(settings.bgColor, isDark ? '#0b1220' : '#f4f6fb')
    const c2 = normalizeHex(settings.bgGradientEnd, isDark ? '#1e1b4b' : '#e0f2fe')
    const angle = Number.isFinite(settings.bgGradientAngle) ? settings.bgGradientAngle : 135
    bgLayer = `linear-gradient(${angle}deg, ${c1} 0%, ${c2} 100%)`
    hasCustomBg = true
  } else if (settings.bgMode === 'image' && settings.bgImage.trim()) {
    const safeUrl = settings.bgImage.trim().replace(/"/g, '%22').replace(/\)/g, '%29')
    bgLayer = `url("${safeUrl}")`
    hasCustomBg = true
  }

  root.classList.toggle('has-custom-bg', hasCustomBg)
  root.style.setProperty('--ui-bg-layer', bgLayer)
  root.style.setProperty(
    '--ui-bg-size',
    settings.bgMode === 'image' && hasCustomBg ? 'cover' : 'auto',
  )
  const overlayAlpha =
    settings.bgMode === 'image' && hasCustomBg ? clamp(Number(settings.bgOverlay) || 0, 0, 0.9) : 0
  const overlayBase = isDark ? '7, 11, 20' : '255, 255, 255'
  root.style.setProperty('--ui-overlay-color', `rgba(${overlayBase}, ${overlayAlpha})`)

  const cardAlpha = hasCustomBg ? clamp(Number(settings.cardOpacity) || 0.88, 0.35, 1) : 1
  const cardBlur = hasCustomBg ? clamp(Number(settings.cardBlur) || 0, 0, 28) : 0
  root.style.setProperty('--ui-surface-rgb', isDark ? '17, 24, 39' : '255, 255, 255')
  root.style.setProperty('--ui-subtle-rgb', isDark ? '30, 41, 59' : '249, 250, 251')
  root.style.setProperty('--ui-card-alpha', String(cardAlpha))
  root.style.setProperty('--ui-subtle-alpha', String(Math.min(1, cardAlpha + 0.04)))
  root.style.setProperty('--ui-card-blur', `${cardBlur}px`)

  const cleanText = settings.textColor.trim()
  if (/^#[0-9a-fA-F]{3,6}$/.test(cleanText)) {
    root.style.setProperty('--ui-custom-text', normalizeHex(cleanText, isDark ? '#f1f5f9' : '#111827'))
    root.classList.add('has-custom-text')
  } else {
    root.style.removeProperty('--ui-custom-text')
    root.classList.remove('has-custom-text')
  }
}

export const useThemeStore = defineStore('theme', () => {
  const state = reactive<ThemeSettings>(defaultThemeSettings('light'))
  let initialized = false
  let syncingExternal = false
  let lastExternalSig = ''
  let lastPostedSig = ''

  function loadSaved(): Partial<ThemeSettings> | null {
    try {
      const raw = localStorage.getItem(STORAGE_KEY)
      if (!raw) return null
      const parsed = JSON.parse(raw)
      return parsed && typeof parsed === 'object' ? (parsed as Partial<ThemeSettings>) : null
    } catch {
      return null
    }
  }

  function persist() {
    if (syncingExternal) return
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ ...state }))
    } catch {
      // ignore storage quota errors
    }
  }

  function assignSettings(patch: Partial<ThemeSettings>) {
    if (patch.mode === 'light' || patch.mode === 'dark') state.mode = patch.mode
    if (typeof patch.brandColor === 'string') state.brandColor = patch.brandColor
    if (
      patch.bgMode === 'default' ||
      patch.bgMode === 'solid' ||
      patch.bgMode === 'gradient' ||
      patch.bgMode === 'image'
    ) {
      state.bgMode = patch.bgMode
    }
    if (typeof patch.bgColor === 'string') state.bgColor = patch.bgColor
    if (typeof patch.bgGradientEnd === 'string') state.bgGradientEnd = patch.bgGradientEnd
    if (typeof patch.bgGradientAngle === 'number') state.bgGradientAngle = patch.bgGradientAngle
    if (typeof patch.bgImage === 'string') state.bgImage = patch.bgImage
    if (typeof patch.bgOverlay === 'number') state.bgOverlay = patch.bgOverlay
    if (typeof patch.cardOpacity === 'number') state.cardOpacity = patch.cardOpacity
    if (typeof patch.cardBlur === 'number') state.cardBlur = patch.cardBlur
    if (typeof patch.textColor === 'string') state.textColor = patch.textColor
  }

  function init() {
    if (initialized) {
      applyPaletteToDom(state)
      return
    }
    initialized = true
    const saved = loadSaved()
    if (saved) {
      assignSettings(saved)
    } else if (
      typeof window !== 'undefined' &&
      window.matchMedia?.('(prefers-color-scheme: dark)').matches
    ) {
      state.mode = 'dark'
    }
    applyPaletteToDom(state)

    if (typeof window !== 'undefined') {
      window.addEventListener('message', (ev: MessageEvent) => {
        if (ev.source === window) return
        if (ev.origin && ev.origin !== window.location.origin) return
        const data = ev.data
        if (data && typeof data === 'object' && data.type === SHARED_CHANNEL && data.theme) {
          syncingExternal = true
          try {
            assignSettings(data.theme as Partial<ThemeSettings>)
            const nextSig = themeSignature(state)
            lastExternalSig = nextSig
            applyPaletteToDom(state)
          } finally {
            syncingExternal = false
          }
        }
      })
    }
  }

  watch(
    () => ({ ...state }),
    () => {
      applyPaletteToDom(state)
      if (syncingExternal) return
      const curSig = themeSignature(state)
      persist()
      if (curSig === lastExternalSig || curSig === lastPostedSig) return
      if (typeof window !== 'undefined' && window.parent && window.parent !== window) {
        try {
          lastPostedSig = curSig
          window.parent.postMessage({ type: SHARED_CHANNEL, theme: { ...state } }, window.location.origin)
        } catch {
          // ignore cross-origin restrictions
        }
      }
    },
    { deep: true, flush: 'sync' },
  )

  function toggleMode() {
    const next: ThemeMode = state.mode === 'dark' ? 'light' : 'dark'
    state.mode = next
    applyPaletteToDom(state)
    persist()
  }

  function setMode(mode: ThemeMode) {
    state.mode = mode
    applyPaletteToDom(state)
    persist()
  }

  function resetAll() {
    const fresh = defaultThemeSettings(state.mode)
    assignSettings(fresh)
    applyPaletteToDom(state)
    persist()
  }

  return {
    state,
    init,
    toggleMode,
    setMode,
    assignSettings,
    resetAll,
  }
})
