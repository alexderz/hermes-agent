// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { registry } from '@/contrib/registry'

import {
  type MenuActionItem,
  PROJECT_MENU_ACTIONS_AREA,
  type ProjectMenuTarget,
  resolveProjectMenuActions,
  resolveSessionMenuActions,
  SESSION_MENU_ACTIONS_AREA,
  type SessionMenuTarget,
  useProjectMenuActions,
  useSessionMenuActions
} from './menu-action-contribs'

const projectTarget: ProjectMenuTarget = {
  connectionId: 'gw-1',
  id: 'p_1',
  name: 'Alpha',
  path: '/srv/alpha',
  profile: 'work',
  slug: 'alpha'
}

const sessionTarget: SessionMenuTarget = {
  connectionId: 'gw-1',
  id: 's_1',
  profile: 'work',
  title: 'Chat'
}

const disposers: Array<() => void> = []

function contribute(area: string, id: string, data: unknown) {
  const dispose = registry.register({ area, data, id })
  disposers.push(dispose)
  return dispose
}

afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  cleanup()
})

describe('resolveProjectMenuActions', () => {
  it('returns an empty list when no contributions exist', () => {
    expect(resolveProjectMenuActions([], projectTarget)).toEqual([])
    expect(resolveSessionMenuActions([], sessionTarget)).toEqual([])
  })

  it('collects, normalizes, and deduplicates contributed items across plugins', () => {
    const first: MenuActionItem = {
      disabled: true,
      icon: 'sync',
      id: 'demo.sync',
      label: 'Sync to demo',
      onSelect: vi.fn()
    }
    const second: MenuActionItem = { id: 'demo.plan', label: 'Plan', onSelect: vi.fn() }
    const duplicate: MenuActionItem = { id: 'demo.sync', label: 'Duplicate', onSelect: vi.fn() }
    const contributions = [
      {
        area: PROJECT_MENU_ACTIONS_AREA,
        data: {
          getItems: () => [
            first,
            second,
            duplicate,
            { id: '', label: 'Bad id', onSelect: vi.fn() },
            { id: 'demo.bad-label', label: '  ', onSelect: vi.fn() },
            { id: 'demo.no-select', label: 'No select' },
            null,
            'nope'
          ]
        },
        id: 'plugin-a:actions'
      },
      { area: PROJECT_MENU_ACTIONS_AREA, data: { getItems: () => 'not-an-array' }, id: 'plugin-b:bad' },
      { area: PROJECT_MENU_ACTIONS_AREA, data: { getItems: 'not-a-function' }, id: 'plugin-c:bad' }
    ]

    const items = resolveProjectMenuActions(contributions, projectTarget)

    expect(items.map(item => item.id)).toEqual(['demo.sync', 'demo.plan'])
    expect(items[0]).toMatchObject({ disabled: true, icon: 'sync', label: 'Sync to demo' })
    expect(items[1]).toEqual({ id: 'demo.plan', label: 'Plan', onSelect: expect.any(Function) })
  })

  it('skips a contribution whose getItems throws without hiding other contributions', () => {
    const onSelect = vi.fn()
    const contributions = [
      {
        area: PROJECT_MENU_ACTIONS_AREA,
        data: {
          getItems: () => {
            throw new Error('boom')
          }
        },
        id: 'broken'
      },
      {
        area: PROJECT_MENU_ACTIONS_AREA,
        data: { getItems: () => [{ id: 'ok', label: 'Still here', onSelect }] },
        id: 'healthy'
      }
    ]

    const items = resolveProjectMenuActions(contributions, projectTarget)

    expect(items.map(item => item.id)).toEqual(['ok'])
    void items[0].onSelect()
    expect(onSelect).toHaveBeenCalledTimes(1)
  })

  it('swallows synchronous and asynchronous onSelect failures', async () => {
    const contributions = [
      {
        area: PROJECT_MENU_ACTIONS_AREA,
        data: {
          getItems: () => [
            {
              id: 'throws',
              label: 'Throws',
              onSelect: () => {
                throw new Error('sync failure')
              }
            },
            { id: 'rejects', label: 'Rejects', onSelect: () => Promise.reject(new Error('async failure')) }
          ]
        },
        id: 'fail-open'
      }
    ]

    const items = resolveProjectMenuActions(contributions, projectTarget)

    expect(() => items[0].onSelect()).not.toThrow()
    await expect(Promise.resolve(items[1].onSelect())).resolves.toBeUndefined()
  })

  it('passes the target through to the contribution', () => {
    const getItems = vi.fn(() => [])

    resolveProjectMenuActions([{ area: PROJECT_MENU_ACTIONS_AREA, data: { getItems }, id: 'targets' }], projectTarget)

    expect(getItems).toHaveBeenCalledWith(projectTarget)
  })
})

describe('resolveSessionMenuActions', () => {
  it('collects session items with the same fail-open normalization', () => {
    const onSelect = vi.fn()
    const contributions = [
      {
        area: SESSION_MENU_ACTIONS_AREA,
        data: {
          getItems: (target: SessionMenuTarget) => [
            {
              disabled: false,
              icon: 'link-external',
              id: 'demo.open',
              label: 'Open in demo',
              onSelect: () => onSelect(target)
            }
          ]
        },
        id: 'demo:session'
      }
    ]

    const items = resolveSessionMenuActions(contributions, sessionTarget)

    expect(items).toEqual([
      { icon: 'link-external', id: 'demo.open', label: 'Open in demo', onSelect: expect.any(Function) }
    ])
    void items[0].onSelect()
    expect(onSelect).toHaveBeenCalledWith(sessionTarget)
  })
})

describe('useProjectMenuActions and useSessionMenuActions', () => {
  it('returns an empty list until a contribution registers, then follows registry changes', () => {
    const { result } = renderHook(() => useProjectMenuActions(projectTarget))

    expect(result.current).toEqual([])

    let dispose: () => void = () => undefined

    act(() => {
      dispose = contribute(PROJECT_MENU_ACTIONS_AREA, 'live:actions', {
        getItems: () => [{ id: 'demo.live', label: 'Live action', onSelect: vi.fn() }]
      })
    })
    expect(result.current.map(item => item.id)).toEqual(['demo.live'])

    act(() => dispose())
    expect(result.current).toEqual([])
  })

  it('follows session menu contributions with the hook target', () => {
    const { result } = renderHook(() => useSessionMenuActions(sessionTarget))

    expect(result.current).toEqual([])

    act(() => {
      contribute(SESSION_MENU_ACTIONS_AREA, 'live:session', {
        getItems: (target: SessionMenuTarget) => [
          { id: 'demo.session', label: `Open ${target.title}`, onSelect: vi.fn() }
        ]
      })
    })

    expect(result.current.map(item => item.label)).toEqual(['Open Chat'])
  })
})
