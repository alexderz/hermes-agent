// @vitest-environment jsdom
import { act, cleanup, render } from '@testing-library/react'
import { atom } from 'nanostores'
import { useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setComposerRepoBar } from '@/store/composer-repo-bar'
import { setInterfaceMode } from '@/store/interface-mode'

const registerRepoStatusCwd = vi.hoisted(() => vi.fn(() => () => undefined))
const refreshPullRequests = vi.hoisted(() => vi.fn(async () => undefined))

vi.mock('@/store/coding-status', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return {
    ...actual,
    registerRepoStatusCwd,
    repoStatusForCwd: () =>
      atom({
        added: 12,
        ahead: 0,
        behind: 0,
        branch: 'feature/repo-bar',
        defaultBranch: 'main',
        detached: false,
        removed: 3,
        untracked: 0
      }),
    repoWorktreesForCwd: () => atom([])
  }
})

vi.mock('@/store/pull-requests', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  refreshPullRequests
}))

import { ComposerCodingStatus } from './coding-status'

function Harness() {
  const draftRef = useRef('')

  return (
    <div data-slot="composer-dock">
      <ComposerCodingStatus
        clearDraft={() => undefined}
        collapsed={false}
        cwd="/repo"
        draftRef={draftRef}
        guidedChat={false}
        id="coding-drawer"
        sessionId={null}
      />
    </div>
  )
}

beforeEach(() => {
  setComposerRepoBar(true)
  setInterfaceMode('advanced')
  registerRepoStatusCwd.mockClear()
  refreshPullRequests.mockClear()
})

afterEach(() => {
  cleanup()
  setComposerRepoBar(true)
})

describe('ComposerCodingStatus repo bar gate', () => {
  it('shows the drawer and row by default and flags the dock and drawer', () => {
    const { container } = render(<Harness />)
    const dock = container.querySelector<HTMLElement>('[data-slot="composer-dock"]')!
    const drawer = container.querySelector<HTMLElement>('.status-drawer')

    expect(drawer).not.toBeNull()
    expect(container.querySelector('.coding-status-bar')).not.toBeNull()
    expect(dock.hasAttribute('data-has-coding-bar')).toBe(true)
    expect(drawer?.hasAttribute('data-has-coding-bar')).toBe(true)
    expect(registerRepoStatusCwd).toHaveBeenCalledWith('/repo')
  })

  it('unmounts the row and drawer and clears the dock flag when turned off', () => {
    const { container } = render(<Harness />)
    const dock = container.querySelector<HTMLElement>('[data-slot="composer-dock"]')!

    expect(dock.hasAttribute('data-has-coding-bar')).toBe(true)

    act(() => setComposerRepoBar(false))

    expect(container.querySelector('.coding-status-bar')).toBeNull()
    expect(container.querySelector('.status-drawer')).toBeNull()
    expect(dock.hasAttribute('data-has-coding-bar')).toBe(false)
  })

  it('mounts nothing and runs no git or PR probes while off', () => {
    setComposerRepoBar(false)

    const { container } = render(<Harness />)

    expect(container.querySelector('.coding-status-bar')).toBeNull()
    expect(container.querySelector('.status-drawer')).toBeNull()
    expect(registerRepoStatusCwd).not.toHaveBeenCalled()
    expect(refreshPullRequests).not.toHaveBeenCalled()
  })

  it('remounts the row and restores the dock flag when turned back on', () => {
    setComposerRepoBar(false)
    const { container } = render(<Harness />)
    const dock = container.querySelector<HTMLElement>('[data-slot="composer-dock"]')!

    expect(container.querySelector('.coding-status-bar')).toBeNull()

    act(() => setComposerRepoBar(true))

    expect(container.querySelector('.status-drawer')).not.toBeNull()
    expect(container.querySelector('.coding-status-bar')).not.toBeNull()
    expect(dock.hasAttribute('data-has-coding-bar')).toBe(true)
    expect(registerRepoStatusCwd).toHaveBeenCalledWith('/repo')
  })
})
