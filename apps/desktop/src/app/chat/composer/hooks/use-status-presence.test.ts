// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { STATUS_STACK_AREAS } from '@/app/chat/composer/contrib'
import { registry } from '@/contrib/registry'
import { registerQuestions } from '@/plugins/session-questions/plugin'
import { $sessions, disposeQuestionsStore, resetQuestionsState } from '@/plugins/session-questions/store'
import { $composerActionsBySession } from '@/store/composer-actions'
import { resetDurableStatusCache } from '@/store/composer-status-durable'
import { $liveWorkRoster, setLiveWorkRosterSource } from '@/store/live-work-roster'
import { $previewStatusBySession } from '@/store/preview-status'
import { $sessionControlBySession, type SessionControlEntry } from '@/store/session-control'
import { $todosBySession } from '@/store/todos'

import { useSessionStatusPresence } from './use-status-presence'

const SID = 'presence-session-1'

const mockEntry = (overrides?: Partial<SessionControlEntry>): SessionControlEntry => ({
  capability: 'supported',
  error: null,
  loading: false,
  pendingAction: null,
  snapshot: {
    goal: null,
    heartbeat: null,
    loop: null,
    revision: 'rev-1',
    updated_at: 1000
  },
  ...overrides
})

describe('useSessionStatusPresence', () => {
  beforeEach(() => {
    $todosBySession.set({})
    $composerActionsBySession.set({})
    $previewStatusBySession.set({})
    $sessionControlBySession.set({})
    $liveWorkRoster.set({})
    resetDurableStatusCache()
  })

  afterEach(() => {
    cleanup()
    $todosBySession.set({})
    $composerActionsBySession.set({})
    $previewStatusBySession.set({})
    $sessionControlBySession.set({})
    $liveWorkRoster.set({})
    resetDurableStatusCache()
  })

  it('returns false when session is null or empty', () => {
    const { result } = renderHook(() => useSessionStatusPresence(null))
    expect(result.current).toBe(false)

    const { result: emptyResult } = renderHook(() => useSessionStatusPresence(SID))
    expect(emptyResult.current).toBe(false)
  })

  it('returns true when legacy status items exist', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    act(() => {
      $todosBySession.set({
        [SID]: [{ content: 'task 1', id: '1', status: 'in_progress' }]
      })
    })

    expect(result.current).toBe(true)
  })

  it('returns true when structured goal exists in session control', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    act(() => {
      $sessionControlBySession.set({
        [SID]: mockEntry({
          snapshot: {
            goal: {
              contract: {
                boundaries: '',
                constraints: '',
                outcome: 'test outcome',
                stop_when: '',
                verification: ''
              },
              gates: [],
              max_turns: 10,
              status: 'active',
              subgoals: [],
              title: 'Structured Goal',
              turns_used: 1
            },
            heartbeat: null,
            loop: null,
            revision: 'rev-2',
            updated_at: 2000
          }
        })
      })
    })

    expect(result.current).toBe(true)
  })

  it('returns true when structured loop exists in session control', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    act(() => {
      $sessionControlBySession.set({
        [SID]: mockEntry({
          snapshot: {
            goal: null,
            heartbeat: null,
            loop: {
              awaiting_response: false,
              created_at: 1000,
              current_delay: 60,
              deferred_by_goal: false,
              interval_seconds: 60,
              last_fired_at: 1000,
              max_ticks: 10,
              mode: 'interval',
              next_due_at: 2000,
              prompt: 'Run loop',
              status: 'active',
              ticks_fired: 0,
              times: 5,
              until: ''
            },
            revision: 'rev-3',
            updated_at: 2000
          }
        })
      })
    })

    expect(result.current).toBe(true)
  })

  it('returns true when structured heartbeat exists in session control', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    act(() => {
      $sessionControlBySession.set({
        [SID]: mockEntry({
          snapshot: {
            goal: null,
            heartbeat: {
              created_at: 1000,
              fire_count: 1,
              interval_seconds: 300,
              last_fired_at: 1000,
              prompt: 'Heartbeat check',
              status: 'active'
            },
            loop: null,
            revision: 'rev-4',
            updated_at: 2000
          }
        })
      })
    })

    expect(result.current).toBe(true)
  })

  it('returns false when session control entry has empty snapshot (null goal, loop, heartbeat)', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    act(() => {
      $sessionControlBySession.set({
        [SID]: mockEntry({
          snapshot: {
            goal: null,
            heartbeat: null,
            loop: null,
            revision: 'rev-empty',
            updated_at: 2000
          }
        })
      })
    })

    expect(result.current).toBe(false)
  })

  it('follows a status-stack row claim as it registers, clears, and resubscribes', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    let present = false

    const claim = (subscribe?: (onChange: () => void) => () => void) =>
      registry.register({
        area: STATUS_STACK_AREAS.rows,
        data: { present: () => present, render: () => null, subscribe },
        id: 'questions:row',
        source: 'plugin:questions'
      })

    const first = claim()

    act(() => {
      present = true
      first()
    })

    expect(result.current).toBe(false)

    const second = claim()

    act(() => second())

    let notify: (() => void) | null = null

    const third = claim(onChange => {
      notify = onChange

      return () => {
        notify = null
      }
    })

    act(() => {
      present = true
      notify?.()
    })

    expect(result.current).toBe(true)

    act(() => {
      present = false
      notify?.()
    })
    expect(result.current).toBe(false)

    act(() => third())
    expect(notify).toBeNull()
  })

  it('claims a row only for the session present() names', () => {
    const disposers = [
      registry.register({
        area: STATUS_STACK_AREAS.rows,
        data: { present: (sessionId: null | string) => sessionId === 's-a', render: () => null },
        id: 'questions:row'
      })
    ]

    try {
      const mine = renderHook(() => useSessionStatusPresence('s-a'))
      const other = renderHook(() => useSessionStatusPresence('s-b'))
      const draft = renderHook(() => useSessionStatusPresence(null))

      act(() => {})
      expect(mine.result.current).toBe(true)
      expect(other.result.current).toBe(false)
      expect(draft.result.current).toBe(false)
    } finally {
      disposers.forEach(dispose => dispose())
    }
  })

  it('counts a throwing present() or subscribe() as absent and ignores a contribution with no render', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))

    const disposers = [
      registry.register({
        area: STATUS_STACK_AREAS.rows,
        data: {
          present: () => {
            throw new Error('boom')
          },
          render: () => null
        },
        id: 'broken:row'
      }),
      registry.register({
        area: STATUS_STACK_AREAS.rows,
        data: {
          present: () => false,
          render: () => null,
          subscribe: () => {
            throw new Error('boom')
          }
        },
        id: 'broken:subscribe'
      }),
      registry.register({ area: STATUS_STACK_AREAS.rows, data: { present: () => true }, id: 'half:row' })
    ]

    try {
      act(() => {})

      const quiet = renderHook(() => useSessionStatusPresence(SID))

      act(() => {})

      expect(result.current).toBe(false)
      expect(quiet.result.current).toBe(false)
    } finally {
      disposers.forEach(dispose => dispose())
    }
  })

  it('returns true when session control entry has only an error', () => {
    const { result } = renderHook(() => useSessionStatusPresence(SID))
    expect(result.current).toBe(false)

    act(() => {
      $sessionControlBySession.set({
        [SID]: mockEntry({
          error: 'Gateway connection failed',
          snapshot: null
        })
      })
    })

    expect(result.current).toBe(true)
  })

  it('returns true when the stored summary has active subagents and no background rows', () => {
    setLiveWorkRosterSource('ambient', [{ background: 0, session_id: 'presence-subagents', subagents: 2 }], 1_000, [
      'presence-subagents'
    ])

    const { result } = renderHook(() => useSessionStatusPresence(null, false, 'presence-subagents'))

    expect(result.current).toBe(true)
  })

  it('returns true for durable stored-id rows before the runtime binds', () => {
    setLiveWorkRosterSource('ambient', [{ background: 1, session_id: 'presence-durable', subagents: 0 }], 1_000, [
      'presence-durable'
    ])

    const { result } = renderHook(() => useSessionStatusPresence(null, false, 'presence-durable'))

    expect(result.current).toBe(true)
  })

  it('does not loop when a status-stack row subscribe invokes onChange synchronously on attach', () => {
    let subscribeCalls = 0
    let present = false
    let listener: (() => void) | null = null

    const dispose = registry.register({
      area: STATUS_STACK_AREAS.rows,
      data: {
        present: () => present,
        render: () => null,
        subscribe: (onChange: () => void) => {
          subscribeCalls += 1
          listener = onChange
          // Mimics nanostores atom.subscribe(), which fires synchronously on attach.
          onChange()

          return () => {
            listener = null
          }
        }
      },
      id: 'immediate-callback-row',
      source: 'plugin:immediate'
    })

    try {
      const { rerender, result } = renderHook(({ sid }) => useSessionStatusPresence(sid), {
        initialProps: { sid: SID }
      })

      expect(result.current).toBe(false)
      expect(subscribeCalls).toBe(1)

      rerender({ sid: SID })
      expect(subscribeCalls).toBe(1)

      act(() => {
        present = true
        listener?.()
      })

      expect(result.current).toBe(true)
      expect(subscribeCalls).toBe(1)
    } finally {
      dispose()
    }
  })

  it('renders stably with session-questions registered and tracks its open questions', () => {
    resetQuestionsState()
    $sessions.set({
      [SID]: {
        batchForQuestion: {},
        batches: {},
        inFlight: null,
        rows: [],
        status: 'ready'
      }
    })

    const disposers: Array<() => void> = []
    const focusedSessionId = atom<null | string>(null)
    const gateway = atom('open')
    const paneVisible = atom(false)
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})

    registerQuestions(
      {
        onDispose: fn => void disposers.push(fn),
        onEvent: () => () => {},
        register: contribution =>
          registry.register({ ...contribution, source: 'plugin:session-questions' }),
        rest: vi.fn(async () => ({ counts: {}, in_flight: null, ok: true, questions: [] })) as never
      },
      {
        focusedSessionId,
        gateway,
        paneVisibility: () => paneVisible
      }
    )

    try {
      const { result } = renderHook(() => useSessionStatusPresence(SID))

      expect(result.current).toBe(false)
      expect(consoleError).not.toHaveBeenCalled()

      act(() => {
        $sessions.set({
          [SID]: {
            batchForQuestion: {},
            batches: {},
            inFlight: null,
            rows: [
              {
                choice_explanations: [],
                choices: [],
                created: 0,
                draft: null,
                explanation: '',
                id: 'q1',
                idempotency_key: null,
                multi_select: false,
                question: 'Need a decision?',
                recommendation: '',
                safe_receipt: null,
                secret_facts: {},
                secret_kind: '',
                session_id: SID,
                settlement_source: null,
                state: 'open',
                updated: 0
              }
            ],
            status: 'ready'
          }
        })
      })

      expect(result.current).toBe(true)
      expect(consoleError).not.toHaveBeenCalled()
    } finally {
      consoleError.mockRestore()

      for (const dispose of disposers) {
        dispose()
      }

      disposeQuestionsStore()
    }
  })
})
