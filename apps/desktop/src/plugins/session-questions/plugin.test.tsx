import { PALETTE_AREA, ROUTES_AREA, SIDEBAR_NAV_AREA, STATUSBAR_AREAS } from '@hermes/plugin-sdk'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import type { ReactNode } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { BatchSummary, QuestionRow } from './api'
import { QuestionsPane } from './pane'
import {
  type QuestionsContext,
  type QuestionsHost,
  registeredQuestionIds,
  registeredSessionId,
  registerQuestions
} from './plugin'
import {
  $conflict,
  $detailId,
  $focusedSession,
  $includes,
  $localDrafts,
  $notice,
  $press,
  $sessions,
  captureSecret,
  disposeQuestionsStore,
  openQuestion,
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
  const focusedStoredSessionId = atom<null | string>(null)
  const gateway = atom('open')
  const paneVisible = atom(false)
  const profile = atom('default')
  const request = vi.fn()
  const revealPane = vi.fn()
  const togglePane = vi.fn()
  const undismissPane = vi.fn()

  const hostAdapter: QuestionsHost = {
    focusedSessionId,
    focusedStoredSessionId,
    gateway,
    navigate,
    openSession,
    paneVisibility: () => paneVisible,
    profile,
    request,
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
    focusedStoredSessionId,
    navigate,
    openSession,
    paneRegistrations: () => paneRegistrations,
    paneVisible,
    profile,
    registrations,
    request,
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

  it('keeps an open question detail across runtime flicker, rebind, and question events', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))

    act(() => openQuestion('q1'))
    expect($detailId.get()).toBe('q1')

    act(() => {
      env.focusedSessionId.set(null)
      env.focusedSessionId.set('runtime-s')
    })
    expect($detailId.get()).toBe('q1')

    act(() => {
      env.focusedStoredSessionId.set(null)
      env.focusedStoredSessionId.set('stored-s')
    })
    expect($detailId.get()).toBe('q1')

    act(() => env.focusedSessionId.set('runtime-s-rebuilt'))
    expect($detailId.get()).toBe('q1')

    act(() => env.emitEvent('plugin.session-questions.questions.registered', { session_id: 'runtime-s-rebuilt' }))
    await waitFor(() => expect(env.rest).toHaveBeenCalled())
    expect($detailId.get()).toBe('q1')
  })

  it('closes an open question detail on a real stored-session switch', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })], {
      'runtime-other': [question({ id: 'q-other', session_id: 'runtime-other' })]
    })

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    act(() => openQuestion('q1'))

    act(() => {
      env.focusedStoredSessionId.set('stored-other')
      env.focusedSessionId.set('runtime-other')
    })

    expect($detailId.get()).toBeNull()
    expect($focusedSession.get()).toBe('runtime-other')
  })

  function paintChatA() {
    act(() => openQuestion('q1'))
    $includes.set(new Set(['q1']))
    $conflict.set(['Which database?'])
    $notice.set('nothing-sent')
    $press.set({ id: 'press-1', questionIds: ['q1'], state: 'unknown' })
    $localDrafts.set({ q1: 'half typed' })
  }

  function expectChatACleared() {
    expect($focusedSession.get()).toBeNull()
    expect($detailId.get()).toBeNull()
    expect($includes.get().size).toBe(0)
    expect($conflict.get()).toBeNull()
    expect($notice.get()).toBeNull()
    expect($press.get()).toBeNull()
  }

  it('clears the previous chat before the resume runtime-null gap, then loads the next chat', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })], {
      'runtime-b': [question({ id: 'q-b', question: 'Chat B?', session_id: 'runtime-b' })]
    })

    act(() => {
      env.focusedStoredSessionId.set('stored-a')
      env.focusedSessionId.set('runtime-a')
    })
    await waitFor(() => expect($sessions.get()['runtime-a']?.status).toBe('ready'))
    paintChatA()

    // Production resumeSession: stored B, then runtime null, then later runtime B.
    act(() => {
      env.focusedStoredSessionId.set('stored-b')
    })
    expectChatACleared()

    act(() => {
      env.focusedSessionId.set(null)
    })
    expectChatACleared()

    act(() => {
      env.focusedSessionId.set('runtime-b')
    })
    expect($focusedSession.get()).toBe('runtime-b')
    expect($detailId.get()).toBeNull()
    expect($includes.get().size).toBe(0)
    expect($press.get()).toBeNull()
    await waitFor(() => expect($sessions.get()['runtime-b']?.rows.map(row => row.id)).toEqual(['q-b']))
  })

  it('binds the next runtime and drops the previous chat on a tile focus switch in either order', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })], {
      'runtime-b': [question({ id: 'q-b', question: 'Chat B?', session_id: 'runtime-b' })]
    })

    act(() => {
      env.focusedStoredSessionId.set('stored-a')
      env.focusedSessionId.set('runtime-a')
    })
    await waitFor(() => expect($sessions.get()['runtime-a']?.status).toBe('ready'))
    paintChatA()

    act(() => {
      env.focusedSessionId.set('runtime-b')
      env.focusedStoredSessionId.set('stored-b')
    })
    expect($focusedSession.get()).toBe('runtime-b')
    expect($detailId.get()).toBeNull()
    expect($includes.get().size).toBe(0)
    expect($press.get()).toBeNull()
    await waitFor(() => expect($sessions.get()['runtime-b']?.status).toBe('ready'))

    env.controller.dispose()
    resetQuestionsState()
    const storedFirst = setup([question({ id: 'q1' })], {
      'runtime-b': [question({ id: 'q-b', question: 'Chat B?', session_id: 'runtime-b' })]
    })

    act(() => {
      storedFirst.focusedStoredSessionId.set('stored-a')
      storedFirst.focusedSessionId.set('runtime-a')
    })
    await waitFor(() => expect($sessions.get()['runtime-a']?.status).toBe('ready'))
    paintChatA()

    act(() => {
      storedFirst.focusedStoredSessionId.set('stored-b')
      storedFirst.focusedSessionId.set('runtime-b')
    })
    expect($focusedSession.get()).toBe('runtime-b')
    expect($detailId.get()).toBeNull()
    expect($includes.get().size).toBe(0)
    expect($press.get()).toBeNull()
  })

  it('keeps focus, detail, includes, press, and drafts across a same-chat runtime flicker', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-a')
      env.focusedSessionId.set('runtime-a1')
    })
    await waitFor(() => expect($sessions.get()['runtime-a1']?.status).toBe('ready'))
    paintChatA()

    act(() => {
      env.focusedSessionId.set(null)
    })
    expect($focusedSession.get()).toBe('runtime-a1')
    expect($detailId.get()).toBe('q1')
    expect($includes.get().has('q1')).toBe(true)
    expect($press.get()?.id).toBe('press-1')
    expect($localDrafts.get().q1).toBe('half typed')

    act(() => {
      env.focusedSessionId.set('runtime-a2')
    })
    expect($focusedSession.get()).toBe('runtime-a2')
    expect($detailId.get()).toBe('q1')
    expect($includes.get().has('q1')).toBe(true)
    expect($press.get()?.id).toBe('press-1')
    expect($localDrafts.get().q1).toBe('half typed')
  })

  it('keeps an open question detail across a transient pane-visibility flicker', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
      env.paneVisible.set(true)
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    act(() => openQuestion('q1'))

    act(() => {
      env.paneVisible.set(false)
      env.paneVisible.set(true)
    })

    expect($detailId.get()).toBe('q1')
  })

  it('closes an open question detail when the pane stays hidden', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
      env.paneVisible.set(true)
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    act(() => openQuestion('q1'))

    act(() => env.paneVisible.set(false))
    await act(async () => {
      await Promise.resolve()
    })

    expect($detailId.get()).toBeNull()
  })

  async function flushMicrotasks(): Promise<void> {
    await act(async () => {
      await Promise.resolve()
    })
  }

  it('clears focus, includes, and the open detail on the production New Chat order', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
      env.paneVisible.set(true)
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    act(() => openQuestion('q1'))
    $includes.set(new Set(['q1']))
    $conflict.set(['Which database?'])
    $notice.set('nothing-sent')
    $press.set({ id: 'press-1', questionIds: ['q1'], state: 'unknown' })

    const pane = env.registrations.get('panes\u0000questions')

    render(pane?.render?.())
    await waitFor(() => expect(screen.getByText('Which database?')).toBeTruthy())
    cleanup()

    // Production: setActiveSessionId(null) then setSelectedStoredSessionId(null).
    act(() => {
      env.focusedSessionId.set(null)
      env.focusedStoredSessionId.set(null)
    })
    await flushMicrotasks()

    expect($detailId.get()).toBeNull()
    expect($focusedSession.get()).toBeNull()
    expect($includes.get().size).toBe(0)
    expect($conflict.get()).toBeNull()
    expect($notice.get()).toBeNull()
    expect($press.get()).toBeNull()

    render(<QuestionsPane />)
    expect(screen.queryByText('Which database?')).toBeNull()
  })

  it('clears focus on New Chat with no detail open, and keeps it across a same-chat runtime gap', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    $includes.set(new Set(['q1']))

    act(() => env.focusedSessionId.set(null))
    expect($focusedSession.get()).toBe('runtime-s')
    expect($includes.get().has('q1')).toBe(true)

    act(() => env.focusedSessionId.set('runtime-s-rebuilt'))
    expect($focusedSession.get()).toBe('runtime-s-rebuilt')
    expect($detailId.get()).toBeNull()

    act(() => {
      env.focusedSessionId.set(null)
      env.focusedStoredSessionId.set(null)
    })
    await flushMicrotasks()

    expect($focusedSession.get()).toBeNull()
    expect($includes.get().size).toBe(0)
  })

  it('does not close a question opened in the same turn as a pane hide', async () => {
    resetQuestionsState()
    const env = setup([question({ id: 'q1' }), question({ id: 'q2', question: 'Second question?' })])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
      env.paneVisible.set(true)
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    act(() => openQuestion('q1'))

    act(() => {
      env.paneVisible.set(false)
      openQuestion('q2')
    })
    await flushMicrotasks()

    expect(env.paneVisible.get()).toBe(false)
    expect($detailId.get()).toBe('q2')

    act(() => env.paneVisible.set(true))
    act(() => openQuestion('q2'))
    act(() => {
      env.paneVisible.set(false)
      openQuestion('q2')
    })
    await flushMicrotasks()

    expect(env.paneVisible.get()).toBe(false)
    expect($detailId.get()).toBe('q2')

    act(() => {
      env.paneVisible.set(true)
    })
    act(() => {
      env.paneVisible.set(false)
      env.controller.openPane('q2')
    })
    await flushMicrotasks()

    expect(env.paneVisible.get()).toBe(false)
    expect(env.revealPane).toHaveBeenCalledWith(FULL_PANE)
    expect($detailId.get()).toBe('q2')
    expect($focusedSession.get()).toBe('runtime-s')
  })

  it('keeps a same-turn openPane for a named session when the chat is left', async () => {
    resetQuestionsState()
    const env = setup([
      question({ id: 'q1' }),
      question({ id: 'q2', question: 'Second question?', session_id: 'other-session' })
    ])

    act(() => {
      env.focusedStoredSessionId.set('stored-s')
      env.focusedSessionId.set('runtime-s')
    })
    await waitFor(() => expect($sessions.get()['runtime-s']?.status).toBe('ready'))
    act(() => openQuestion('q1'))

    act(() => {
      env.focusedSessionId.set(null)
      env.focusedStoredSessionId.set(null)
      env.controller.openPane('q2', 'other-session')
    })
    await flushMicrotasks()

    expect($detailId.get()).toBe('q2')
    expect($focusedSession.get()).toBe('other-session')
  })

  it('routes secret.capture with the active non-default profile even for an unattached session', async () => {
    resetQuestionsState()
    const secretRow = question({
      id: 'q-sec',
      question: 'Enter deploy token',
      secret_facts: { name: 'DEPLOY_TOKEN' },
      secret_kind: 'secret_env',
      session_id: 's-unattached'
    })
    const env = setup([], { 's-unattached': [secretRow] })

    env.rest.mockImplementation(async (path: string, options?: { body?: unknown }) => {
      if (path === '/questions/q-sec/secret-receipt') {
        const receipt = ((options?.body ?? {}) as { receipt?: Record<string, unknown> }).receipt ?? null

        return { ok: true, question: { ...secretRow, safe_receipt: receipt } }
      }

      if (path === '/questions/open-counts') {
        return { counts: { 's-unattached': 1 }, ok: true }
      }

      return { in_flight: null, ok: true, questions: [secretRow], session_id: 's-unattached' }
    })
    env.request.mockResolvedValue({ kind: 'secret_env', name: 'DEPLOY_TOKEN', stored_as: 'DEPLOY_TOKEN' })

    // Secondary profile active with no focused/attached session (mirrors /questions AllQuestionsPage).
    act(() => env.profile.set('secondary'))
    const sentinel = 'route-' + 'secret-9a4b'
    const first = await captureSecret(secretRow, sentinel)

    expect(first).toEqual({ status: 'staged' })
    expect(env.request).toHaveBeenCalledWith('secret.capture', {
      profile: 'secondary',
      question_id: 'q-sec',
      session_id: 's-unattached',
      value: sentinel
    })
    // Confirm the REST stageReceipt body never carries the raw secret value.
    const receiptCall = env.rest.mock.calls.find(([path]) => path === '/questions/q-sec/secret-receipt')

    expect(receiptCall).toBeDefined()
    expect(JSON.stringify(receiptCall?.[1])).not.toContain(sentinel)

    // Returning to default passes profile: 'default' explicitly so non-default or shared-remote sockets do not misroute it.
    env.request.mockClear()
    act(() => env.profile.set('default'))
    const second = await captureSecret(secretRow, sentinel)

    expect(second).toEqual({ status: 'staged' })
    expect(env.request).toHaveBeenCalledWith('secret.capture', {
      profile: 'default',
      question_id: 'q-sec',
      session_id: 's-unattached',
      value: sentinel
    })
  })
})
