import { act, cleanup, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { registry } from '@/contrib/registry'

import { STATUS_STACK_AREAS, type StatusStackRowContribution } from '../contrib'

import { subscribeStatusRows } from './sections'

import { ComposerStatusStack } from './index'

const disposers: (() => void)[] = []

const contribute = (id: string, data: unknown, source = 'plugin:questions') =>
  disposers.push(registry.register({ area: STATUS_STACK_AREAS.rows, data, id, source }))

const stack = (sessionId: null | string, queue: ReactNode = null) =>
  render(
    <MemoryRouter>
      <ComposerStatusStack queue={queue} sessionId={sessionId} />
    </MemoryRouter>
  )

afterEach(() => {
  cleanup()
  disposers.splice(0).forEach(dispose => dispose())
})

describe('statusStack.rows', () => {
  it('renders a present row above the queue inside the status card', () => {
    contribute('questions', {
      present: () => true,
      render: () => <div data-testid="questions-row">Questions row</div>
    } satisfies StatusStackRowContribution)
    const view = stack('owner', <div data-testid="queue-row">queued</div>)

    const row = screen.getByTestId('questions-row')
    const queue = screen.getByTestId('queue-row')

    expect(view.container.querySelector('[data-slot="composer-status-stack"]')).not.toBeNull()
    expect(row.compareDocumentPosition(queue) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('passes this composer session to both present() and render()', () => {
    contribute('questions', {
      present: (sessionId: null | string) => sessionId === 's-a',
      render: ({ sessionId }: { sessionId: null | string }) => <div data-testid="questions-row">{sessionId}</div>
    } satisfies StatusStackRowContribution)

    const first = stack('s-a')
    expect(screen.getByTestId('questions-row').textContent).toBe('s-a')
    first.unmount()

    for (const other of ['s-b', null]) {
      const view = stack(other)
      expect(view.container.querySelector('[data-slot="composer-status-stack"]')).toBeNull()
      expect(screen.queryByTestId('questions-row')).toBeNull()
      view.unmount()
    }
  })

  it('adds no card and no leftover section when present() is false', () => {
    contribute('questions', {
      present: () => false,
      render: () => <div data-testid="questions-row">Questions row</div>
    } satisfies StatusStackRowContribution)
    const view = stack('owner')

    expect(screen.queryByTestId('questions-row')).toBeNull()
    expect(view.container.querySelector('[data-slot="composer-status-stack"]')).toBeNull()
    expect(view.container.querySelector('[data-slot="status-stack-section"]')).toBeNull()
  })

  it('keeps the queue card intact when the contributed row is absent', () => {
    contribute('questions', {
      present: () => false,
      render: () => <div data-testid="questions-row">Questions row</div>
    } satisfies StatusStackRowContribution)
    const view = stack('owner', <div data-testid="queue-row">queued</div>)

    expect(screen.queryByTestId('questions-row')).toBeNull()
    expect(screen.getByTestId('queue-row')).toBeTruthy()
    expect(view.container.querySelectorAll('[data-slot="status-stack-section"]')).toHaveLength(1)
  })

  it('contains a contribution whose present() throws without dropping its neighbours', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})

    contribute('broken', {
      present: () => {
        throw new Error('boom')
      },
      render: () => <div data-testid="broken-row">Broken</div>
    } satisfies StatusStackRowContribution)
    contribute('questions', {
      present: () => true,
      render: () => <div data-testid="questions-row">Questions row</div>
    } satisfies StatusStackRowContribution)
    stack('owner')

    expect(screen.queryByTestId('broken-row')).toBeNull()
    expect(screen.getByTestId('questions-row')).toBeTruthy()
    consoleError.mockRestore()
  })

  it('contains a render() that throws without crashing the card or its siblings', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})

    contribute('broken', {
      present: () => true,
      render: () => {
        throw new Error('boom')
      }
    } satisfies StatusStackRowContribution)
    contribute('questions', {
      present: () => true,
      render: () => <div data-testid="questions-row">Questions row</div>
    } satisfies StatusStackRowContribution)
    const view = stack('owner', <div data-testid="queue-row">queued</div>)

    expect(view.container.querySelector('[data-slot="composer-status-stack"]')).not.toBeNull()
    expect(screen.getByTestId('questions-row')).toBeTruthy()
    expect(screen.getByTestId('queue-row')).toBeTruthy()
    expect(screen.queryByText('boom')).toBeNull()
    consoleError.mockRestore()
  })

  it('appears when the row subscribes to its own change, without re-registering', () => {
    let claimed = false
    let listener: (() => void) | null = null

    contribute('questions', {
      present: () => claimed,
      render: () => <div data-testid="questions-row">Questions row</div>,
      subscribe: (onChange: () => void) => {
        listener = onChange

        return () => {
          listener = null
        }
      }
    } satisfies StatusStackRowContribution)
    const view = stack('owner')

    expect(view.container.querySelector('[data-slot="composer-status-stack"]')).toBeNull()

    act(() => {
      claimed = true
      listener?.()
    })

    expect(screen.getByTestId('questions-row')).toBeTruthy()

    act(() => {
      claimed = false
      listener?.()
    })

    expect(view.container.querySelector('[data-slot="composer-status-stack"]')).toBeNull()
  })

  it('tears down subscriptions for contributions sharing an id under different sources', () => {
    const offAlpha = vi.fn()
    const offBeta = vi.fn()
    const getArea = vi.spyOn(registry, 'getArea').mockReturnValue([
      {
        area: STATUS_STACK_AREAS.rows,
        data: {
          present: () => true,
          render: () => <div data-testid="alpha-row">Alpha</div>,
          subscribe: () => offAlpha
        } satisfies StatusStackRowContribution,
        id: 'status-row',
        source: 'plugin:alpha'
      },
      {
        area: STATUS_STACK_AREAS.rows,
        data: {
          present: () => true,
          render: () => <div data-testid="beta-row">Beta</div>,
          subscribe: () => offBeta
        } satisfies StatusStackRowContribution,
        id: 'status-row',
        source: 'plugin:beta'
      }
    ])

    try {
      const offAll = subscribeStatusRows(() => {})

      offAll()
      expect(offAlpha).toHaveBeenCalledTimes(1)
      expect(offBeta).toHaveBeenCalledTimes(1)
    } finally {
      getArea.mockRestore()
    }
  })
})
