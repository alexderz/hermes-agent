import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { $subagentsBySession, upsertSubagent } from '@/store/subagents'

import { SubagentSection } from './subagent-section'

import { ComposerStatusStack } from './index'

vi.mock('@/lib/use-enter-animation', () => ({ useEnterAnimation: () => undefined }))

vi.stubGlobal(
  'ResizeObserver',
  class {
    disconnect() {}
    observe() {}
    unobserve() {}
  }
)

it('does not time a queued task seeded with an event timestamp when switching chats', () => {
  const seed = { goal: 'Still waiting', id: 'parked', startedAt: Date.now() - 65000, status: 'queued' as const }
  const { container } = render(
    <MemoryRouter>
      <SubagentSection defaultCollapsed={false} seedCount={1} seedTasks={[seed]} sessionId={null} />
    </MemoryRouter>
  )
  expect(screen.getByText('Still waiting')).toBeTruthy()
  expect(container.textContent).not.toMatch(/\d+:\d\d/)
})

afterEach(() => {
  cleanup()
  $subagentsBySession.set({})
})

it('shows live work only from the composer session and keeps it hidden after collapse and progress', () => {
  for (let i = 0; i < 5; i++) {
    upsertSubagent('owner', { subagent_id: `child-${i}`, goal: `Task ${i}`, status: i ? 'queued' : 'running' })
  }

  upsertSubagent('other-profile', { subagent_id: 'foreign', goal: 'Private foreign task' })
  upsertSubagent('owner', { subagent_id: 'child-0', text: 'Reading actual source' }, false, 'subagent.progress')

  const view = render(
    <MemoryRouter initialEntries={['/settings']}>
      <ComposerStatusStack queue={null} sessionId="owner" />
    </MemoryRouter>
  )

  expect(screen.queryByText('Task 0')).toBeNull()
  expect(screen.queryByText('Private foreign task')).toBeNull()
  const header = screen.getByRole('button', { name: /5 Subagents/ })
  fireEvent.click(header)
  expect(screen.getByText('Task 0')).toBeTruthy()
  expect(screen.getByText('Reading actual source')).toBeTruthy()
  fireEvent.click(header)
  expect(screen.queryByText('Task 0')).toBeNull()
  expect(screen.queryByText('Task 4')).toBeNull()
  expect(header.getAttribute('aria-expanded')).toBe('false')
  act(() => upsertSubagent('owner', { subagent_id: 'child-0', text: 'More progress' }, false, 'subagent.progress'))
  expect(screen.queryByText('Task 0')).toBeNull()
  fireEvent.click(header)
  expect(screen.getByText('Task 0')).toBeTruthy()
  expect(screen.getByText('Task 4')).toBeTruthy()
  expect(screen.getByText('More progress')).toBeTruthy()
  view.rerender(
    <MemoryRouter initialEntries={['/settings']}>
      <ComposerStatusStack queue={null} sessionId="empty" />
    </MemoryRouter>
  )
  expect(screen.queryByText('Task 0')).toBeNull()
})

it('collapses a single worker and its selected detail using the caret, preserving the steering draft', () => {
  upsertSubagent('owner', { subagent_id: 'child', goal: 'Single task' })

  const view = render(
    <MemoryRouter initialEntries={['/settings']}>
      <ComposerStatusStack queue={null} sessionId="owner" />
    </MemoryRouter>
  )

  fireEvent.click(screen.getByRole('button', { name: /1 Subagent/ }))
  fireEvent.click(screen.getByRole('button', { name: /Single task/ }))
  expect(view.container.querySelector('[data-slot="composer-subagent-detail"]')).toBeTruthy()
  const draft = screen.getByRole('textbox')
  fireEvent.change(draft, { target: { value: 'Keep this draft' } })
  const header = screen.getByRole('button', { name: /1 Subagent/ })
  fireEvent.click(header.firstElementChild!)
  expect(screen.queryByText('Single task')).toBeNull()
  expect(view.container.querySelector('[data-slot="composer-subagent-detail"]')).toBeNull()
  expect(header.getAttribute('aria-expanded')).toBe('false')
  fireEvent.click(header)
  expect(view.container.querySelector('[data-slot="composer-subagent-detail"]')).toBeTruthy()
  expect((screen.getByRole('textbox') as HTMLInputElement).value).toBe('Keep this draft')
})

it('retires the live frame only after every child settles, without depending on the parent busy state', () => {
  upsertSubagent('owner', { subagent_id: 'child', goal: 'Live task' })
  render(
    <MemoryRouter initialEntries={['/settings']}>
      <ComposerStatusStack queue={null} sessionId="owner" />
    </MemoryRouter>
  )
  fireEvent.click(screen.getByRole('button', { name: /1 Subagent/ }))
  expect(screen.getByText('Live task')).toBeTruthy()
  act(() => upsertSubagent('owner', { subagent_id: 'child', status: 'completed' }, false, 'subagent.complete'))
  expect(screen.queryByText('Live task')).toBeNull()
})

it('shows formatted model label before activity text in the compact row and preserves raw model in title', () => {
  upsertSubagent('owner', {
    subagent_id: 'm1',
    goal: 'Audit auth',
    model: 'openai/gpt-6.1-sol-900k',
    status: 'running'
  })
  upsertSubagent('owner', { subagent_id: 'm1', text: 'Reading actual source' }, false, 'subagent.progress')
  upsertSubagent('owner', {
    subagent_id: 'm2',
    goal: 'Check config',
    model: 'gemini-4-neon',
    status: 'running'
  })
  upsertSubagent('owner', {
    subagent_id: 'm3',
    goal: 'Queued job',
    model: 'deepseek-v4.1-flash-1017',
    status: 'queued'
  })

  const view = render(
    <MemoryRouter initialEntries={['/settings']}>
      <ComposerStatusStack queue={null} sessionId="owner" />
    </MemoryRouter>
  )

  fireEvent.click(screen.getByRole('button', { name: /3 Subagents/ }))

  const models = Array.from(view.container.querySelectorAll('[data-slot="subagent-model"]'))
  expect(models).toHaveLength(3)

  expect(models[0]?.textContent).toBe('GPT-6.1-sol-900k')
  expect(models[0]?.getAttribute('title')).toBe('openai/gpt-6.1-sol-900k')
  expect(models[0]?.parentElement?.textContent).toBe('GPT-6.1-sol-900k · Reading actual source')

  expect(models[1]?.textContent).toBe('Gemini 4 Neon')
  expect(models[1]?.getAttribute('title')).toBe('gemini-4-neon')
  expect(models[1]?.parentElement?.textContent).toBe('Gemini 4 Neon')

  expect(models[2]?.textContent).toBe('DeepSeek V4.1 Flash 1017')
  expect(models[2]?.getAttribute('title')).toBe('deepseek-v4.1-flash-1017')
  expect(models[2]?.parentElement?.textContent).toBe('DeepSeek V4.1 Flash 1017 · Queued')

  fireEvent.click(screen.getByRole('button', { name: /Check config/ }))

  const detailModel = view.container.querySelector(
    '[data-slot="composer-subagent-detail"] [data-slot="subagent-model"]'
  )

  expect(detailModel?.textContent).toBe('Gemini 4 Neon')
  expect(detailModel?.getAttribute('title')).toBe('gemini-4-neon')
})

it('omits model label and dangling separator in the compact row when model is missing or blank', () => {
  upsertSubagent('owner', { subagent_id: 'no-model', goal: 'Unassigned task', status: 'running' })
  upsertSubagent('owner', { subagent_id: 'no-model', text: 'Scanning files' }, false, 'subagent.progress')
  upsertSubagent('owner', { subagent_id: 'blank-model', goal: 'Whitespace task', model: '   ', status: 'running' })

  const view = render(
    <MemoryRouter initialEntries={['/settings']}>
      <ComposerStatusStack queue={null} sessionId="owner" />
    </MemoryRouter>
  )

  fireEvent.click(screen.getByRole('button', { name: /2 Subagents/ }))

  expect(view.container.querySelector('[data-slot="subagent-model"]')).toBeNull()
  expect(screen.getByText('Scanning files').textContent).toBe('Scanning files')
  expect(screen.getByText('Waiting for activity').textContent).toBe('Waiting for activity')
  expect(screen.queryByText(/No model/)).toBeNull()
})

it('reveals a truncated subagent goal on hover without disturbing the row', () => {
  vi.useFakeTimers()

  try {
    const goal = 'A subagent goal long enough that the composer rail has to ellipsize it'

    upsertSubagent('owner', { goal, status: 'running', subagent_id: 'child-long' })

    render(
      <MemoryRouter initialEntries={['/settings']}>
        <ComposerStatusStack queue={null} sessionId="owner" />
      </MemoryRouter>
    )

    fireEvent.click(screen.getByRole('button', { name: /1 Subagent/ }))

    const goalEl = screen.getByText(goal)

    Object.defineProperty(goalEl, 'scrollWidth', { configurable: true, value: 520 })
    Object.defineProperty(goalEl, 'clientWidth', { configurable: true, value: 180 })

    act(() => {
      fireEvent.pointerEnter(goalEl)
      vi.advanceTimersByTime(400)
    })

    expect(screen.getByRole('tooltip').textContent).toContain(goal)

    // The row is still the activation target under the title's tip.
    fireEvent.click(goalEl)
    expect(screen.getByRole('textbox')).toBeTruthy()
  } finally {
    vi.useRealTimers()
  }
})
