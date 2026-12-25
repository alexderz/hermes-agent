// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { SubagentNode } from '@/store/subagents'

import { SubagentRow } from './index'

vi.mock('@/lib/use-enter-animation', () => ({ useEnterAnimation: () => undefined }))

vi.stubGlobal(
  'ResizeObserver',
  class {
    disconnect() {}
    observe() {}
    unobserve() {}
  }
)

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function makeNode(overrides: Partial<SubagentNode> = {}): SubagentNode {
  return {
    children: [],
    filesRead: [],
    filesWritten: [],
    goal: 'Investigate long multi-line goal\nwith extra details\nthat would push metadata off screen',
    id: 'worker-1',
    parentId: null,
    startedAt: 100_000,
    status: 'running',
    stream: [],
    taskCount: 1,
    taskIndex: 0,
    updatedAt: 100_000,
    ...overrides
  }
}

it('renders formatted model label and subtitle metadata above the goal with raw model in title', () => {
  const node = makeNode({
    durationSeconds: 17,
    inputTokens: 1200,
    model: 'gemini-4-neon',
    outputTokens: 300,
    toolCount: 4
  })

  const view = render(<SubagentRow node={node} nowMs={105_000} />)

  const modelEl = view.container.querySelector('[data-slot="subagent-model"]')
  const subtitleEl = view.container.querySelector('[data-slot="subagent-subtitle"]')
  const goalEl = view.container.querySelector('[data-slot="subagent-goal"]')

  expect(modelEl?.textContent).toBe('Gemini 4 Neon')
  expect(modelEl?.getAttribute('title')).toBe('gemini-4-neon')
  expect(subtitleEl?.getAttribute('title')).toBe('gemini-4-neon')
  expect(subtitleEl?.textContent).toBe('Gemini 4 Neon · 17.0s · 4 tools · 1.5k tok · updated 5s ago')
  expect(goalEl?.textContent).toBe(node.goal)
  expect(
    Boolean(subtitleEl && goalEl && subtitleEl.compareDocumentPosition(goalEl) & Node.DOCUMENT_POSITION_FOLLOWING)
  ).toBe(true)
})

it('omits model label and dangling separator in SubagentRow when model is absent or blank', () => {
  const node = makeNode({
    durationSeconds: 12,
    model: '   ',
    status: 'completed',
    toolCount: 2
  })

  const view = render(<SubagentRow node={node} nowMs={100_000} />)

  const subtitleEl = view.container.querySelector('[data-slot="subagent-subtitle"]')
  const goalEl = view.container.querySelector('[data-slot="subagent-goal"]')

  expect(view.container.querySelector('[data-slot="subagent-model"]')).toBeNull()
  expect(subtitleEl?.getAttribute('title')).toBeNull()
  expect(subtitleEl?.textContent).toBe('12.0s · 2 tools · updated now')
  expect(subtitleEl?.textContent).not.toContain('No model')
  expect(
    Boolean(subtitleEl && goalEl && subtitleEl.compareDocumentPosition(goalEl) & Node.DOCUMENT_POSITION_FOLLOWING)
  ).toBe(true)
})

it('shows a parked child without a duration and starts its clock only on admission', () => {
  vi.stubGlobal('matchMedia', () => ({ matches: true }))
  const now = Date.now()
  const node: SubagentNode = {
    id: 'waiting',
    parentId: null,
    goal: 'Check the change',
    status: 'queued',
    taskCount: 3,
    taskIndex: 2,
    startedAt: now - 9000,
    updatedAt: now,
    children: [],
    stream: [],
    filesRead: [],
    filesWritten: []
  }
  const view = render(<SubagentRow node={node} nowMs={now} />)
  const timer = () => view.container.querySelector('[data-slot="activity-timer"]')

  expect(timer()).toBeNull()
  expect(view.container.textContent).not.toContain('9.0s')
  expect(view.getByRole('img', { name: 'Queued' })).toBeTruthy()
  view.rerender(<SubagentRow node={{ ...node, startedAt: Date.now(), status: 'running' }} nowMs={now} />)
  expect(timer()?.textContent).toBe('0s')
  view.unmount()
})
