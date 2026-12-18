/**
 * Session questions — the Questions pane and its three openers, built as a
 * bundled SDK plugin. The pane appears beside Files in the right sidebar while
 * the focused session has an open question (or a batch in flight), and can be
 * revealed from the titlebar tool, the composer status row, or the register
 * tool's transcript chip. Every read is the plugin's own REST namespace; the
 * only non-REST call is the native protected-capture method.
 */

import {
  Badge,
  Button,
  Codicon,
  type HermesPlugin,
  host,
  PANES_AREA,
  type PluginContext,
  type RouteContribution,
  ROUTES_AREA,
  SESSION_ROW_AREAS,
  type SessionRowSlotProps,
  SIDEBAR_NAV_AREA,
  type SidebarNavContribution,
  STATUS_STACK_AREAS,
  Tip,
  type TitlebarTool,
  TOOL_CARD_RENDERER_AREA,
  type ToolCardRendererProps,
  useValue
} from '@hermes/plugin-sdk'
import { atom, type ReadableAtom } from 'nanostores'
import { type ReactNode, useCallback } from 'react'

import { AllQuestionsPage } from './all-questions-page'
import { createApi } from './api'
import { statusLabel, text } from './i18n'
import { RaisedHandIcon } from './icons'
import { QuestionsPane } from './pane'
import {
  $allQuestionsStatus,
  $detailId,
  $focusedSession,
  $openCounts,
  $sessions,
  $totalOpenCount,
  batchStatus,
  batchStillOutstanding,
  bindQuestionsApi,
  closeDetail,
  detailOpenGeneration,
  disposeQuestionsStore,
  openQuestion,
  refreshAllQuestions,
  refreshDetail,
  refreshOpenCounts,
  refreshSession,
  type SessionState,
  setFocusedSession
} from './store'

const ID = 'session-questions'
const PANE_ID = 'questions'
const FULL_PANE_ID = `${ID}:${PANE_ID}`
const EVENT_PREFIX = `plugin.${ID}.`

const EVENTS = [
  'questions.batch_submitted',
  'questions.draft_updated',
  'questions.receipt_staged',
  'questions.registered',
  'questions.resolved',
  'questions.withdrawn'
] as const

export interface QuestionsContext {
  onDispose: PluginContext['onDispose']
  onEvent: PluginContext['onEvent']
  register: PluginContext['register']
  rest: PluginContext['rest']
}

export interface QuestionsHost {
  focusedSessionId: ReadableAtom<null | string>
  /** Durable conversation id. Runtime id changes must not count as a session switch. */
  focusedStoredSessionId?: ReadableAtom<null | string>
  gateway: ReadableAtom<string>
  navigate?: (path: string) => void
  openSession?: (storedSessionId: string) => Promise<void> | void
  paneVisibility: (paneId: string) => ReadableAtom<boolean>
  profile?: ReadableAtom<string>
  request?: <T>(method: string, params: Record<string, unknown>) => Promise<T>
  revealPane?: (paneId: string) => void
  togglePane?: (paneId: string) => void
  undismissPane?: (paneId: string) => void
}

export interface QuestionsController {
  dispose: () => void
  openPane: (questionId?: string, sessionId?: null | string) => void
  sync: () => void
}

const invisiblePane = atom(false)

/** The register chip's result is a JSON string from the tool handler; parse
 *  both the wire string and an already-decoded object, and never invent ids. */
export function registeredQuestionIds(result: unknown): string[] {
  const data = parseRegistration(result)

  if (!data || !Array.isArray(data.questions)) {
    return []
  }

  const ids: string[] = []

  for (const item of data.questions) {
    if (item && typeof item === 'object' && 'id' in item && typeof item.id === 'string' && item.id) {
      ids.push(item.id)
    }
  }

  return ids
}

export function registeredSessionId(result: unknown): null | string {
  const data = parseRegistration(result)

  return data && typeof data.session_id === 'string' && data.session_id ? data.session_id : null
}

function parseRegistration(result: unknown): null | Record<string, unknown> {
  let data = result

  if (typeof data === 'string') {
    try {
      data = JSON.parse(data)
    } catch {
      return null
    }
  }

  return data && typeof data === 'object' && !Array.isArray(data) ? (data as Record<string, unknown>) : null
}

export function RegisterChip({
  fallback,
  onOpen,
  result,
  sessionId
}: ToolCardRendererProps & {
  onOpen?: (questionId?: string, sessionId?: null | string) => void
}): ReactNode {
  const ids = registeredQuestionIds(result)
  const targetSession = sessionId ?? registeredSessionId(result)

  if (ids.length === 0) {
    return fallback
  }

  return (
    <div className="my-1 flex flex-wrap items-center gap-2 rounded-md border border-(--ui-stroke-secondary) px-2 py-1.5 text-xs">
      <span className="min-w-0 flex-1">{text.chip.registered(ids.length)}</span>
      <Button onClick={() => onOpen?.(ids[0], targetSession)} size="micro" type="button" variant="secondary">
        {text.chip.open}
      </Button>
    </div>
  )
}

function openCount(state: SessionState | undefined): number {
  return state?.rows.length ?? 0
}

function inFlightWord(state: SessionState | undefined): null | string {
  const status = batchStatus(state?.inFlight)

  return status && status.kind !== 'sent' ? statusLabel(status) : null
}

export function SessionQuestionsMarker({ sessionId }: SessionRowSlotProps): ReactNode {
  const counts = useValue($openCounts)
  const sessions = useValue($sessions)
  const count = counts[sessionId] ?? openCount(sessions[sessionId])
  const attach = useCallback((node: HTMLSpanElement | null) => {
    const row = node?.closest<HTMLElement>('.portal-session-row')

    if (!row) {
      return
    }

    row.setAttribute('data-has-status', '')

    return () => row.removeAttribute('data-has-status')
  }, [])

  if (count <= 0) {
    return null
  }

  const label = text.sidebar.openQuestions(count)

  return (
    <Tip label={label}>
      <span
        aria-label={label}
        className="inline-flex shrink-0 items-center gap-0.5 text-amber-500"
        data-testid="session-questions-marker"
        ref={attach}
        role="status"
      >
        <RaisedHandIcon />
        {count > 1 ? (
          <span className="text-[0.625rem] leading-none font-medium text-amber-400 tabular-nums">{count}</span>
        ) : null}
      </span>
    </Tip>
  )
}

function QuestionsTabTitle() {
  const focused = useValue($focusedSession)
  const sessions = useValue($sessions)
  const count = openCount(focused ? sessions[focused] : undefined)

  return (
    <span className="flex min-w-0 items-center gap-1">
      <span className="truncate">{text.tab}</span>
      {count > 0 ? (
        <Badge aria-hidden size="xs" variant="muted">
          {count}
        </Badge>
      ) : null}
    </span>
  )
}

function QuestionsStackRow({
  onOpen,
  paneVisible,
  sessionId
}: {
  onOpen: (sessionId?: null | string) => void
  paneVisible: ReadableAtom<boolean>
  sessionId: null | string
}) {
  const sessions = useValue($sessions)
  const visible = useValue(paneVisible)
  const state = sessionId ? sessions[sessionId] : undefined
  const count = openCount(state)
  const word = inFlightWord(state)

  if (!sessionId || (count === 0 && !word)) {
    return null
  }

  return (
    <button className="flex w-full items-center gap-2 text-xs" onClick={() => onOpen(sessionId)} type="button">
      <span className="font-medium">{text.stack.questions}</span>
      <span className="text-muted-foreground">
        {text.stack.openCount(count)}
        {word ? ` · ${word}` : ''}
      </span>
      <span className="ml-auto text-primary">{visible ? text.stack.open : text.stack.view}</span>
    </button>
  )
}

function titlebarTool(paneVisible: ReadableAtom<boolean>, onSelect: () => void): TitlebarTool {
  const focused = $focusedSession.get()
  const state = focused ? $sessions.get()[focused] : undefined
  const count = openCount(state)
  const outstanding = batchStillOutstanding(state?.inFlight)
  const visible = paneVisible.get()

  return {
    active: visible,
    badge: count > 0 ? count : undefined,
    hidden: count === 0 && !outstanding && !visible,
    icon: <Codicon name="comment-discussion" />,
    id: `${ID}:titlebar`,
    label: text.tab,
    onSelect
  }
}

function titlebarSignature(data: TitlebarTool): string {
  return JSON.stringify({
    active: Boolean(data.active),
    badge: data.badge ?? null,
    hidden: Boolean(data.hidden),
    label: data.label
  })
}

export function registerQuestions(ctx: QuestionsContext, adapter: QuestionsHost): QuestionsController {
  bindQuestionsApi(createApi(ctx.rest, adapter.request, adapter.profile ? () => adapter.profile?.get() : undefined))

  let disposed = false
  let explicitSessionDetailSeq = 0
  let paneDispose: null | (() => void) = null
  let titlebarDispose: null | (() => void) = null
  let titlebarSign = ''
  const disposers: Array<() => void> = []
  const peeked = new Set<string>()

  const paneVisible = adapter.paneVisibility(FULL_PANE_ID)

  const outstanding = () => {
    const focused = $focusedSession.get()
    const state = focused ? $sessions.get()[focused] : undefined

    return Boolean((state ? openCount(state) > 0 || batchStillOutstanding(state.inFlight) : false) || $detailId.get())
  }

  const syncTitlebar = () => {
    const data = titlebarTool(paneVisible, () => togglePane())
    const signature = titlebarSignature(data)

    if (signature === titlebarSign) {
      return
    }

    titlebarSign = signature
    titlebarDispose?.()
    titlebarDispose = ctx.register({
      area: 'titleBar.tools.right',
      data,
      id: 'titlebar'
    })
  }

  const openAllQuestions = () => {
    closeDetail()
    adapter.navigate?.('/questions')
  }

  const openSessionChat = (sessionId: string) => {
    closeDetail()
    void adapter.openSession?.(sessionId)
  }

  const closePane = () => {
    if (disposed) {
      return
    }

    closeDetail()

    if (paneVisible.get() && adapter.togglePane) {
      adapter.togglePane(FULL_PANE_ID)
    }
  }

  const syncPane = () => {
    if (disposed) {
      return
    }

    const should = outstanding() || paneVisible.get()

    if (should && !paneDispose) {
      paneDispose = ctx.register({
        area: PANES_AREA,
        data: {
          closeBehavior: 'dismiss',
          collapsible: true,
          dock: { enforce: true, pane: 'files', pos: 'center' },
          narrowRevealWhenHidden: true,
          placement: 'right',
          tabLead: () => <Codicon name="comment-discussion" size="0.8125rem" />,
          tabTitle: () => <QuestionsTabTitle />,
          tabTitleText: () => {
            const focused = $focusedSession.get()
            const count = openCount(focused ? $sessions.get()[focused] : undefined)

            return count > 0 ? text.badge(count) : text.tab
          },
          toolPanel: true
        },
        id: PANE_ID,
        render: () => (
          <QuestionsPane
            onClose={adapter.togglePane ? closePane : undefined}
            onOpenAll={adapter.navigate ? openAllQuestions : undefined}
          />
        ),
        title: text.tab
      })

      if (outstanding()) {
        adapter.undismissPane?.(FULL_PANE_ID)
      }

      return
    }

    if (!should && paneDispose) {
      paneDispose()
      paneDispose = null
    }
  }

  const sync = () => {
    syncTitlebar()
    syncPane()
  }

  const peek = (sessionId: string) => {
    if (peeked.has(sessionId)) {
      return
    }

    peeked.add(sessionId)
    queueMicrotask(() => {
      if (!disposed) {
        void refreshSession(sessionId).then(() => {
          const state = $sessions.get()[sessionId]

          if (!state || state.status === 'error') {
            peeked.delete(sessionId)
          }
        })
      }
    })
  }

  const openPane = (questionId?: string, sessionId?: null | string) => {
    const switching = Boolean(sessionId && sessionId !== $focusedSession.get())
    let loaded: Promise<void> = Promise.resolve()

    if (switching && sessionId) {
      // The plugin cannot change host focus itself; the pane follows the
      // clicked session until the next host focus change.
      loaded = setFocusedSession(sessionId)
    }

    if (questionId) {
      openQuestion(questionId)

      if (sessionId) {
        explicitSessionDetailSeq = detailOpenGeneration()
      }
    } else {
      closeDetail()
    }

    const reveal = () => {
      if (disposed) {
        return
      }

      sync()
      adapter.undismissPane?.(FULL_PANE_ID)
      adapter.revealPane?.(FULL_PANE_ID)
    }

    if (questionId || !switching) {
      reveal()
    } else {
      void loaded.then(reveal)
    }
  }

  const togglePane = () => {
    if (disposed) {
      return
    }

    if (!adapter.togglePane) {
      openPane()

      return
    }

    closeDetail()
    sync()
    adapter.togglePane(FULL_PANE_ID)
  }

  disposers.push(
    ctx.register({
      area: STATUS_STACK_AREAS.rows,
      data: {
        present: (sessionId: null | string) => {
          if (!sessionId) {
            return false
          }

          const state = $sessions.get()[sessionId]

          if (!state) {
            peek(sessionId)

            return false
          }

          return openCount(state) > 0 || batchStillOutstanding(state.inFlight)
        },
        render: ({ sessionId }: { sessionId: null | string }) => (
          <QuestionsStackRow
            onOpen={targetSession => openPane(undefined, targetSession)}
            paneVisible={paneVisible}
            sessionId={sessionId}
          />
        ),
        subscribe: (onChange: () => void) => $sessions.listen(onChange)
      },
      id: 'status-row'
    })
  )
  disposers.push(
    ctx.register({
      area: TOOL_CARD_RENDERER_AREA,
      data: {
        render: (props: ToolCardRendererProps) => (
          <RegisterChip {...props} onOpen={(questionId, targetSession) => openPane(questionId, targetSession)} />
        ),
        tools: ['session_question_register']
      },
      id: 'register-chip'
    })
  )
  disposers.push(
    ctx.register({
      area: SESSION_ROW_AREAS.leading,
      data: {
        render: ({ sessionId }: SessionRowSlotProps) => <SessionQuestionsMarker sessionId={sessionId} />
      },
      id: 'sidebar-marker'
    })
  )
  disposers.push(
    ctx.register({
      area: ROUTES_AREA,
      data: { path: '/questions' } satisfies RouteContribution,
      id: 'page',
      render: () => <AllQuestionsPage onOpenSession={adapter.openSession ? openSessionChat : undefined} />
    })
  )
  disposers.push(
    ctx.register({
      area: SIDEBAR_NAV_AREA,
      data: {
        codicon: 'comment-discussion',
        label: text.allPage.nav,
        path: '/questions'
      } satisfies SidebarNavContribution,
      id: 'nav',
      order: 45
    })
  )

  let gatewayState = adapter.gateway.get()
  let wasVisible = paneVisible.get()
  // host.state.focusedSessionId is the live runtime id. It goes null and comes
  // back as a new id on re-attach, tile unbind, and rebuilt runtimes while the
  // user is still in the same chat. That must not look like tapping Back.
  let conversationId = adapter.focusedStoredSessionId?.get() ?? null
  // Runtime that belonged to conversationId before this synchronous burst.
  // resumeSession paints the next stored id while the previous runtime is
  // still mounted; a tile switch can move the runtime first. Compare against
  // this, not only $focusedSession, so either order drops the previous chat.
  let settledRuntime: null | string = adapter.focusedSessionId.get()

  const settleRuntimeSoon = () => {
    queueMicrotask(() => {
      if (!disposed) {
        settledRuntime = adapter.focusedSessionId.get()
      }
    })
  }

  const sameConversation = () => {
    const stored = adapter.focusedStoredSessionId

    if (!stored) {
      return false
    }

    const next = stored.get()

    return next !== null && next === conversationId
  }

  const detailReopened = (scheduledSeq: number, scheduledId: null | string) =>
    detailOpenGeneration() !== scheduledSeq || $detailId.get() !== scheduledId

  const hostLeftChat = () => {
    const stored = adapter.focusedStoredSessionId

    if (!stored) {
      return false
    }

    return adapter.focusedSessionId.get() === null && stored.get() === null
  }

  // A hide or stored-null close is queued, then the turn can open another
  // question before the microtask runs. The generation is the open that was
  // current when we queued; a later open must survive. Leaving the chat still
  // drops focus, unless that later open named a session.
  const finishDeferredDetail = (scheduledSeq: number, scheduledId: null | string) => {
    const reopened = detailReopened(scheduledSeq, scheduledId)

    if (hostLeftChat() && explicitSessionDetailSeq <= scheduledSeq) {
      if (!reopened) {
        closeDetail()
      }

      void setFocusedSession(null, reopened ? { preserveDetail: true } : undefined)
      sync()

      return
    }

    if (!reopened) {
      closeDetail()
    }
  }

  disposers.push(
    adapter.focusedSessionId.subscribe(value => {
      const keepOpenDetail = Boolean($detailId.get()) && sameConversation()

      // A null runtime with the same stored chat is the rebind gap, not a
      // switch — detail open or not. Dropping focus here would clear the list
      // before the runtime id comes back. A real leave also nulls the stored
      // id; that path clears focus.
      if (value === null && sameConversation()) {
        sync()
        settleRuntimeSoon()

        return
      }

      void setFocusedSession(value, { preserveDetail: keepOpenDetail })
      sync()
      settleRuntimeSoon()
    })
  )

  if (adapter.focusedStoredSessionId) {
    disposers.push(
      adapter.focusedStoredSessionId.subscribe(value => {
        if (value === conversationId) {
          return
        }

        const previous = conversationId

        conversationId = value

        if (previous === null) {
          return
        }

        // A different non-null chat is a real switch. Drop the previous chat
        // before paint: resumeSession sets the stored id, then nulls the
        // runtime, and the null subscriber treats that as a same-chat gap
        // once conversationId has moved. A runtime that already left the
        // settled id belongs to the chat we are entering — bind it without
        // preserving detail, includes, or press. Otherwise the old runtime
        // is still mounted or already nulled, so drop focus.
        if (value !== null) {
          const currentRuntime = adapter.focusedSessionId.get()

          if (currentRuntime !== null && currentRuntime !== settledRuntime) {
            void setFocusedSession(currentRuntime)
            settledRuntime = currentRuntime
          } else {
            void setFocusedSession(null)
          }

          sync()

          return
        }

        const scheduledSeq = detailOpenGeneration()
        const scheduledId = $detailId.get()

        queueMicrotask(() => {
          if (disposed) {
            return
          }

          const current = adapter.focusedStoredSessionId?.get() ?? null

          if (current === previous) {
            conversationId = previous

            return
          }

          finishDeferredDetail(scheduledSeq, scheduledId)
        })
      })
    )
  }

  disposers.push(
    $sessions.subscribe(() => {
      sync()
    })
  )
  disposers.push(
    $detailId.subscribe(() => {
      syncPane()
    })
  )
  disposers.push(
    paneVisible.subscribe(value => {
      if (wasVisible && !value) {
        const scheduledSeq = detailOpenGeneration()
        const scheduledId = $detailId.get()

        // Narrow overlay publication clears its id set in the effect cleanup
        // and restores it in the same turn (pane-host reads the front id).
        // A hide that does not stick is not the user closing the pane.
        queueMicrotask(() => {
          if (disposed || paneVisible.get()) {
            return
          }

          finishDeferredDetail(scheduledSeq, scheduledId)
        })
      }

      wasVisible = value
      sync()
    })
  )
  disposers.push(
    adapter.gateway.subscribe(value => {
      if (value === 'open' && gatewayState !== 'open') {
        void refreshSession()
        void refreshOpenCounts()

        if ($allQuestionsStatus.get() !== 'idle') {
          void refreshAllQuestions()
        }
      }

      gatewayState = value
    })
  )

  if (adapter.profile) {
    let currentProfile = adapter.profile.get()

    disposers.push(
      adapter.profile.subscribe((value: string) => {
        if (value !== currentProfile) {
          currentProfile = value
          $openCounts.set({})
          $totalOpenCount.set(0)

          if (adapter.gateway.get() === 'open') {
            void refreshOpenCounts()

            if ($allQuestionsStatus.get() !== 'idle') {
              void refreshAllQuestions()
            }
          }
        }
      })
    )
  }

  disposers.push(
    ctx.onEvent(`${EVENT_PREFIX}questions.open_counts_changed`, () => {
      if (!disposed) {
        void refreshOpenCounts()

        if ($allQuestionsStatus.get() !== 'idle') {
          void refreshAllQuestions()
        }
      }
    })
  )

  for (const event of EVENTS) {
    disposers.push(
      ctx.onEvent(`${EVENT_PREFIX}${event}`, envelope => {
        const payload = envelope?.payload

        const sessionId =
          payload && typeof payload === 'object' && 'session_id' in payload && typeof payload.session_id === 'string'
            ? payload.session_id
            : $focusedSession.get()

        if (!sessionId) {
          return
        }

        void refreshSession(sessionId).then(() => {
          if (disposed) {
            return
          }

          if (event === 'questions.registered' && sessionId === $focusedSession.get()) {
            adapter.undismissPane?.(FULL_PANE_ID)
          }

          sync()
        })

        if ($detailId.get()) {
          void refreshDetail()
        }
      })
    )
  }

  const dispose = () => {
    if (disposed) {
      return
    }

    disposed = true
    paneDispose?.()
    paneDispose = null
    titlebarDispose?.()
    titlebarDispose = null
    disposers.splice(0).forEach(release => release())
    disposeQuestionsStore()
  }

  ctx.onDispose(dispose)
  sync()

  if (gatewayState === 'open') {
    void refreshOpenCounts()
  }

  return { dispose, openPane, sync }
}

const plugin: HermesPlugin = {
  defaultEnabled: true,
  description:
    'Durable per-session questions registered by the model, answered in the Questions pane without blocking chat.',
  id: ID,
  name: 'Session questions',
  register: ctx => {
    registerQuestions(ctx, {
      focusedSessionId: host.state.focusedSessionId,
      focusedStoredSessionId: host.state.focusedStoredSessionId,
      gateway: host.state.gateway,
      navigate: typeof host.navigate === 'function' ? path => host.navigate(path) : undefined,
      openSession: typeof host.openSession === 'function' ? sessionId => host.openSession(sessionId) : undefined,
      paneVisibility:
        typeof host.paneVisibility === 'function' ? paneId => host.paneVisibility(paneId) : () => invisiblePane,
      profile: host.state.profile,
      request: host.request,
      revealPane: typeof host.revealPane === 'function' ? paneId => host.revealPane(paneId) : undefined,
      togglePane: typeof host.togglePane === 'function' ? paneId => host.togglePane(paneId) : undefined,
      undismissPane: typeof host.undismissPane === 'function' ? paneId => host.undismissPane(paneId) : undefined
    })
  }
}

export default plugin
