import { act, cleanup, render, renderHook, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { registry } from '@/contrib/registry'

import { ComposerLockBody, resolveChatComposerLock } from '../index'

import {
  COMPOSER_LOCK_AREA,
  type ComposerLockClaim,
  type ComposerLockProvider,
  composerLockReadOnly,
  resolveComposerLock,
  useComposerLock
} from './contrib'

const disposers: Array<() => void> = []

afterEach(() => {
  cleanup()
  disposers.splice(0).forEach(dispose => dispose())
})

function claim(label = 'Locked'): ComposerLockClaim {
  return { readOnly: true, render: () => <div>{label}</div> }
}

function registerProvider(id: string, provider: ComposerLockProvider): void {
  disposers.push(registry.register({ area: COMPOSER_LOCK_AREA, data: provider, id }))
}

describe('composer.lock seam', () => {
  it('is stock (no claim) when no contributor registered', () => {
    expect(resolveComposerLock([], 's1')).toBeNull()

    const { result } = renderHook(() => useComposerLock('s1'))

    expect(result.current).toBeNull()
  })

  it('returns a claim once a provider resolves one for the session', () => {
    const locked = claim()
    registerProvider('locker', { resolve: ({ sessionId }) => (sessionId === 's1' ? locked : null) })

    const { result } = renderHook(() => useComposerLock('s1'))

    expect(result.current).toBe(locked)

    const { result: other } = renderHook(() => useComposerLock('s2'))

    expect(other.current).toBeNull()

    const { result: draft } = renderHook(() => useComposerLock(null))

    expect(draft.current).toBeNull()
  })

  it('declines a throwing provider and an incomplete claim', () => {
    registerProvider('broken', {
      resolve: () => {
        throw new Error('boom')
      }
    })
    registerProvider('incomplete', {
      resolve: () => ({ readOnly: false }) as unknown as ComposerLockClaim
    })

    expect(resolveComposerLock(registry.getArea(COMPOSER_LOCK_AREA), 's1')).toBeNull()
  })

  it('keeps free-tier hard stops ahead of a plugin claim', () => {
    const locked = claim()

    expect(composerLockReadOnly(locked, true)).toBe(true)
    expect(composerLockReadOnly(locked, false)).toBe(true)
    expect(composerLockReadOnly(null, true)).toBe(true)
    expect(composerLockReadOnly(null, false)).toBe(false)
  })

  it('re-evaluates when a provider subscribe fires', async () => {
    const locked = atom(false)
    registerProvider('live', {
      resolve: () => (locked.get() ? claim() : null),
      subscribe: onChange => locked.listen(onChange)
    })

    const { result } = renderHook(() => useComposerLock('s1'))

    expect(result.current).toBeNull()

    act(() => {
      locked.set(true)
    })

    await waitFor(() => expect(result.current?.readOnly).toBe(true))
  })

  it('unsubscribes on unmount', () => {
    const unsubscribe = vi.fn()

    registerProvider('live', {
      resolve: () => null,
      subscribe: () => unsubscribe
    })

    const { unmount } = renderHook(() => useComposerLock('s1'))

    unmount()

    expect(unsubscribe).toHaveBeenCalledTimes(1)
  })

  it('keeps the locked bar mounted and focused across unrelated re-renders and claim refreshes', () => {
    const label = atom('Follow up')

    registerProvider('inline', {
      resolve: () => ({
        readOnly: true,
        render: () => <button data-testid="lock-btn">{label.get()}</button>
      }),
      subscribe: onChange => label.listen(onChange)
    })

    function Host({ tick }: { tick: number }) {
      const lock = useComposerLock('s1')

      return <div data-tick={tick}>{lock ? <ComposerLockBody render={lock.render} /> : null}</div>
    }

    const { rerender } = render(<Host tick={0} />)
    const button = screen.getByTestId('lock-btn')

    button.focus()
    expect(button.ownerDocument.activeElement).toBe(button)

    rerender(<Host tick={1} />)

    expect(screen.getByTestId('lock-btn')).toBe(button)
    expect(button.ownerDocument.activeElement).toBe(button)

    act(() => {
      label.set('Follow up now')
    })

    expect(screen.getByTestId('lock-btn')).toBe(button)
    expect(button.textContent).toBe('Follow up now')
    expect(button.ownerDocument.activeElement).toBe(button)
  })

  it('re-reads a claim that changed between render and subscribe', async () => {
    let locked = false

    registerProvider('gap', {
      resolve: () => (locked ? claim('Gap') : null),
      subscribe: () => {
        // The update lands before the listener is installed; it emits no event.
        locked = true

        return () => undefined
      }
    })

    const { result } = renderHook(() => useComposerLock('s1'))

    await waitFor(() => expect(result.current?.readOnly).toBe(true))
  })
})

describe('chat composer lock resolution', () => {
  it('keeps a locked claim atomic when a connection notice is active', () => {
    const locked = claim()
    const state = resolveChatComposerLock(locked, { readOnly: false, writable: true }, true)

    expect(state.lockedClaim).toBe(locked)
    expect(state.composerReadOnly).toBe(true)
    expect(state.transcriptReadOnly).toBe(true)
    expect(state.writable).toBe(false)
  })

  it('keeps the composer writable without a lock claim or free-tier stop even with a notice', () => {
    const state = resolveChatComposerLock(null, { readOnly: false, writable: true }, true)

    expect(state.lockedClaim).toBeNull()
    expect(state.composerReadOnly).toBe(false)
    expect(state.transcriptReadOnly).toBe(true)
    expect(state.writable).toBe(true)
  })

  it('lets a free-tier hard stop win over a plugin claim', () => {
    const locked = claim()
    const state = resolveChatComposerLock(locked, { readOnly: true, writable: false }, false)

    expect(state.lockedClaim).toBeNull()
    expect(state.composerReadOnly).toBe(true)
    expect(state.transcriptReadOnly).toBe(true)
    expect(state.writable).toBe(false)
  })
})
