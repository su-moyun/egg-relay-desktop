export interface SystemConfig {
  port: number
  signer_mode?: string
  signer_ready?: boolean
  signer_running?: boolean
  proxy_configured: boolean
  auth_enabled: boolean
  yaml_content: string
  log_level?: string
  dump_requests?: boolean
  debug_env_active?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigRequest {
  level?: string
  dump_requests?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigResponse {
  ok: boolean
  log_level: string
  dump_requests: boolean
  debug_env_active: boolean
  dump_to_file: boolean
  dump_dir: string
}

export interface HealthCheckResponse {
  status: string
}
export interface ApiKeyItem {
  name: string
  key: string
  created_at?: string | null
  allow_web_search?: boolean
}

export interface CreateApiKeyRequest {
  name?: string
  key?: string
}

export interface UpdateApiKeyRequest {
  name: string
}

export interface RotatorConcurrencyConfig {
  global_max_concurrency: number
  per_account_max_concurrency: number
  auto_distribute_concurrency: boolean
  enabled_account_count: number
  auto_account_count: number
  manual_account_count: number
  snapshot?: {
    global_inflight: number
    global_max_concurrency: number
    per_account_max_concurrency: number
    auto_distribute_concurrency: boolean
    accounts: Record<string, { inflight: number; recent_requests: number }>
    account_limits: Record<string, { effective: number; manual: number | null; source: string }>
  }
}
