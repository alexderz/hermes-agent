// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { hermesApi } = vi.hoisted(() => ({ hermesApi: vi.fn() }))

vi.mock('@/hermes', () => ({ hermesApi }))

import {
  forgetPreviewMountsForTests,
  isPreviewMountActive,
  previewMountFallback,
  previewMountIdForTab,
  releasePreviewMount,
  releasePreviewMountForTab,
  rememberPreviewMount,
  requestPreviewMount
} from './preview-mounts'

const MOUNT_ID = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
const ORIGIN = `https://${MOUNT_ID}.preview.example.test`
const mountPayload = {
  entry_hints: { declared_canvas_height: 500, declared_canvas_width: 900, has_viewport_meta: false },
  entry_rel_path: 'demos/canvas.html',
  idle_ttl_seconds: 86_400,
  mime_type: 'text/html',
  mode: 'mount',
  mount_id: MOUNT_ID,
  preview_origin: ORIGIN,
  preview_url: `${ORIGIN}/demos/canvas.html`,
  single_file_only: false
}

const desktopWindow = window as unknown as { hermesDesktop?: { api: ReturnType<typeof vi.fn> } }

function withBridge() {
  desktopWindow.hermesDesktop = { api: vi.fn() }
}

beforeEach(() => {
  vi.clearAllMocks()
  forgetPreviewMountsForTests()
  withBridge()
})

afterEach(() => {
  delete desktopWindow.hermesDesktop
  forgetPreviewMountsForTests()
})

describe('requestPreviewMount', () => {
  it('posts the path and session and returns a validated active mount', async () => {
    hermesApi.mockResolvedValue(mountPayload)

    await expect(
      requestPreviewMount({ path: '/work/demos/canvas.html', profile: 'default', sessionId: 's-1' })
    ).resolves.toEqual({
      entry_hints: { declared_canvas_height: 500, declared_canvas_width: 900, has_viewport_meta: false },
      entry_rel_path: 'demos/canvas.html',
      idle_ttl_seconds: 86_400,
      mime_type: 'text/html',
      mode: 'mount',
      mount_id: MOUNT_ID,
      preview_origin: ORIGIN,
      preview_url: `${ORIGIN}/demos/canvas.html`,
      single_file_only: false
    })
    expect(hermesApi).toHaveBeenCalledWith({
      body: { path: '/work/demos/canvas.html', profile: 'default', session_id: 's-1' },
      method: 'POST',
      path: '/api/preview/mounts',
      profile: 'default'
    })
  })

  it('routes the mount request and release to the session owner connection/profile', async () => {
    const controller = new AbortController()

    hermesApi.mockImplementation(async (req: { method?: string; path: string }) => {
      if (req.method === 'POST') {
        controller.abort()

        return mountPayload
      }

      return { revoked: true }
    })

    await expect(
      requestPreviewMount({
        connectionId: 'gateway-a',
        path: '/work/demos/canvas.html',
        profile: 'work',
        sessionId: 's-1',
        signal: controller.signal
      })
    ).rejects.toMatchObject({ name: 'AbortError' })

    expect(hermesApi).toHaveBeenCalledWith({
      body: { path: '/work/demos/canvas.html', profile: 'work', session_id: 's-1' },
      connectionId: 'gateway-a',
      method: 'POST',
      path: '/api/preview/mounts',
      profile: 'work'
    })
    expect(hermesApi).toHaveBeenLastCalledWith({
      connectionId: 'gateway-a',
      method: 'DELETE',
      path: `/api/preview/mounts/${MOUNT_ID}`,
      profile: 'work'
    })
  })

  it('passes through a fallback reason', async () => {
    hermesApi.mockResolvedValue({ fallback_reason: 'ssh_workspace', mode: 'fallback' })

    await expect(requestPreviewMount({ path: '/srv/a.html' })).resolves.toEqual({
      fallback_reason: 'ssh_workspace',
      mode: 'fallback'
    })
  })

  it('falls back cleanly when the bridge or endpoint is unavailable', async () => {
    delete desktopWindow.hermesDesktop
    await expect(requestPreviewMount({ path: '/srv/a.html' })).resolves.toEqual(previewMountFallback('unconfigured'))

    withBridge()
    hermesApi.mockRejectedValue(new Error('404: Not Found'))
    await expect(requestPreviewMount({ path: '/srv/a.html' })).resolves.toEqual(previewMountFallback('unconfigured'))
  })

  it('rejects malformed mount responses to fallback', async () => {
    hermesApi.mockResolvedValue({ ...mountPayload, mount_id: 'NOT-HEX' })
    await expect(requestPreviewMount({ path: '/srv/a.html' })).resolves.toMatchObject({ mode: 'fallback' })

    hermesApi.mockResolvedValue({ ...mountPayload, preview_url: 'https://other.example.test/x.html' })
    await expect(requestPreviewMount({ path: '/srv/a.html' })).resolves.toMatchObject({ mode: 'fallback' })
  })

  it('honours an aborted signal', async () => {
    const controller = new AbortController()
    controller.abort()

    await expect(requestPreviewMount({ path: '/srv/a.html', signal: controller.signal })).rejects.toMatchObject({
      name: 'AbortError'
    })
    expect(hermesApi).not.toHaveBeenCalled()
  })

  it('identifies active results', () => {
    expect(isPreviewMountActive({ ...mountPayload } as never)).toBe(true)
    expect(isPreviewMountActive(previewMountFallback())).toBe(false)
  })
})

describe('releasePreviewMount', () => {
  it('deletes a valid mount id and ignores malformed ids', async () => {
    hermesApi.mockResolvedValue({ revoked: true })

    await expect(releasePreviewMount(MOUNT_ID)).resolves.toBe(true)
    expect(hermesApi).toHaveBeenCalledWith({ method: 'DELETE', path: `/api/preview/mounts/${MOUNT_ID}` })

    hermesApi.mockClear()
    await expect(releasePreviewMount('not-a-mount')).resolves.toBe(false)
    expect(hermesApi).not.toHaveBeenCalled()
  })

  it('remembers a mount per tab and revokes it on tab close', async () => {
    hermesApi.mockResolvedValue({ revoked: true })
    rememberPreviewMount('tab-1', MOUNT_ID)
    expect(previewMountIdForTab('tab-1')).toBe(MOUNT_ID)

    await expect(releasePreviewMountForTab('tab-1')).resolves.toBe(true)
    expect(previewMountIdForTab('tab-1')).toBeNull()
    expect(hermesApi).toHaveBeenCalledWith({ method: 'DELETE', path: `/api/preview/mounts/${MOUNT_ID}` })
  })
})
