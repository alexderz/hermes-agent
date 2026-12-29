// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'

import { $fleetRoster } from '@/store/fleet-roster'
import { $connection } from '@/store/session'
import { clearWebappSession, seedWebappSession } from '@/test/webapp-session'

import { installBrowserDesktopBridge } from './browser-desktop-bridge'

type ServedWindow = Window & { __HERMES_DASHBOARD_PROFILE__?: string; hermesDesktop?: Window['hermesDesktop'] }

const win = window as unknown as ServedWindow

afterEach(() => {
  delete win.__HERMES_DASHBOARD_PROFILE__
  clearWebappSession()
  Reflect.deleteProperty(win, 'hermesDesktop')
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  $connection.set(null)
  $fleetRoster.set(null)
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('skips SSH-only agent machines in merged sidebar reads and does not name them uncovered', async () => {
  const paths: string[] = []
  const sshRow = {
    agentExec: true,
    host: 'box.example',
    id: 'box',
    kind: 'ssh',
    label: 'Work Box',
    tokenPreview: null,
    tokenSet: false
  }

  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: URL) => {
      const path = url.pathname
      paths.push(path)

      if (path === '/api/gateway-connections') {
        return Response.json({
          connections: [
            { id: 'local', kind: 'local', label: 'This device', tokenPreview: null, tokenSet: false },
            sshRow
          ],
          lastUsed: 'local',
          primary: 'local',
          secureTokenStorage: true,
          version: 2
        })
      }

      if (path === '/api/profiles/sessions/sidebar') {
        return Response.json({
          cron: { sessions: [] },
          errors: [],
          messaging: { sessions: [], total: 0 },
          recents: { sessions: [{ id: 'local-1', last_active: 1000, profile: 'default' }], total: 1 }
        })
      }

      return Response.json({})
    })
  )

  win.__HERMES_DASHBOARD_PROFILE__ = 'default'
  seedWebappSession('served-token')
  $fleetRoster.set({
    agents: [],
    sources: [{ connectionId: 'box', kind: 'ssh', label: 'Work Box', reachable: true, sshOnly: true }]
  })
  expect(installBrowserDesktopBridge()).toBe(true)

  const sidebar = await win.hermesDesktop!.api<{
    recents: { sessions: Array<{ connection_id?: string; id: string }>; uncovered_connections?: string[] }
  }>({
    path: '/api/profiles/sessions/sidebar?recents_profile=all&recents_limit=50&cron_limit=50&messaging_limit=100'
  })

  expect(sidebar.recents.sessions.map(row => `${row.connection_id}:${row.id}`)).toEqual(['local:local-1'])
  expect(sidebar.recents.uncovered_connections ?? []).toEqual([])
  expect(paths.some(path => path.includes('/relay/box/'))).toBe(false)
})
