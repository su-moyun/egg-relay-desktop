import { ApiError, getToken, request } from './client.ts'
import { withBase } from '@/utils/basePath.ts'
import type {
  Account,
  ImportCookiesRequest,
  ImportCookiesResponse,
  ProbeAndImportRequest,
  ProbeAndImportResponse,
  ImportBundleRequest,
  ImportBundleResponse,
  AccountPreset,
  CreatePresetRequest,
  SnapshotPresetRequest,
  ApplyPresetResponse,
  EmbeddedBrowserStatus,
  EmbeddedBrowserStartRequest,
  EmbeddedBrowserKeepaliveRequest,
  EmbeddedBrowserInput,
} from '@/types'

/** 内置浏览器的逻辑画布尺寸（后端 input 坐标基准） */
export const EMBEDDED_BROWSER_CANVAS_WIDTH = 1280
export const EMBEDDED_BROWSER_CANVAS_HEIGHT = 820

const EMBEDDED_BROWSER_BASE = '/api/accounts/embedded-browser'

/**
 * 拉取内置浏览器当前画面（JPEG）。
 * 走 withBase + Bearer 鉴权，因此直连与 `/upstream` 反向代理两种部署都能加载；
 * 返回 blob object URL，调用方切换/卸载时必须 URL.revokeObjectURL 释放。
 */
export async function fetchEmbeddedBrowserScreenshot(): Promise<string> {
  const headers = new Headers()
  const token = getToken()
  if (token) {
    headers.set('Authorization', `Bearer ${token}`)
  }
  headers.set('Accept', 'image/jpeg')

  const response = await fetch(
    withBase(`${EMBEDDED_BROWSER_BASE}/screenshot?t=${Date.now()}`),
    {
      method: 'GET',
      headers,
      cache: 'no-store',
    },
  )

  if (!response.ok) {
    let detail = `截图获取失败 (${response.status})`
    try {
      const errJson = await response.json()
      if (errJson && typeof errJson.detail === 'string') {
        detail = errJson.detail
      } else if (errJson && typeof errJson.error?.message === 'string') {
        detail = errJson.error.message
      }
    } catch {
      // ignore json parse error
    }
    throw new ApiError(response.status, detail)
  }

  const blob = await response.blob()
  return URL.createObjectURL(blob)
}

export const accountsApi = {
  list(): Promise<Account[]> {
    return request<Account[]>('/api/accounts')
  },

  getActive(): Promise<Account> {
    return request<Account>('/api/accounts/active')
  },

  activate(id: string): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/activate`, {
      method: 'POST',
    })
  },
  detectEmail(id: string): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/detect-email`, {
      method: 'POST',
    })
  },
  detectTier(id: string): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/detect-tier`, {
      method: 'POST',
    })
  },

  delete(id: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api/accounts/${id}`, {
      method: 'DELETE',
    })
  },

  update(id: string, name: string): Promise<Account> {
    return request<Account>(`/api/accounts/${id}`, {
      method: 'PUT',
      body: JSON.stringify({ name }),
    })
  },

  updateConcurrency(id: string, maxConcurrency: number | null): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/concurrency`, {
      method: 'PUT',
      body: JSON.stringify({ max_concurrency: maxConcurrency }),
    })
  },

  updateRouteScope(id: string, routeScope: 'both' | 'local' | 'relay'): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/route-scope`, {
      method: 'PUT',
      body: JSON.stringify({ route_scope: routeScope }),
    })
  },

  updateModelRouteScope(
    id: string,
    model: string,
    routeScope: 'both' | 'local' | 'relay' | null,
  ): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/model-route-scope`, {
      method: 'PUT',
      body: JSON.stringify({ model, route_scope: routeScope }),
    })
  },

  importCookies(req: ImportCookiesRequest): Promise<ImportCookiesResponse> {
    return request<ImportCookiesResponse>('/api/accounts/import-cookies', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  probeAndImport(req: ProbeAndImportRequest): Promise<ProbeAndImportResponse> {
    return request<ProbeAndImportResponse>('/api/accounts/probe-import', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },
  deleteCookieGroup(cookieId: string): Promise<{ deleted: number }> {
    return request<{ deleted: number }>(`/api/accounts/group/${encodeURIComponent(cookieId)}`, {
      method: 'DELETE',
    })
  },
  importBundle(req: ImportBundleRequest): Promise<ImportBundleResponse> {
    return request<ImportBundleResponse>('/api/accounts/import-bundle', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  toggle(id: string, enabled?: boolean): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/toggle`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    })
  },

  updateGroup(id: string, group: string): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/group`, {
      method: 'PUT',
      body: JSON.stringify({ group }),
    })
  },

  updateNotes(id: string, notes: string): Promise<Account> {
    return request<Account>(`/api/accounts/${id}/notes`, {
      method: 'PUT',
      body: JSON.stringify({ notes }),
    })
  },

  listGroups(): Promise<string[]> {
    return request<string[]>('/api/accounts/groups/list')
  },

  batchToggleGroup(group: string, enabled: boolean): Promise<{ ok: boolean; count: number; group: string; enabled: boolean }> {
    return request(`/api/accounts/groups/${encodeURIComponent(group)}/toggle`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    })
  },

  listPresets(): Promise<AccountPreset[]> {
    return request<AccountPreset[]>('/api/accounts/presets/list')
  },

  createPreset(req: CreatePresetRequest): Promise<AccountPreset> {
    return request<AccountPreset>('/api/accounts/presets', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  createSnapshotPreset(req: SnapshotPresetRequest): Promise<AccountPreset> {
    return request<AccountPreset>('/api/accounts/presets/snapshot', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  deletePreset(id: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api/accounts/presets/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    })
  },

  applyPreset(id: string): Promise<ApplyPresetResponse> {
    return request<ApplyPresetResponse>(`/api/accounts/presets/${encodeURIComponent(id)}/apply`, {
      method: 'POST',
    })
  },

  // ===== 内置浏览器自动登录 / 保活 =====

  getEmbeddedBrowserStatus(): Promise<EmbeddedBrowserStatus> {
    return request<EmbeddedBrowserStatus>(`${EMBEDDED_BROWSER_BASE}/status`)
  },

  startEmbeddedBrowser(req: EmbeddedBrowserStartRequest = {}): Promise<EmbeddedBrowserStatus> {
    return request<EmbeddedBrowserStatus>(`${EMBEDDED_BROWSER_BASE}/start`, {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  stopEmbeddedBrowser(): Promise<EmbeddedBrowserStatus> {
    return request<EmbeddedBrowserStatus>(`${EMBEDDED_BROWSER_BASE}/stop`, {
      method: 'POST',
    })
  },

  sendEmbeddedBrowserInput(input: EmbeddedBrowserInput): Promise<{ ok?: boolean } & Record<string, unknown>> {
    return request<{ ok?: boolean } & Record<string, unknown>>(`${EMBEDDED_BROWSER_BASE}/input`, {
      method: 'POST',
      body: JSON.stringify(input),
    })
  },

  syncEmbeddedBrowser(): Promise<EmbeddedBrowserStatus> {
    return request<EmbeddedBrowserStatus>(`${EMBEDDED_BROWSER_BASE}/sync`, {
      method: 'POST',
    })
  },

  setEmbeddedBrowserKeepalive(req: EmbeddedBrowserKeepaliveRequest): Promise<EmbeddedBrowserStatus> {
    return request<EmbeddedBrowserStatus>(`${EMBEDDED_BROWSER_BASE}/keepalive`, {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },
}
