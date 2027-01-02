import type { AccountRotationStats } from './rotation.ts'

export interface Account {
  id: string
  name: string
  email: string | null
  created_at: string
  last_used?: string | null
  auth_user: string
  cookie_id?: string | null
  tier?: string
  enabled: boolean
  group: string
  notes?: string
  /** 单账号并发覆盖：null=跟随总并发自动分配/全局默认，0=单独不限，>=1=单独固定并发 */
  max_concurrency?: number | null
  /** 后端计算后的实际生效并发上限（0 表示不限制） */
  effective_max_concurrency?: number
  /** 并发来源：manual=单独设置，auto=总并发自动均分，default=全局默认兜底，disabled=已停用 */
  concurrency_source?: 'manual' | 'auto' | 'default' | 'disabled' | string
  /** 调度用途范围：both=通用（本地+中转），local=仅本地直连，relay=仅中转站 */
  route_scope?: 'both' | 'local' | 'relay'
  /** 单账号按模型覆写的调度用途范围（模型基础名 -> both/local/relay） */
  model_route_scopes?: Record<string, 'both' | 'local' | 'relay'>
}

export type AccountWithStats = Omit<Account, 'last_used' | 'auth_user' | 'email'> &
  Partial<AccountRotationStats> & {
    auth_user: string
    email: string | null
    last_used?: string | null
  }

export interface AccountPreset {
  id: string
  name: string
  description?: string
  action: 'snapshot' | 'enable_all' | 'disable_all' | 'filter_tier' | 'filter_group' | string
  account_ids: string[]
  target_tiers: string[]
  target_groups: string[]
  is_system: boolean
  created_at?: string
  updated_at?: string
}

export interface CreatePresetRequest {
  name: string
  description?: string
  action?: string
  account_ids?: string[]
  target_tiers?: string[]
  target_groups?: string[]
}

export interface SnapshotPresetRequest {
  name: string
  description?: string
}

export interface ApplyPresetResponse {
  ok: boolean
  preset_id: string
  preset_name: string
  enabled_count: number
  disabled_count: number
  enabled_account_ids: string[]
  disabled_account_ids: string[]
}

export interface ImportCookiesRequest {
  cookies: string
  name?: string
  email?: string
  account_id?: string
  auth_user?: string
  tier?: string
}

export interface ImportCookiesResponse {
  account_id: string
  name: string
  cookie_count: number
  auth_user: string
  tier?: string
  tier_probed?: boolean
  warning?: string | null
}

export interface ProbeAndImportRequest {
  cookies: string
  name_prefix?: string
}

export interface ProbeAndImportResponse {
  imported_count: number
  accounts: Account[]
}

export interface BundleAccountItem {
  id?: string
  name?: string
  email?: string
  cookies: string
  auth_user?: string
  tier?: string
}

export interface ImportBundleRequest {
  file_path?: string
  content?: string
  accounts?: BundleAccountItem[]
}

export interface ImportBundleResponse {
  imported_count: number
  accounts: Account[]
}

/** 内置浏览器自动登录/保活模块的账号导入结果条目 */
export interface EmbeddedBrowserImportedAccount {
  id?: string
  name?: string
  email?: string | null
  tier?: string
  auth_user?: string
}

/** GET /api/accounts/embedded-browser/status 返回的状态快照 */
export interface EmbeddedBrowserStatus {
  available: boolean
  browser_name: string
  browser_path: string
  has_gui: boolean
  desktop_managed?: boolean
  install_hint: string
  profile_dir: string
  profile_exists: boolean
  running: boolean
  mode: 'auto' | 'gui' | 'remote' | string
  phase: string // 'idle' | 'starting' | 'waiting_login' | 'syncing' | 'logged_in' | 'needs_manual_login' | 'error'
  current_url: string
  cookie_count: number
  has_login_creds: boolean
  needs_manual_login: boolean
  last_error: string
  keepalive_enabled: boolean
  keepalive_interval_minutes: number
  last_sync_at: number // unix seconds or 0
  last_sync_ok: boolean | null
  last_sync_message: string
  imported_accounts: EmbeddedBrowserImportedAccount[]
}

export type EmbeddedBrowserMode = 'auto' | 'gui' | 'remote'

export interface EmbeddedBrowserStartRequest {
  mode?: EmbeddedBrowserMode
  url?: string
  auto_close_on_login?: boolean
}

export interface EmbeddedBrowserKeepaliveRequest {
  enabled?: boolean
  interval_minutes?: number
  trigger_now?: boolean
}

export interface EmbeddedBrowserPointerInput {
  type: 'click' | 'move' | 'wheel'
  x: number
  y: number
  delta_y?: number
  button?: 'left' | 'right'
}

export interface EmbeddedBrowserKeyInput {
  type: 'key'
  key: string
}

export interface EmbeddedBrowserTextInput {
  type: 'insert_text'
  text: string
}

export interface EmbeddedBrowserNavigateInput {
  type: 'goto'
  url: string
}

export interface EmbeddedBrowserHistoryInput {
  type: 'back' | 'reload'
}

export type EmbeddedBrowserInput =
  | EmbeddedBrowserPointerInput
  | EmbeddedBrowserKeyInput
  | EmbeddedBrowserTextInput
  | EmbeddedBrowserNavigateInput
  | EmbeddedBrowserHistoryInput
