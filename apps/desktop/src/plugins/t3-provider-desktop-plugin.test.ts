import { beforeEach, describe, expect, it, vi } from 'vitest'

// The plugin's public JS entry is intentionally untyped; exercise it directly.
// @ts-expect-error -- standalone plugin entry has no TypeScript declaration
import plugin from '../../../../plugins/t3-provider/desktop/plugin.js'

const sdk = vi.hoisted(() => ({
  host: { notify: vi.fn(), notifyError: vi.fn() },
  openExternalLink: vi.fn(),
  writeClipboardText: vi.fn()
}))

vi.mock('@hermes/plugin-sdk', () => ({
  PROJECT_MENU_ACTIONS_AREA: 'projectMenu.actions',
  SESSION_MENU_ACTIONS_AREA: 'sessionMenu.actions',
  host: sdk.host,
  openExternalLink: sdk.openExternalLink,
  writeClipboardText: sdk.writeClipboardText
}))

interface MenuActionItem {
  disabled?: boolean
  icon?: string
  id: string
  label: string
  onSelect: () => void | Promise<void>
}

interface FakeContribution {
  area: string
  data: { getItems: (target: Record<string, unknown>) => MenuActionItem[] }
  id: string
}

interface NotificationInput {
  action?: { label: string; onClick: () => void }
  detail?: string
  kind?: string
  message: string
  secondaryAction?: { label: string; onClick: () => void }
}

const projectTarget = {
  connectionId: 'gw-1',
  id: 'p_1',
  name: 'Alpha',
  path: '/srv/alpha',
  profile: 'work',
  slug: 'alpha'
}

const sessionTarget = {
  connectionId: 'gw-1',
  cwd: '/srv/alpha',
  id: 's_1',
  profile: 'work',
  projectId: 'p_1',
  title: 'My session'
}

function loadPlugin() {
  const contributions = new Map<string, FakeContribution>()
  const disposers: Array<() => void> = []
  const rest = vi.fn()
  const ctx = {
    onDispose: (fn: () => void) => {
      disposers.push(fn)
      return () => undefined
    },
    register: (contribution: FakeContribution) => {
      contributions.set(contribution.area, contribution)
      return () => contributions.delete(contribution.area)
    },
    rest
  }

  plugin.register(ctx)

  return {
    contributions,
    rest,
    unload: () => disposers.forEach(dispose => dispose())
  }
}

function projectItems(loaded: ReturnType<typeof loadPlugin>, target: Record<string, unknown> = projectTarget) {
  return loaded.contributions.get('projectMenu.actions')!.data.getItems(target)
}

function sessionItems(loaded: ReturnType<typeof loadPlugin>, target: Record<string, unknown> = sessionTarget) {
  return loaded.contributions.get('sessionMenu.actions')!.data.getItems(target)
}

function lastNotification() {
  return sdk.host.notify.mock.calls.at(-1)?.[0] as NotificationInput
}

function httpError(status: number, body: string) {
  const error = new Error(`${status}: ${body}`) as Error & { statusCode?: number }
  error.statusCode = status
  return error
}

beforeEach(() => {
  sdk.host.notify.mockReset()
  sdk.host.notifyError.mockReset()
  sdk.openExternalLink.mockReset()
  sdk.writeClipboardText.mockReset()
  sdk.writeClipboardText.mockResolvedValue(undefined)
})

describe('t3-provider desktop plugin registration', () => {
  it('exports plugin metadata and registers project and session menu action areas', () => {
    expect(plugin).toMatchObject({
      defaultEnabled: true,
      description: 'Sync Hermes projects and open sessions in T3 Code.',
      id: 't3-provider',
      name: 'T3 Code'
    })

    const loaded = loadPlugin()

    expect(loaded.contributions.get('projectMenu.actions')).toMatchObject({
      area: 'projectMenu.actions',
      id: 't3-provider.project-actions'
    })
    expect(loaded.contributions.get('sessionMenu.actions')).toMatchObject({
      area: 'sessionMenu.actions',
      id: 't3-provider.session-actions'
    })
  })

  it('returns no actions for targets without a session or project id', () => {
    const loaded = loadPlugin()

    expect(projectItems(loaded, { name: 'Alpha' })).toEqual([])
    expect(sessionItems(loaded, { title: 'No id' })).toEqual([])
    expect(projectItems(loaded, { id: '   ' })).toEqual([])
  })

  it('contributes the project sync actions and session open action', () => {
    const loaded = loadPlugin()

    expect(projectItems(loaded).map(item => [item.id, item.label, item.icon])).toEqual([
      ['t3-provider.sync-project', 'Sync to T3', 'sync'],
      ['t3-provider.sync-project-with-sessions', 'Sync to T3 (+ active chats)', 'repo-sync']
    ])
    expect(sessionItems(loaded).map(item => [item.id, item.label, item.icon])).toEqual([
      ['t3-provider.open-session', 'Open in T3', 'link-external']
    ])
  })
})

describe('t3-provider project sync actions', () => {
  it('syncs a project, summarizes the result, and opens the returned URL from the toast', async () => {
    const loaded = loadPlugin()
    const result = {
      created: true,
      host: 'studio',
      ok: true,
      project_id: 'p_1',
      skipped_folders: ['/srv/alpha/skip'],
      title: 'Alpha',
      tracked_folders_added: ['/srv/alpha/a', '/srv/alpha/b'],
      url: 'https://t3.example/thread/1',
      workspace_root: '/srv/alpha'
    }
    loaded.rest.mockResolvedValueOnce(result)

    await projectItems(loaded)[0].onSelect()

    expect(loaded.rest).toHaveBeenCalledWith('/sync-project', {
      body: { project_id: 'p_1' },
      connectionId: 'gw-1',
      method: 'POST',
      profile: 'work'
    })
    const toast = lastNotification()

    expect(toast.kind).toBe('success')
    expect(toast.message).toBe('Synced Alpha to studio: created, 2 folders added, 1 skipped.')
    expect(toast.action?.label).toBe('Open T3')
    toast.action?.onClick()
    expect(sdk.openExternalLink).toHaveBeenCalledWith('https://t3.example/thread/1')
    expect(sdk.host.notifyError).not.toHaveBeenCalled()
  })

  it('syncs with active chats and reports created/reused session counts', async () => {
    const loaded = loadPlugin()
    loaded.rest.mockResolvedValueOnce({
      created: false,
      host: 'studio',
      ok: true,
      project_id: 'p_1',
      sessions: { created: 2, reused: 1, total: 3 },
      skipped_folders: [],
      title: 'Alpha',
      tracked_folders_added: 1
    })

    await projectItems(loaded)[1].onSelect()

    expect(loaded.rest).toHaveBeenCalledWith('/sync-project', {
      body: { project_id: 'p_1', with_sessions: true },
      connectionId: 'gw-1',
      method: 'POST',
      profile: 'work'
    })
    const toast = lastNotification()

    expect(toast.message).toBe('Synced Alpha to studio: updated, 1 folder added, 3 chats (2 new, 1 reused).')
    expect(toast.action).toBeUndefined()
  })

  it('reports generic sync failures through host.notifyError and keeps offering the action', async () => {
    const loaded = loadPlugin()
    const failure = new Error('500: backend exploded')
    loaded.rest.mockRejectedValueOnce(failure)

    await projectItems(loaded)[0].onSelect()

    expect(sdk.host.notifyError).toHaveBeenCalledWith(failure, 'Could not sync project to T3.')
    expect(projectItems(loaded)).toHaveLength(2)
  })

  it.each([403, 404])(
    'records a profile as disabled on HTTP %i plugin_disabled and hides its actions until unload',
    async status => {
      const loaded = loadPlugin()
      loaded.rest.mockRejectedValueOnce(httpError(status, '{"error":"plugin_disabled"}'))

      await projectItems(loaded)[0].onSelect()

      expect(sdk.host.notifyError).not.toHaveBeenCalled()
      expect(lastNotification()).toMatchObject({
        kind: 'info',
        message: 'T3 Code is disabled for this profile.'
      })
      expect(projectItems(loaded)).toEqual([])
      expect(sessionItems(loaded)).toEqual([])
      expect(projectItems(loaded, { ...projectTarget, profile: 'default' })).toHaveLength(2)
      expect(sessionItems(loaded, { ...sessionTarget, profile: 'default' })).toHaveLength(1)
      expect(projectItems(loaded, { ...projectTarget, connectionId: 'other-connection' })).toHaveLength(2)
      expect(sessionItems(loaded, { ...sessionTarget, connectionId: 'other-connection' })).toHaveLength(1)

      loaded.unload()
      expect(projectItems(loaded)).toHaveLength(2)
      expect(sessionItems(loaded)).toHaveLength(1)
    }
  )

  it('scopes disabled-profile state by connection and profile', async () => {
    const loaded = loadPlugin()
    const disabledTarget = { ...projectTarget, connectionId: 'gw-1', profile: 'default' }
    loaded.rest.mockRejectedValueOnce(httpError(403, '{"error":"plugin_disabled"}'))

    await projectItems(loaded, disabledTarget)[0].onSelect()

    expect(projectItems(loaded, disabledTarget)).toEqual([])
    expect(sessionItems(loaded, { ...sessionTarget, connectionId: 'gw-1', profile: 'default' })).toEqual([])
    // Another connection's default profile must stay available.
    expect(projectItems(loaded, { ...projectTarget, connectionId: 'gw-2', profile: 'default' })).toHaveLength(2)
    expect(sessionItems(loaded, { ...sessionTarget, connectionId: 'gw-2', profile: 'default' })).toHaveLength(1)
    // Another profile on the same connection must stay available.
    expect(projectItems(loaded, { ...projectTarget, connectionId: 'gw-1', profile: 'work' })).toHaveLength(2)
    expect(sessionItems(loaded, { ...sessionTarget, connectionId: 'gw-1', profile: 'work' })).toHaveLength(1)
    // Blank profile and connection ids normalize to the same default scope.
    expect(projectItems(loaded, { ...projectTarget, connectionId: '  ', profile: '' })).toHaveLength(2)
  })
})

describe('t3-provider session open action', () => {
  it('opens the session URL immediately, offers Open T3 and Copy handoff, and confirms the copy', async () => {
    const loaded = loadPlugin()
    loaded.rest.mockResolvedValueOnce({
      cwd: '/srv/alpha',
      handoff_prompt: 'Continue the work',
      hermes_session_id: 's_1',
      host: 'studio',
      ok: true,
      project_id: 'p_1',
      project_title: 'Alpha',
      reused: true,
      skipped_folders: [],
      thread_id: 't_1',
      thread_title: 'Design chat',
      url: 'https://t3.example/thread/t_1'
    })

    await sessionItems(loaded)[0].onSelect()

    expect(loaded.rest).toHaveBeenCalledWith('/open-session', {
      body: { seed_history: true, session_id: 's_1' },
      connectionId: 'gw-1',
      method: 'POST',
      profile: 'work'
    })
    expect(sdk.openExternalLink).toHaveBeenCalledTimes(1)
    expect(sdk.openExternalLink).toHaveBeenCalledWith('https://t3.example/thread/t_1')

    const toast = lastNotification()

    expect(toast.kind).toBe('success')
    expect(toast.message).toBe('Opened Design chat in T3 on studio (existing thread).')
    expect(toast.action?.label).toBe('Open T3')
    expect(toast.secondaryAction?.label).toBe('Copy handoff')

    sdk.openExternalLink.mockClear()
    toast.action?.onClick()
    expect(sdk.openExternalLink).toHaveBeenCalledWith('https://t3.example/thread/t_1')

    toast.secondaryAction?.onClick()
    await vi.waitFor(() => expect(sdk.writeClipboardText).toHaveBeenCalledWith('Continue the work'))
    await vi.waitFor(() => expect(lastNotification().message).toBe('Copied handoff prompt.'))
  })

  it('still shows the success toast when opening the external URL fails', async () => {
    const loaded = loadPlugin()
    loaded.rest.mockResolvedValueOnce({
      handoff_prompt: '',
      ok: true,
      thread_title: 'Design chat',
      url: 'https://t3.example/thread/t_1'
    })
    sdk.openExternalLink.mockImplementationOnce(() => {
      throw new Error('blocked')
    })

    await sessionItems(loaded)[0].onSelect()

    const toast = lastNotification()

    expect(toast.message).toBe('Opened Design chat in T3.')
    expect(toast.secondaryAction).toBeUndefined()
    expect(sdk.host.notifyError).not.toHaveBeenCalled()
  })

  it('reports generic open failures through host.notifyError', async () => {
    const loaded = loadPlugin()
    const failure = new Error('500: t3 unavailable')
    loaded.rest.mockRejectedValueOnce(failure)

    await sessionItems(loaded)[0].onSelect()

    expect(sdk.host.notifyError).toHaveBeenCalledWith(failure, 'Could not open session in T3.')
  })
})
