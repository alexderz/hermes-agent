/**
 * Client for the preview mount lifecycle API (C2):
 *   POST   /api/preview/mounts          -> { mode: 'mount', ... } | { mode: 'fallback', ... }
 *   DELETE /api/preview/mounts/{id}     -> { revoked: boolean }
 *
 * An older backend (404), an unconfigured preview origin or a missing bridge
 * all resolve to a clean fallback so the pane keeps its fixed in-Hermes frame.
 */

import { hermesApi } from '@/hermes'

export type PreviewFallbackReason = 'ssh_workspace' | 'unconfigured' | 'unsafe_scheme_or_prefix'

export interface PreviewEntryHints {
  has_viewport_meta: boolean
  declared_canvas_width: number | null
  declared_canvas_height: number | null
}

export interface PreviewMountActive {
  mode: 'mount'
  mount_id: string
  preview_url: string
  preview_origin: string
  entry_rel_path: string
  single_file_only: boolean
  mime_type: string
  idle_ttl_seconds: number
  entry_hints: PreviewEntryHints
}

export interface PreviewMountFallback {
  mode: 'fallback'
  fallback_reason: PreviewFallbackReason
}

export type PreviewMountResult = PreviewMountActive | PreviewMountFallback

export interface PreviewMountRequest {
  connectionId?: null | string
  path: string
  sessionId?: null | string
  profile?: null | string
  signal?: AbortSignal
}

export interface PreviewMountOwner {
  connectionId?: null | string
  profile?: null | string
}

function mountRoute(owner?: PreviewMountOwner): { connectionId?: string; profile?: string } {
  return {
    ...(owner?.connectionId ? { connectionId: owner.connectionId } : {}),
    ...(owner?.profile ? { profile: owner.profile } : {})
  }
}

const MOUNT_ID_RE = /^[0-9a-f]{32}$/
const FALLBACK_REASONS = new Set<PreviewFallbackReason>(['ssh_workspace', 'unconfigured', 'unsafe_scheme_or_prefix'])

export function previewMountFallback(fallback_reason: PreviewFallbackReason = 'unconfigured'): PreviewMountFallback {
  return { fallback_reason, mode: 'fallback' }
}

function finiteNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function entryHintsFrom(value: unknown): PreviewEntryHints {
  const record = (value ?? {}) as Record<string, unknown>
  const width = record.declared_canvas_width
  const height = record.declared_canvas_height

  return {
    declared_canvas_height: typeof height === 'number' && Number.isFinite(height) && height > 0 ? height : null,
    declared_canvas_width: typeof width === 'number' && Number.isFinite(width) && width > 0 ? width : null,
    has_viewport_meta: record.has_viewport_meta === true
  }
}

function activeMountFrom(value: unknown): PreviewMountActive | null {
  if (!value || typeof value !== 'object') {
    return null
  }

  const record = value as Record<string, unknown>

  if (record.mode !== 'mount') {
    return null
  }

  if (typeof record.mount_id !== 'string' || !MOUNT_ID_RE.test(record.mount_id)) {
    return null
  }

  if (typeof record.preview_url !== 'string' || typeof record.preview_origin !== 'string') {
    return null
  }

  let url: URL
  let origin: URL

  try {
    url = new URL(record.preview_url)
    origin = new URL(record.preview_origin)
  } catch {
    return null
  }

  if (url.protocol !== 'https:' && url.protocol !== 'http:') {
    return null
  }

  if (origin.origin !== url.origin) {
    return null
  }

  return {
    entry_hints: entryHintsFrom(record.entry_hints),
    entry_rel_path: typeof record.entry_rel_path === 'string' ? record.entry_rel_path : '',
    idle_ttl_seconds: finiteNumber(record.idle_ttl_seconds, 86_400),
    mime_type: typeof record.mime_type === 'string' ? record.mime_type : 'text/html',
    mode: 'mount',
    mount_id: record.mount_id,
    preview_origin: origin.origin,
    preview_url: url.href,
    single_file_only: record.single_file_only === true
  }
}

function resultFrom(value: unknown): PreviewMountResult {
  const active = activeMountFrom(value)

  if (active) {
    return active
  }

  const record = (value ?? {}) as Record<string, unknown>
  const reason = record.fallback_reason

  return previewMountFallback(
    typeof reason === 'string' && FALLBACK_REASONS.has(reason as PreviewFallbackReason)
      ? (reason as PreviewFallbackReason)
      : 'unconfigured'
  )
}

function abortError(): Error {
  const error = new Error('Preview mount aborted')
  error.name = 'AbortError'

  return error
}

export function isPreviewMountActive(result: PreviewMountResult | null | undefined): result is PreviewMountActive {
  return result?.mode === 'mount'
}

/** Ask the backend for an isolated preview mount. Never throws for an unavailable endpoint. */
export async function requestPreviewMount({
  connectionId = null,
  path,
  profile = null,
  sessionId = null,
  signal
}: PreviewMountRequest): Promise<PreviewMountResult> {
  if (!path.trim()) {
    return previewMountFallback('unconfigured')
  }

  if (signal?.aborted) {
    throw abortError()
  }

  if (typeof window === 'undefined' || !window.hermesDesktop?.api) {
    return previewMountFallback('unconfigured')
  }

  const owner = { connectionId, profile }

  try {
    const value = await hermesApi<unknown>({
      ...mountRoute(owner),
      body: { path, profile, session_id: sessionId ?? null },
      method: 'POST',
      path: '/api/preview/mounts'
    })

    const result = resultFrom(value)

    if (signal?.aborted) {
      if (result.mode === 'mount') {
        await releasePreviewMount(result.mount_id, owner)
      }

      throw abortError()
    }

    return result
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') {
      throw error
    }

    return previewMountFallback('unconfigured')
  }
}

interface RememberedPreviewMount {
  mountId: string
  owner?: PreviewMountOwner
}

const tabMounts = new Map<string, RememberedPreviewMount>()

/** Remember the mount minted for a preview tab so tab close can revoke it. */
export function rememberPreviewMount(tabId: string, mountId: string, owner?: PreviewMountOwner): void {
  if (tabId && MOUNT_ID_RE.test(mountId)) {
    tabMounts.set(tabId, { mountId, owner })
  }
}

export function previewMountIdForTab(tabId: string): string | null {
  return tabMounts.get(tabId)?.mountId ?? null
}

/** Drop a tab's remembered mount without a network call (its pane already released it). */
export function forgetPreviewMountForTab(tabId: string, mountId?: string): void {
  const current = tabMounts.get(tabId)

  if (current && (!mountId || current.mountId === mountId)) {
    tabMounts.delete(tabId)
  }
}

/** Revoke a single mount; best-effort and idempotent. */
export async function releasePreviewMount(mountId: string, owner?: PreviewMountOwner): Promise<boolean> {
  if (!MOUNT_ID_RE.test(mountId)) {
    return false
  }

  if (typeof window === 'undefined' || !window.hermesDesktop?.api) {
    return false
  }

  try {
    const value = await hermesApi<{ revoked?: boolean }>({
      ...mountRoute(owner),
      method: 'DELETE',
      path: `/api/preview/mounts/${mountId}`
    })

    return value?.revoked !== false
  } catch {
    return false
  }
}

/** Revoke the mount remembered for `tabId` (called on tab close), on the owner it was minted under. */
export async function releasePreviewMountForTab(tabId: string): Promise<boolean> {
  const entry = tabMounts.get(tabId)

  if (!entry) {
    return false
  }

  tabMounts.delete(tabId)

  return releasePreviewMount(entry.mountId, entry.owner)
}

/** Test seam: forget remembered tab mounts without network calls. */
export function forgetPreviewMountsForTests(): void {
  tabMounts.clear()
}
