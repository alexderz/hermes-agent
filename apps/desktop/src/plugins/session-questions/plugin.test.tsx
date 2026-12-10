import { PALETTE_AREA, ROUTES_AREA, SIDEBAR_NAV_AREA, STATUSBAR_AREAS } from '@hermes/plugin-sdk'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import type { ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { BatchSummary, QuestionRow } from './api'
import {
  type QuestionsContext,
  type QuestionsHost,
  registeredQuestionIds,
  registeredSessionId,
  registerQuestions
} from './plugin'
import {
  $detailId,
  $focusedSession,
  $sessions,
  disposeQuestionsStore,
  resetQuestionsState
} from './store'

interface Registered {
  area: string
  data?: unknown
  id: string
  render?: () => ReactNode
  title?: string
}

const FULL_PANE = 'session-questions:questions'

function question(overrides: Partial<QuestionRow> & { id: string }): QuestionRow {
  return {
    choice_explanations: [],
    choices: [],
    created: 0,
    draft: null,
    explanation: '',
    idempotency_key: null,
    multi_select: false,
    question: 'Which database?',
    recommendation: '',
    safe_receipt: null,
    secret_facts: {},
    secret_kind: '',
    session_id: 's',
    settlement_source: null,
    state: 'open',
    updated: 0,
    ...overrides
  }
}

function setup(rows: QuestionRow[], extra: Record<string, QuestionRow[]> = {}, inFlight: BatchSummary | null = null) {
  const registrations = new Map<string, Registered>()
  const disposers: Array<() => void> = []
  const listeners = new Map<string, Array<(envelope: { payload?: unknown }) => void>>()
  let paneRegistrations = 0
  const bySession: Record<string, QuestionRow[]> = { s: rows, ...extra }
  const allRows = Object.values(bySession).flat()

  let openCounts: Record<string, number> = Object.fromEntries(
    Object.entries(bySession)
      .map(([sid, items]) => [sid, items.length] as const)
      .filter(([, count]) => count > 0)
  )

  const rest = vi.fn(async (path: string, options?: { body?: unknown }) => {
    if (path === '/questions/open-counts') {
      return { counts: openCounts, ok: true }
    }

    if (path === '/questions/list') {
      const body = (options?.body ?? {}) as { session_id?: string }
      const sessionId = body.session_id ?? 's'

      return { in_flight: inFlight, ok: true, questions: bySession[sessionId] ?? [], session_id: sessionId }
    }

    if (path.endsWith('/get')) {
      const id = decodeURIComponent(path.slice('/questions/'.length, -'/get'.length))

      return { ok: true, question: allRows.find(row => row.id === id) ?? rows[0] }
    }

    return { ok: true }
  })

  const ctx: QuestionsContext = {
    onDispose: fn => void disposers.push(fn),
    onEvent: (name, handler) => {
      const list = listeners.get(name) ?? []

      list.push(handler as (envelope: { payload?: unknown }) => void)
      listeners.set(name, list)

      return () => {
        const next = listeners.get(name)?.filter(fn => fn !== handler)

        if (next) {
          listeners.set(name, next)
        }
      }
    },
    register: contribution => {
      const key = `${contribution.area}\u0000${contribution.id}`

      if (contribution.area === 'panes') {
        paneRegistrations += 1
      }

      registrations.set(key, contribution as Registered)

      return () => registrations.delete(key)
    },
    rest: rest as unknown as QuestionsContext['rest']
  }

  const navigate = vi.fn()
  const openSession = vi.fn()
  const focusedSessionId = atom<null | string>(null)
  const gateway = atom('open')
  const paneVisible = atom(false)
  const revealPane = vi.fn()
  const togglePane = vi.fn()
  const undismissPane = vi.fn()

  const hostAdapter: QuestionsHost = {
    focusedSessionId,
    gateway,
    navigate,
    openSession,
    paneVisibility: () => paneVisible,
    request: vi.fn(),
    revealPane,
    togglePane,
    undismissPane
  }

  const controller = registerQuestions(ctx, hostAdapter)

  return {
    controller,
    disposed: () => disposers.length,
    emitEvent: (name: string, payload?: unknown) => {
      for (const handler of listeners.get(name) ?? []) {
        handler({ payload })
      }
    },
    focusedSessionId,
    navigate,
    openSession,
    paneRegistrations: () => paneRegistrations,
    paneVisible,
    registrations,
    rest,
    revealPane,
    setOpenCounts: (next: Record<string, number>) => {
      openCounts = next
    },
    togglePane,
    undismissPane
  }
}

afterEach(() => {
  cleanup()
  disposeQuestionsStore()
  vi.clearAllMocks()
})

interface ChipData {
  render: (props: ChipProps) => ReactNode
  tools: string[]
}

interface ChipProps {
  args: Record<string, unknown>
  fallback: ReactNode
  result: unknown
  sessionId: null | string
  toolCallId: string
  toolName: string
}

interface TitlebarData {
  active?: boolean
  badge?: number
  hidden?: boolean
  id: string
  label: string
  onSelect?: () => void
}

function StatusProbe({
  data,
  sessionId
}: {
  data: { render: (props: { sessionId: null | string }) => ReactNode }
  sessionId: null | string
}) {
  const node = data.render({ sessionId })

  return <>{node}</>
}

function ChipProbe({ data, props }: { data: ChipData; props: ChipProps }) {
  const node = data.render(props)

  return <>{node}</>
}

describe('register', () => {
  it('registers the pane and its openers only while the session has something to show', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    expect(env.registrations.has('statusStack.rows\u0000status-row')).toBe(true)
    expect(env.registrations.has('transcript.toolCards\u0000register-chip')).toBe(true)
    expect(env.registrations.has('titleBar.right\u0000titlebar')).toBe(false)
    expect(env.registrations.has('titleBar.tools.right\u0000titlebar')).toBe(true)
    expect(env.registrations.has('panes\u0000questions')).toBe(false)

    const idleTitlebar = (env.registrations.get('titleBar.tools.right\u0000titlebar')?.data ?? {}) as TitlebarData

    expect(idleTitlebar.hidden).toBe(true)
    expect(idleTitlebar.badge).toBeUndefined()

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    expect(env.revealPane).not.toHaveBeenCalled()
    expect(env.undismissPane).toHaveBeenCalledWith(FULL_PANE)
    expect(env.paneRegistrations()).toBe(1)

    const titlebar = (env.registrations.get('titleBar.tools.right\u0000titlebar')?.data ?? {}) as TitlebarData

    expect(titlebar.hidden).toBe(false)
    expect(titlebar.badge).toBe(1)
    expect(titlebar.active).toBe(false)
    expect(titlebar.label).toBe('Questions')

    titlebar.onSelect?.()
    expect(env.togglePane).toHaveBeenCalledWith(FULL_PANE)
    expect(env.revealPane).not.toHaveBeenCalled()

    const pane = env.registrations.get('panes\u0000questions')

    // The contribution's data is opaque to the registry; this test reads the pane chrome it wrote.
    const data = (pane?.data ?? {}) as {
      collapsible: boolean
      dock: { enforce?: boolean; pane: string; pos: string }
      narrowRevealWhenHidden: boolean
      placement: string
      tabLead?: () => ReactNode
      tabTitleText: () => string
      toolPanel?: boolean
    }

    expect(data.placement).toBe('right')
    expect(data.collapsible).toBe(true)
    expect(data.narrowRevealWhenHidden).toBe(true)
    expect(data.dock).toEqual({ enforce: true, pane: 'files', pos: 'center' })
    expect(data.toolPanel).toBe(true)
    expect(typeof data.tabLead).toBe('function')
    expect(data.tabTitleText()).toBe('Questions, 1 open')

    // The row's payload is read the same way the status stack reads it.
    const status = (env.registrations.get('statusStack.rows\u0000status-row')?.data ?? {}) as {
      present: (sessionId: null | string) => boolean
    }

    expect(status.present('s')).toBe(true)
    expect(status.present(null)).toBe(false)

    act(() =>
      $sessions.set({
        ...$sessions.get(),
        s: { ...$sessions.get().s, rows: [question({ draft: 'A', id: 'q1' })] }
      })
    )
    expect(env.paneRegistrations()).toBe(1)
  })

  it('disposes the pane at zero once it is closed, and clears a remembered Close on a new question', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    act(() => $sessions.set({ s: { batchForQuestion: {}, batches: {}, inFlight: null, rows: [], status: 'ready' } }))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(false))

    env.paneVisible.set(true)
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    env.paneVisible.set(false)
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(false))
  })

  it('opens the pane on the list from the status row and titlebar', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    const status = (env.registrations.get('statusStack.rows\u0000status-row')?.data ?? {}) as {
      render: (props: { sessionId: null | string }) => ReactNode
    }

    render(<StatusProbe data={status} sessionId="s" />)
    screen.getByRole('button', { name: /Questions/ }).click()

    expect(env.revealPane).toHaveBeenCalledWith(FULL_PANE)
    expect($detailId.get()).toBeNull()
  })

  it('opens the register chip on the first registered question', async () => {
    resetQuestionsState()
    const rows = [question({ id: 'q-a' }), question({ id: 'q-b' })]
    const env = setup(rows)

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    const chip = (env.registrations.get('transcript.toolCards\u0000register-chip')?.data ?? {}) as ChipData

    expect(chip.tools).toEqual(['session_question_register'])
    expect(registeredQuestionIds(JSON.stringify({ ok: true, questions: [{ id: 'q-a' }, { id: 'q-b' }] }))).toEqual([
      'q-a',
      'q-b'
    ])

    render(
      <ChipProbe
        data={chip}
        props={{
          args: {},
          fallback: <span>fallback</span>,
          result: JSON.stringify({ ok: true, questions: [{ id: 'q-a' }, { id: 'q-b' }] }),
          sessionId: 's',
          toolCallId: 'call-1',
          toolName: 'session_question_register'
        }}
      />
    )

    expect(screen.getByText('Registered 2 questions on this session')).toBeTruthy()
    screen.getByRole('button', { name: 'Open pane' }).click()

    expect(env.revealPane).toHaveBeenCalledWith(FULL_PANE)
    expect($detailId.get()).toBe('q-a')
  })

  it('keeps a sent batch out of the row, badge, and pane presence', async () => {
    resetQuestionsState()

    const sent: BatchSummary = {
      id: 'b-sent',
      native_outcome: '',
      native_status: 'started',
      question_ids: [],
      refusal: null,
      state: 'accepted'
    }

    const env = setup([], {}, sent)

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect($sessions.get().s?.status).toBe('ready'))

    const status = (env.registrations.get('statusStack.rows\u0000status-row')?.data ?? {}) as {
      present: (sessionId: null | string) => boolean
    }

    const titlebar = (env.registrations.get('titleBar.tools.right\u0000titlebar')?.data ?? {}) as TitlebarData

    expect(status.present('s')).toBe(false)
    expect(titlebar.hidden).toBe(true)
    expect(env.registrations.has('panes\u0000questions')).toBe(false)

    env.paneVisible.set(true)
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    env.paneVisible.set(false)
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(false))
  })

  it('switches to a foreign tile session before opening its list', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })], { t: [question({ id: 'q-t', session_id: 't' })] })

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    const status = (env.registrations.get('statusStack.rows\u0000status-row')?.data ?? {}) as {
      present: (sessionId: null | string) => boolean
      render: (props: { sessionId: null | string }) => ReactNode
    }

    expect(status.present('t')).toBe(false)
    await waitFor(() => expect($sessions.get().t?.status).toBe('ready'))

    render(<StatusProbe data={status} sessionId="t" />)
    screen.getByRole('button', { name: /Questions/ }).click()

    expect($focusedSession.get()).toBe('t')
    await waitFor(() => expect(env.revealPane).toHaveBeenCalledWith(FULL_PANE))
  })

  it('opens a foreign chip on its own session and question', async () => {
    resetQuestionsState()
    const env = setup([], { t: [question({ id: 'q-t', session_id: 't' })] })

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect($sessions.get().s?.status).toBe('ready'))

    const chip = (env.registrations.get('transcript.toolCards\u0000register-chip')?.data ?? {}) as ChipData
    const result = JSON.stringify({ ok: true, questions: [{ id: 'q-t' }], session_id: 't' })

    expect(registeredSessionId(result)).toBe('t')

    render(
      <ChipProbe
        data={chip}
        props={{
          args: {},
          fallback: <span>fallback</span>,
          result,
          sessionId: 't',
          toolCallId: 'call-1',
          toolName: 'session_question_register'
        }}
      />
    )

    screen.getByRole('button', { name: 'Open pane' }).click()

    expect($focusedSession.get()).toBe('t')
    expect($detailId.get()).toBe('q-t')
    expect(env.revealPane).toHaveBeenCalledWith(FULL_PANE)
  })

  it('registers a sidebar leading marker that tracks open-question counts across sessions', async () => {
    resetQuestionsState()

    const env = setup([question({ id: 'q1' })], {
      bg: [question({ id: 'q2', session_id: 'bg' }), question({ id: 'q3', session_id: 'bg' })]
    })

    const slot = env.registrations.get('sessionRow.leading\u0000sidebar-marker')

    expect(slot).toBeTruthy()
    const renderSlot = (slot!.data as { render: (props: { sessionId: string }) => ReactNode }).render

    function MarkerProbe({ sessionId }: { sessionId: string }) {
      return <>{renderSlot({ sessionId })}</>
    }

    const { rerender } = render(<MarkerProbe sessionId="s" />)

    await waitFor(() => expect(screen.getByTestId('session-questions-marker')).toBeTruthy())
    expect(screen.getByTestId('session-questions-marker').getAttribute('aria-label')).toBe('1 open question')
    expect(screen.getByTestId('session-questions-marker').textContent).toBe('')

    rerender(<MarkerProbe sessionId="bg" />)
    expect(screen.getByTestId('session-questions-marker').getAttribute('aria-label')).toBe('2 open questions')
    expect(screen.getByTestId('session-questions-marker').textContent).toBe('2')

    rerender(<MarkerProbe sessionId="empty" />)
    expect(screen.queryByTestId('session-questions-marker')).toBeNull()

    env.setOpenCounts({ empty: 3 })
    act(() => env.emitEvent('plugin.session-questions.questions.open_counts_changed', { session_id: 'empty' }))

    await waitFor(() => expect(screen.getByTestId('session-questions-marker').textContent).toBe('3'))
    expect(screen.getByTestId('session-questions-marker').getAttribute('aria-label')).toBe('3 open questions')
  })

  it('keeps the titlebar toggle visible and offers a Close button while open at zero questions', async () => {
    resetQuestionsState()
    const env = setup([])

    act(() => env.focusedSessionId.set('s'))
    await waitFor(() => expect($sessions.get().s?.status).toBe('ready'))

    const hiddenTool = (env.registrations.get('titleBar.tools.right\u0000titlebar')?.data ?? {}) as TitlebarData

    expect(hiddenTool.hidden).toBe(true)

    act(() => env.paneVisible.set(true))
    await waitFor(() => expect(env.registrations.has('panes\u0000questions')).toBe(true))

    const openTool = (env.registrations.get('titleBar.tools.right\u0000titlebar')?.data ?? {}) as TitlebarData

    expect(openTool.hidden).toBe(false)
    expect(openTool.active).toBe(true)

    const pane = env.registrations.get('panes\u0000questions')
    const renderPane = pane?.render

    expect(renderPane).toBeTruthy()
    render(renderPane?.())
    expect(screen.getByText('No open questions')).toBeTruthy()
    screen.getByRole('button', { name: 'Close' }).click()
    expect(env.togglePane).toHaveBeenCalledWith(FULL_PANE)
  })

  it('registers the Hermes-wide Questions page and left sidebar nav link only', () => {
    resetQuestionsState()

    const env = setup([question({ id: 'q1' })], {
      bg: [question({ id: 'q2', session_id: 'bg' })]
    })

    expect(env.registrations.has(`${ROUTES_AREA}\u0000page`)).toBe(true)
    expect(env.registrations.get(`${ROUTES_AREA}\u0000page`)?.data).toEqual({ path: '/questions' })
    expect(env.registrations.get(`${SIDEBAR_NAV_AREA}\u0000nav`)?.data).toEqual({
      codicon: 'comment-discussion',
      label: 'Questions',
      path: '/questions'
    })
    expect(env.registrations.has(`${PALETTE_AREA}\u0000open-all`)).toBe(false)
    expect(env.registrations.has(`${STATUSBAR_AREAS.right}\u0000count`)).toBe(false)
  })

  it('subscribes the status-stack row lazily without firing synchronously on attach', () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    const status = (env.registrations.get('statusStack.rows\u0000status-row')?.data ?? {}) as {
      subscribe: (onChange: () => void) => () => void
    }

    const onChange = vi.fn()
    const off = status.subscribe(onChange)

    expect(onChange).not.toHaveBeenCalled()

    act(() => {
      $sessions.set({
        ...$sessions.get(),
        s: { batchForQuestion: {}, batches: {}, inFlight: null, rows: [question({ id: 'q1' })], status: 'ready' }
      })
    })

    expect(onChange).toHaveBeenCalledTimes(1)

    off()

    act(() => {
      $sessions.set({
        ...$sessions.get(),
        s: { batchForQuestion: {}, batches: {}, inFlight: null, rows: [], status: 'ready' }
      })
    })

    expect(onChange).toHaveBeenCalledTimes(1)
  })
})
