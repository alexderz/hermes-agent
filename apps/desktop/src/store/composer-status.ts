import { atom, computed } from 'nanostores'

import { translateNow } from '@/i18n'
import { stableArray } from '@/lib/stable-array'
import { type TodoItem, type TodoStatus, todoTree } from '@/lib/todos'

import {
  $backgroundSettledAtByRuntime,
  $heldBackgroundByStoredId,
  hasBackgroundHold,
  type HeldBackgroundItem,
  holdBackgroundRows,
  pruneBackgroundSettled,
  recordBackgroundSettled,
  releaseBackgroundHold
} from './durable-status-holds'
import { $gateway } from './gateway'
import { $goalsBySession, type GoalStatus } from './goals'
import {
  $liveWorkRoster,
  $liveWorkRosterRoutes,
  hasAmbiguousRosterRoute,
  noteBackgroundSettledAt,
  noteEventFed,
  rosterLiveIds,
  rosterSaysIdle,
  sessionsWithHydratedProjects
} from './live-work-roster'
import { dispatchNativeNotification } from './native-notifications'
import { notifyError } from './notifications'
import { $portalProjectSessions } from './portal-projects'
import {
  isSessionGone,
  isSessionGoneForBackgroundPolling,
  markSessionGone,
  noteRuntimeAlive,
  resetBackgroundPollingGuard as resetRuntimeGoneGuard
} from './runtime-gone'
import { $sessions, lineageAliases, sessionOwnerRouteFromRow } from './session'
import { ambientRequestFor, nextSessionClock, sessionRebindCount } from './session-gone-latch'
import { sessionOwnerMatchesRoute } from './session-request-router'
import { runtimeSessionOwner } from './session-runtime-owners'
import { $sessionStates, knownOwnerForSession, requestForOwnedSession } from './session-states'
import { sameSessionOwner } from './session-tile-identity'
import { $storedIdByRuntime } from './stored-id-by-runtime'
import { $subagentsBySession, type SubagentProgress } from './subagents'
import { $todosBySession } from './todos'

export { $backgroundSettledAtByRuntime } from './durable-status-holds'
export { isSessionGone, isSessionGoneForBackgroundPolling, markSessionGone } from './runtime-gone'

/** Composer status stack feed — merged todos, subagents, background per session. */
export type StatusItemState = 'done' | 'failed' | 'lost' | 'ready' | 'running' | 'unknown' | 'waiting'
export type StatusItemType = 'background' | 'goal' | 'subagent' | 'todo'

export interface ComposerStatusItem {
  /** background: non-zero exit shown inline when failed. */
  exitCode?: number
  /** subagent: active tool label shown on the right. */
  currentTool?: string
  /** todo: nesting depth (0 = top-level) for indented subtask rows. */
  depth?: number
  /** goal: active | paused | waiting | done. */
  goalStatus?: GoalStatus
  id: string
  /** background process: captured stdout/stderr tail for the inline viewer. */
  output?: string
  /** Unix milliseconds the process started. Elapsed is derived while it is live. */
  startedEpochMs?: number
  /** Snapshot age in seconds once the process is no longer ticking. */
  uptimeSeconds?: number
  /** A durable projection row standing in for roster-reported work whose live
   *  runtime rows have not arrived yet. Placeholders are display-only: no
   *  Stop/Output/terminal action may fire with their synthetic id. */
  placeholder?: boolean
  /** subagent: its own stored session id — row click opens that session window
   *  (livestreamed by the gateway's child-session mirror). */
  sessionId?: string
  state: StatusItemState
  title: string
  /** todo: the full four-state status driving the row's checkmark glyph. */
  todoStatus?: TodoStatus
  type: StatusItemType
}

// Writable source for background work, synced from the gateway's process
// registry (`terminal(background=true)` spawns) via `process.list`.
export const $backgroundStatusBySession = atom<Record<string, ComposerStatusItem[]>>({})
// When the backend snapshot behind each list arrived: the freshness the
// live-work roster compares against. Local removals (dismiss, auto-clear) carry
// the snapshot's stamp forward; they are not new backend data.
const backgroundWrittenAt = new WeakMap<readonly ComposerStatusItem[], number>()

// Stored session ids that still have background work the sidebar should mark
// with a hollow dot — waiting, running, ready, or a failure that has not
// lingered out. Distinct from the filled dot of an active LLM turn.
const PENDING_BACKGROUND_STATES = new Set<StatusItemState>(['failed', 'lost', 'ready', 'running', 'unknown', 'waiting'])

function sessionHasPendingBackground(items: readonly ComposerStatusItem[]): boolean {
  return items.some(item => PENDING_BACKGROUND_STATES.has(item.state))
}

/** Snapshot arrival time behind a live background list, or undefined when a
 *  local event/removal owns it. Read by the durable stored-id projection so an
 *  unrelated todo/goal/subagent update never refreshes a row's freshness. */
export function backgroundSnapshotWrittenAt(items: readonly ComposerStatusItem[]): number | undefined {
  return backgroundWrittenAt.get(items)
}

const runningBackgroundRows = (items: readonly ComposerStatusItem[] | undefined): HeldBackgroundItem[] =>
  (items ?? []).filter(
    (item): item is ComposerStatusItem & { state: 'running'; type: 'background' } =>
      item.type === 'background' && item.state === 'running'
  )

const storedIdForRuntime = (runtimeId: string): string => $sessionStates.get()[runtimeId]?.storedSessionId ?? runtimeId

/** A runtime's snapshot with no RUNNING row is authoritative evidence the
 *  stored conversation has nothing left to retain. Release the matching hold. */
export function noteBackgroundSettled(
  sid: string,
  items: readonly ComposerStatusItem[],
  previousItems: readonly ComposerStatusItem[] = []
): void {
  if (!sid || items.some(item => item.state === 'running')) {
    return
  }

  const storedId = storedIdForRuntime(sid)
  const hadRunning = previousItems.some(item => item.type === 'background' && item.state === 'running')
  const held = hasBackgroundHold(storedId)

  // An idle poll for a runtime that never ran anything (and has no hold to
  // release) is not a transition; writing it would churn the map forever.
  if (!hadRunning && !held) {
    return
  }

  releaseBackgroundHold(storedId)
  recordBackgroundSettled(sid, Date.now())
}

// Keep holds in sync with the actual transitions rather than deriving them
// inside the projection, which must stay a pure read of the atoms.
$backgroundStatusBySession.listen((statusItems, previous) => {
  for (const [runtimeId, items] of Object.entries(statusItems)) {
    if (items === previous[runtimeId]) {
      continue
    }

    const running = runningBackgroundRows(items)

    if (running.length === 0) {
      // Absence here is not proof of idle (a rebind clears the runtime feed
      // before the new one reports); settle / roster reads own release.
      continue
    }

    const writtenAt = backgroundSnapshotWrittenAt(items) ?? 0
    holdBackgroundRows(storedIdForRuntime(runtimeId), running, writtenAt)
  }
})

// A runtime disappearing or changing its stored binding is exactly the rebind
// window holds exist for: capture its live rows before the mapping is gone.
$storedIdByRuntime.listen((bindings, previous) => {
  const background = $backgroundStatusBySession.get()

  for (const [runtimeId, prevStoredId] of Object.entries(previous)) {
    const stillPresent = runtimeId in bindings
    const nextStoredId = bindings[runtimeId]

    if (!stillPresent) {
      pruneBackgroundSettled(runtimeId)
    }

    if (stillPresent && nextStoredId === prevStoredId) {
      continue
    }

    const running = runningBackgroundRows(background[runtimeId])

    if (running.length > 0) {
      holdBackgroundRows(prevStoredId ?? runtimeId, running, backgroundSnapshotWrittenAt(background[runtimeId]) ?? 0)
    }
  }

  // A hold captured under a runtime id migrates once the state names its
  // stored conversation.
  for (const [runtimeId, nextStoredId] of Object.entries(bindings)) {
    if (
      (runtimeId in previous && previous[runtimeId] === nextStoredId) ||
      !nextStoredId ||
      runtimeId === nextStoredId
    ) {
      continue
    }

    const held = $heldBackgroundByStoredId.get()[runtimeId]

    if (held) {
      holdBackgroundRows(nextStoredId, held.items, held.heardAt, held.touchedAt)
      releaseBackgroundHold(runtimeId)
    }
  }
})

// Stored session ids that still have pending background work. The sidebar row
// reads this for a hollow dot — distinct from the filled dot of an active LLM
// turn — so the user can tell at a glance "this session has something waiting
// or running in the background" even when the turn is idle.
//
// $backgroundStatusBySession is keyed by RUNTIME session id (gateway events
// and process.list both speak that); the sidebar row knows only the STORED id.
// $storedIdByRuntime bridges the two without firing on streamed message deltas,
// then lineageAliases covers whichever tip of that conversation a surface holds.
let backgroundRunningIds: readonly string[] = []
export const $backgroundRunningSessionIds = computed(
  [
    $backgroundStatusBySession,
    $storedIdByRuntime,
    $sessions,
    $portalProjectSessions,
    $liveWorkRoster,
    $liveWorkRosterRoutes,
    $backgroundSettledAtByRuntime
  ],
  (bg, bindings, sessions, projectSessions, roster, routes, settledAt) => {
    const ids = new Set<string>()
    const eventFedAt = new Map<string, number>()
    const lineageRows = sessionsWithHydratedProjects(sessions, projectSessions)

    for (const [runtimeId, items] of Object.entries(bg)) {
      if (items.length === 0) {
        continue
      }

      // Same fresh-chat fallback as the working/attention projections: before a
      // conversation is persisted its runtime id is the id surfaces key on.
      const aliases = lineageAliases(bindings[runtimeId] ?? runtimeId, lineageRows)

      if (hasAmbiguousRosterRoute(aliases, routes)) {
        continue
      }

      const writtenAt = backgroundWrittenAt.get(items) ?? -Infinity
      noteEventFed(eventFedAt, aliases, writtenAt)

      if (sessionHasPendingBackground(items) && !rosterSaysIdle(roster, 'background', aliases, writtenAt, routes)) {
        for (const alias of aliases) {
          ids.add(alias)
        }
      }
    }

    noteBackgroundSettledAt(eventFedAt, settledAt, bindings, lineageRows)

    // Rows no current event feed speaks for (off screen, every row after a reload).
    for (const alias of rosterLiveIds(roster, 'background', eventFedAt, lineageRows, routes)) {
      ids.add(alias)
    }

    return (backgroundRunningIds = stableArray(backgroundRunningIds, [...ids]))
  }
)

// Rows the user X-ed away. The registry keeps finished processes around for a
// while, so without this every refresh would resurrect a dismissed row.
const dismissedBySession = new Map<string, Set<string>>()

// Settled tasks self-clear. Success goes quick; failure lingers longer so its
// exit code stays readable (the output also lives in the transcript). Waiting
// and ready stay until a later snapshot says they settled. A manual X still
// drops a finished row at once.
const SUCCESS_LINGER_MS = 4_000
const FAILURE_LINGER_MS = 12_000

function autoDismissDelay(state: StatusItemState): number | null {
  if (state === 'running' || state === 'waiting' || state === 'ready') {
    return null
  }

  if (state === 'failed' || state === 'lost' || state === 'unknown') {
    return FAILURE_LINGER_MS
  }

  return SUCCESS_LINGER_MS
}

function releasedLiveWork(previous: StatusItemState | undefined, state: StatusItemState): boolean {
  const wasLive = previous === 'running' || previous === 'waiting'
  const stillLive = state === 'running' || state === 'waiting'

  return wasLive && !stillLive
}

function nativeBackgroundTitle(
  state: StatusItemState
): 'notifications.native.backgroundDoneTitle' | 'notifications.native.backgroundFailedTitle' {
  if (state === 'failed' || state === 'lost' || state === 'unknown') {
    return 'notifications.native.backgroundFailedTitle'
  }

  return 'notifications.native.backgroundDoneTitle'
}

const autoClearTimers = new Map<string, Map<string, ReturnType<typeof setTimeout>>>()

function scheduleAutoDismiss(sid: string, id: string, delayMs: number) {
  let timers = autoClearTimers.get(sid)

  if (timers?.has(id)) {
    return
  }

  if (!timers) {
    timers = new Map()
    autoClearTimers.set(sid, timers)
  }

  timers.set(
    id,
    setTimeout(() => {
      autoClearTimers.get(sid)?.delete(id)
      dismissBackgroundProcess(sid, id)
    }, delayMs)
  )
}

function cancelAutoDismiss(sid: string, id: string) {
  const timers = autoClearTimers.get(sid)

  if (!timers) {
    return
  }

  const timer = timers.get(id)

  if (timer !== undefined) {
    clearTimeout(timer)
    timers.delete(id)
  }
}

function cancelAllAutoDismiss(sid: string) {
  const timers = autoClearTimers.get(sid)

  if (!timers) {
    return
  }

  for (const timer of timers.values()) {
    clearTimeout(timer)
  }

  autoClearTimers.delete(sid)
}

const subToItem = (s: SubagentProgress): ComposerStatusItem => ({
  currentTool: s.currentTool,
  id: s.id,
  sessionId: s.sessionId,
  state: 'running',
  title: s.goal,
  type: 'subagent'
})

const todoToItem = (t: TodoItem, depth: number): ComposerStatusItem => ({
  depth,
  id: `todo:${t.id}`,
  state: t.status === 'in_progress' ? 'running' : 'done',
  title: t.content,
  todoStatus: t.status,
  type: 'todo'
})

const goalToItem = (goal: { detail?: string; status: GoalStatus; title: string }): ComposerStatusItem => ({
  currentTool: goal.detail,
  goalStatus: goal.status,
  id: 'goal:standing',
  state: goal.status === 'active' || goal.status === 'waiting' ? 'running' : 'done',
  title: goal.title,
  type: 'goal'
})

// The single thing the stack reads: a typed, merged item list per session.
//
// Identity contract: this computed's inputs churn constantly during a turn (a
// subagent tick, a 5s background poll, a todo update — in ANY session), but
// the merged output for most sessions is unchanged. Rebuilding fresh arrays
// and item objects every time handed every mounted composer stack a new
// reference per recompute — cross-session churn × open tiles. Stabilize both
// levels: an unchanged session keeps its previous array (and item objects),
// and a fully-unchanged map keeps its previous reference so `computed` skips
// the notify entirely ("preserve reference identity on no-ops").
// Compare only the rendered last non-empty output line: BackgroundCopy and
// BackgroundPreview display it, while earlier scrolled log lines or trailing
// blank lines in `process.list` must not invalidate `$statusItemsBySession`
// or `$durableStatusItemsByStoredSession` every 5s.
function visibleBackgroundOutputLine(output: string | undefined): string {
  if (!output) {
    return ''
  }

  const lines = output.split('\n')

  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const text = lines[index]!.replace(/\s+/g, ' ').trim()

    if (text) {
      return text
    }
  }

  return ''
}

export const sameStatusItem = (a: ComposerStatusItem, b: ComposerStatusItem) =>
  a.id === b.id &&
  a.type === b.type &&
  a.state === b.state &&
  a.title === b.title &&
  a.exitCode === b.exitCode &&
  a.startedEpochMs === b.startedEpochMs &&
  a.uptimeSeconds === b.uptimeSeconds &&
  a.currentTool === b.currentTool &&
  a.goalStatus === b.goalStatus &&
  a.todoStatus === b.todoStatus &&
  a.depth === b.depth &&
  a.sessionId === b.sessionId &&
  a.placeholder === b.placeholder &&
  visibleBackgroundOutputLine(a.output) === visibleBackgroundOutputLine(b.output)

export const stabilizeItems = (
  prev: ComposerStatusItem[] | undefined,
  next: ComposerStatusItem[]
): ComposerStatusItem[] => {
  if (!prev) {
    return next
  }

  const merged = next.map((item, i) => (prev[i] && sameStatusItem(prev[i], item) ? prev[i] : item))

  return merged.length === prev.length && merged.every((item, i) => item === prev[i]) ? prev : merged
}

let prevStatusItems: Record<string, ComposerStatusItem[]> = {}

export const $statusItemsBySession = computed(
  [$goalsBySession, $subagentsBySession, $backgroundStatusBySession, $todosBySession],
  (goals, subs, background, todos) => {
    const out: Record<string, ComposerStatusItem[]> = {}

    const push = (sid: string, items: ComposerStatusItem[]) => {
      if (items.length > 0) {
        out[sid] = out[sid] ? [...out[sid], ...items] : items
      }
    }

    for (const [sid, list] of Object.entries(todos)) {
      push(
        sid,
        todoTree(list).map(([t, depth]) => todoToItem(t, depth))
      )
    }

    for (const [sid, goal] of Object.entries(goals)) {
      push(sid, [goalToItem(goal)])
    }

    for (const [sid, list] of Object.entries(subs)) {
      push(sid, list.filter(s => s.status === 'running' || s.status === 'queued').map(subToItem))
    }

    for (const [sid, list] of Object.entries(background)) {
      push(sid, list)
    }

    let unchanged = Object.keys(prevStatusItems).length === Object.keys(out).length

    for (const sid of Object.keys(out)) {
      out[sid] = stabilizeItems(prevStatusItems[sid], out[sid]!)
      unchanged &&= out[sid] === prevStatusItems[sid]
    }

    return (prevStatusItems = unchanged ? prevStatusItems : out)
  }
)

// Fixed render order for the groups in the stack (top → bottom, above queue).
const TYPE_ORDER: readonly StatusItemType[] = ['goal', 'todo', 'subagent', 'background']

export interface StatusGroup {
  items: ComposerStatusItem[]
  type: StatusItemType
}

export function groupStatusItems(items: readonly ComposerStatusItem[]): StatusGroup[] {
  const byType = new Map<StatusItemType, ComposerStatusItem[]>()

  for (const item of items) {
    const list = byType.get(item.type)

    if (list) {
      list.push(item)
    } else {
      byType.set(item.type, [item])
    }
  }

  return TYPE_ORDER.filter(type => byType.has(type)).map(type => ({ items: byType.get(type)!, type }))
}

const writeBackground = (sid: string, items: ComposerStatusItem[], snapshotAt: number | undefined) => {
  const current = $backgroundStatusBySession.get()
  const next = { ...current }

  if (items.length > 0) {
    next[sid] = items

    if (snapshotAt !== undefined) {
      backgroundWrittenAt.set(items, snapshotAt)
    }
  } else {
    delete next[sid]
  }

  $backgroundStatusBySession.set(next)
}

// Filtering a snapshot changes its rows, not when or where it was read.
function writeFilteredBackground(sid: string, items: ComposerStatusItem[], previous: readonly ComposerStatusItem[]) {
  const origin = ambientSnapshots.get(previous)
  if (origin) {
    ambientSnapshots.set(items, origin)
  }
  writeBackground(sid, items, backgroundWrittenAt.get(previous))
}

// `tui_gateway` process.list entry (terminal_backends/process_registry.list_sessions + output_tail).
interface GatewayProcessEntry {
  attention?: string
  command?: string
  completion_reason?: string
  exit_code?: number
  output_tail?: string
  service_mode?: string
  session_id?: string
  started_epoch?: number
  status?: string
  uptime_seconds?: number
}

function namedAttention(value: string | undefined): StatusItemState | null {
  if (value === 'waiting' || value === 'running' || value === 'ready' || value === 'failed' || value === 'lost') {
    return value
  }

  return value ? 'unknown' : null
}

function unsettledService(proc: GatewayProcessEntry, exitCode: number | undefined): boolean {
  if (proc.service_mode !== 'await' && proc.service_mode !== 'notify') {
    return false
  }

  if (exitCode !== undefined) {
    return false
  }

  return (proc.completion_reason ?? '') !== 'exited'
}

function completionState(proc: GatewayProcessEntry, exitCode: number | undefined): StatusItemState {
  if (proc.completion_reason === 'lost') {
    return 'lost'
  }

  if (proc.completion_reason === 'killed') {
    return 'failed'
  }

  if (exitCode) {
    return 'failed'
  }

  return unsettledService(proc, exitCode) ? 'unknown' : 'done'
}

function backgroundState(proc: GatewayProcessEntry, exitCode: number | undefined): StatusItemState {
  const attention = namedAttention(proc.attention)

  if (attention) {
    return attention
  }

  if (proc.status !== 'exited') {
    return proc.service_mode === 'await' ? 'waiting' : 'running'
  }

  return completionState(proc, exitCode)
}

function startedEpochMs(epoch: number | undefined): number | undefined {
  return typeof epoch === 'number' && epoch > 0 ? epoch * 1000 : undefined
}

function snapshotUptime(seconds: number | undefined): number | undefined {
  return typeof seconds === 'number' && seconds >= 0 ? seconds : undefined
}

const toBackgroundItem = (proc: GatewayProcessEntry): ComposerStatusItem => {
  const exitCode = typeof proc.exit_code === 'number' ? proc.exit_code : undefined

  return {
    exitCode,
    id: proc.session_id ?? '',
    output: proc.output_tail || undefined,
    startedEpochMs: startedEpochMs(proc.started_epoch),
    state: backgroundState(proc, exitCode),
    title: (proc.command ?? '').split('\n')[0]!.trim() || 'background process',
    type: 'background',
    uptimeSeconds: snapshotUptime(proc.uptime_seconds)
  }
}

const sameItem = (a: ComposerStatusItem, b: ComposerStatusItem) =>
  a.state === b.state &&
  a.title === b.title &&
  a.output === b.output &&
  a.exitCode === b.exitCode &&
  a.startedEpochMs === b.startedEpochMs &&
  a.uptimeSeconds === b.uptimeSeconds

function backgroundOwner(runtimeId: string) {
  return runtimeSessionOwner(runtimeId) ?? knownOwnerForSession(runtimeId)
}

function ownedCompressionTip(
  stored: string,
  owner: ReturnType<typeof knownOwnerForSession>,
  rows: ReturnType<typeof sessionsWithHydratedProjects>
) {
  return rows.find((row: (typeof rows)[number] & { connection_id?: string | null; profile?: string | null }) => {
    if (row.id !== stored || (!row._lineage_root_id && !row._lineage_ids?.length)) {
      return false
    }
    if (!row.connection_id) {
      // Legacy metadata describes the profile only. The two runtime owners
      // must still match in full before any row can be retired.
      const profile = typeof owner === 'string' ? owner : (owner?.targetProfile ?? owner?.profile)
      return sameSessionOwner(profile, row.profile)
    }
    const route = sessionOwnerRouteFromRow({ connection_id: row.connection_id, profile: row.profile ?? 'default' })
    return route && sessionOwnerMatchesRoute(owner, route)
  })
}

function notifyFinishedJobs(
  sid: string,
  prev: ComposerStatusItem[],
  fresh: Map<string, ComposerStatusItem>,
  retired: ReadonlySet<string>
) {
  // running → exited since the last snapshot = a background process just finished.
  const prevState = new Map(prev.map(item => [item.id, item.state]))

  for (const [id, item] of fresh) {
    const previous = prevState.get(id)

    if (releasedLiveWork(previous, item.state) || (item.state !== 'running' && retired.has(id))) {
      let body = item.title

      if (item.exitCode !== undefined) {
        body += ` (exit ${item.exitCode})`
      }

      if (item.output) {
        const tailLines = item.output.trim().split('\n').slice(-3)

        if (tailLines.length > 0) {
          body += '\n' + tailLines.join('\n')
        }
      }

      dispatchNativeNotification({
        body,
        kind: 'backgroundDone',
        sessionId: sid,
        title: translateNow(nativeBackgroundTitle(item.state))
      })
    }
  }
}

// A resumed pane can leave the previous runtime mounted. Its last running
// snapshot must not outlive a newer authoritative list for the same chat.
// Only the lineage tip covers its ancestors, never the other way round.
function retireSupersededRows(sid: string, running: ReadonlySet<string>, issued: number) {
  const retired = new Set<string>()
  const background = $backgroundStatusBySession.get()
  const pending = new Map([...pendingRefreshes.values()].map(read => [read.sid, read.socket]))
  const peers = new Set([...Object.keys(background), ...pending.keys()])
  peers.delete(sid)
  if (!peers.size) {
    return retired
  }

  const stored = storedIdForRuntime(sid)
  const rows = sessionsWithHydratedProjects($sessions.get(), $portalProjectSessions.get())
  const aliases = lineageAliases(stored, rows)

  if (hasAmbiguousRosterRoute(aliases, $liveWorkRosterRoutes.get())) {
    return retired
  }

  const owner = backgroundOwner(sid)
  const tip = aliases.length > 1 ? ownedCompressionTip(stored, owner, rows) : undefined

  for (const other of peers) {
    if ((refreshAppliedBySession.get(other) ?? 0) > issued) {
      continue
    }

    const key = storedIdForRuntime(other)
    if (key !== stored && key !== tip?._lineage_root_id && !tip?._lineage_ids?.includes(key)) {
      continue
    }

    const peer = backgroundOwner(other)
    const socket = pendingRefreshes.get(issued)?.socket
    const items = background[other]
    const peerSocket = items ? ambientSnapshots.get(items)?.deref() : pending.get(other)
    const sameSocket = !owner && !peer && socket && socket === peerSocket
    if (!sameSocket && !sameSessionOwner(owner, peer)) {
      continue
    }

    // Even a peer's first read may arrive late with a now-finished job.
    refreshAppliedBySession.set(other, issued)
    if (!items) {
      continue
    }

    const kept = items.filter(item => {
      if (item.state !== 'running' || running.has(item.id)) {
        return true
      }
      retired.add(item.id)
      return false
    })

    if (kept.length !== items.length) {
      writeFilteredBackground(other, kept, items)
      noteBackgroundSettled(other, kept, items)
    }
  }
  return retired
}

/**
 * Layout-stable sync of the registry snapshot into the store: existing rows
 * keep their position (status flips happen in place, never reorder), new
 * processes append, dismissed ids stay gone, and unchanged rows keep their
 * object identity so memoised rows skip re-rendering.
 */
export function reconcileBackgroundProcesses(sid: string, procs: GatewayProcessEntry[], issued = ++refreshSequence) {
  if (issued <= (refreshAppliedBySession.get(sid) ?? 0)) {
    return
  }
  refreshAppliedBySession.set(sid, issued)
  const retired = retireSupersededRows(
    sid,
    new Set(procs.filter(proc => proc.status !== 'exited').map(proc => proc.session_id ?? '')),
    issued
  )
  const dismissed = dismissedBySession.get(sid)

  const fresh = new Map(
    procs
      .filter(proc => proc.session_id && !dismissed?.has(proc.session_id))
      .map(proc => [proc.session_id!, toBackgroundItem(proc)])
  )

  const prev = $backgroundStatusBySession.get()[sid] ?? []

  notifyFinishedJobs(sid, prev, fresh, retired)

  const kept = prev.flatMap(old => {
    const next = fresh.get(old.id)
    fresh.delete(old.id)

    return next ? [sameItem(old, next) ? old : next] : []
  })

  const next = [...kept, ...fresh.values()]

  // A snapshot with no RUNNING row is authoritative proof the session has no
  // live background process. Record when it arrived so the durable stored-id
  // projection can release a held row from a previous runtime binding.
  noteBackgroundSettled(sid, next, prev)

  // Dismissals only need remembering while the registry still reports the id.
  if (dismissed) {
    const reported = new Set(procs.map(proc => proc.session_id))

    for (const id of dismissed) {
      if (!reported.has(id)) {
        dismissed.delete(id)
      }
    }
  }

  // Waiting and ready stay until the server drops them. Lost and unknown use
  // the failure linger; a settled exit still uses the short success linger.
  const finishedDelay = new Map(
    next.flatMap(item => {
      const delay = autoDismissDelay(item.state)

      return delay === null ? [] : [[item.id, delay] as const]
    })
  )

  for (const [id, delay] of finishedDelay) {
    scheduleAutoDismiss(sid, id, delay)
  }

  for (const id of [...(autoClearTimers.get(sid)?.keys() ?? [])]) {
    if (!finishedDelay.has(id)) {
      cancelAutoDismiss(sid, id)
    }
  }

  if (next.length === prev.length && next.every((item, i) => item === prev[i])) {
    return
  }

  const socket = pendingRefreshes.get(issued)?.socket
  if (socket) {
    ambientSnapshots.set(next, new WeakRef(socket))
  }
  writeBackground(sid, next, Date.now())
}

// Per-session `process.list` ordering: each call takes the next issued number,
// and a response applies only if it is newer than the last one applied (or the
// floor a rewind reset raised). A slow earlier read (e.g. from mount before a
// background spawn) never overwrites a newer snapshot, while overlapping reads
// that each outlive the 5s poll still land, and a newer read that fails doesn't
// discard an older success.
let refreshSequence = 0
// Ownerless reads only cover each other if dispatched through the same socket.
const pendingRefreshes = new Map<number, { sid: string; socket?: object }>()
const ambientSnapshots = new WeakMap<readonly ComposerStatusItem[], WeakRef<object>>()
const refreshAppliedBySession = new Map<string, number>()
const latestRefreshBySession = new Map<
  string,
  { clock: number; gateway: object; ok: boolean; pending: boolean; settled: Promise<boolean> }
>()

/** True (or a promise resolving true) when a `process.list` for `sid` on the
 *  current gateway started strictly after `sinceClock` and succeeded (or is
 *  still in flight). Callers that defer to an in-flight read wait on the
 *  returned promise and retry if it fails. */
export function backgroundRefreshSince(sid: string, sinceClock: number): boolean | Promise<boolean> {
  const gateway = $gateway.get()
  const entry = latestRefreshBySession.get(sid)

  if (!gateway || !entry || entry.gateway !== gateway || entry.clock <= sinceClock) {
    return false
  }

  return entry.pending ? entry.settled : entry.ok
}

// Coalesce `agent.terminal.output` discovery probes per (session, process) so a
// burst of output chunks from a newly spawned process triggers at most one
// `process.list` per cooldown window while still surfacing unlisted rows fast.
const OUTPUT_PROBE_COOLDOWN_MS = 5_000
const outputProbeAtByKey = new Map<string, number>()

export function resetBackgroundPollingGuard(sid?: string): void {
  resetRuntimeGoneGuard(sid)

  if (sid) {
    latestRefreshBySession.delete(sid)
    const prefix = `${sid}\0`

    for (const key of outputProbeAtByKey.keys()) {
      if (key.startsWith(prefix)) {
        outputProbeAtByKey.delete(key)
      }
    }

    return
  }

  latestRefreshBySession.clear()
  outputProbeAtByKey.clear()
}

/** Trigger a coalesced `process.list` when live `agent.terminal.output` arrives
 *  for a background process not yet listed in `$backgroundStatusBySession`. */
export function ensureBackgroundProcessListed(sid: string, processId: string): void {
  if (!sid || !processId || isSessionGone(sid)) {
    return
  }

  if (($backgroundStatusBySession.get()[sid] ?? []).some(item => item.id === processId)) {
    return
  }

  if (dismissedBySession.get(sid)?.has(processId)) {
    return
  }

  const key = `${sid}\0${processId}`
  const now = Date.now()
  const last = outputProbeAtByKey.get(key)

  if (last !== undefined && now - last < OUTPUT_PROBE_COOLDOWN_MS) {
    return
  }

  outputProbeAtByKey.set(key, now)
  void refreshBackgroundProcesses(sid)
}

/** Pull the session's live process snapshot from the gateway. */
export async function refreshBackgroundProcesses(sid: string): Promise<void> {
  const gateway = $gateway.get()

  if (!sid || !gateway || isSessionGone(sid)) {
    return
  }

  const seq = ++refreshSequence
  const clock = nextSessionClock()
  let resolveSettled!: (ok: boolean) => void
  const settled = new Promise<boolean>(resolve => {
    resolveSettled = resolve
  })
  const entry = { clock, gateway, ok: false, pending: true, settled }
  latestRefreshBySession.set(sid, entry)
  pendingRefreshes.set(seq, knownOwnerForSession(sid) ? { sid } : { sid, socket: gateway })
  const rebinds = sessionRebindCount(sid)

  try {
    const result = await requestForOwnedSession<{ processes?: GatewayProcessEntry[] }>(
      sid,
      ambientRequestFor(gateway),
      'process.list',
      { session_id: sid }
    )

    entry.ok = true
    entry.pending = false
    resolveSettled(true)

    if (seq <= (refreshAppliedBySession.get(sid) ?? 0)) {
      return
    }

    reconcileBackgroundProcesses(sid, result?.processes ?? [], seq)
    // The binding answered, so it is healthy: refund the stored session's
    // recovery budget (a heal that stuck must not count against the next one).
    noteRuntimeAlive(sid)
  } catch (error) {
    entry.ok = false
    entry.pending = false
    resolveSettled(false)

    // A gone session never comes back under this runtime id: stop polling it,
    // or the 5s timer hammers the gateway with 4001s for the window's lifetime.
    // Unless the verdict is stale: a newer read already landed (or a rewind
    // raised the floor), or the session rebound since this read went out. An
    // accepted verdict raises the floor so an older success can't paint rows
    // that nothing will poll again.
    if (isSessionGoneForBackgroundPolling(error)) {
      if (seq > (refreshAppliedBySession.get(sid) ?? 0) && sessionRebindCount(sid) === rebinds) {
        refreshAppliedBySession.set(sid, seq)
        markSessionGone(sid)
      }

      return
    }

    // Transient socket loss — the next trigger (event or poll) retries.
  } finally {
    pendingRefreshes.delete(seq)
  }
}

/** X on a finished row: drop it now and keep it dropped across refreshes. */
export function dismissBackgroundProcess(sid: string, id: string) {
  cancelAutoDismiss(sid, id)

  const dismissed = dismissedBySession.get(sid) ?? new Set<string>()
  dismissed.add(id)
  dismissedBySession.set(sid, dismissed)

  const list = $backgroundStatusBySession.get()[sid] ?? []

  const remaining = list.filter(item => item.id !== id)

  writeFilteredBackground(sid, remaining, list)
  noteBackgroundSettled(sid, remaining, list)
}

// kill_all's own confirmed-stop predicate: status killed or already_exited, and
// no scope_stop_failed. A service stop confirms only by returning that killed
// snapshot. running, unresolved, error, not_found, and unknown are not a stop.
const CONFIRMED_STOP_STATUSES = new Set(['already_exited', 'killed'])
const STOP_FAILED = 'Could not stop the process'

function killConfirmed(result: unknown): boolean {
  if (!result || typeof result !== 'object') {
    return false
  }

  const status = (result as { status?: unknown }).status

  if (typeof status !== 'string' || !CONFIRMED_STOP_STATUSES.has(status)) {
    return false
  }

  return !Object.prototype.hasOwnProperty.call(result, 'scope_stop_failed')
}

function stopFailure(result: unknown): Error {
  if (result && typeof result === 'object') {
    const row = result as { error?: unknown; note?: unknown }
    const detail = typeof row.error === 'string' ? row.error : typeof row.note === 'string' ? row.note : ''

    if (detail) {
      return new Error(detail)
    }
  }

  return new Error('Stop was not confirmed')
}

function paintUnknown(sid: string, id: string): void {
  const list = $backgroundStatusBySession.get()[sid] ?? []
  let changed = false

  const next = list.map(item => {
    if (item.id !== id || item.state === 'unknown') {
      return item
    }

    changed = true

    return { ...item, state: 'unknown' as const }
  })

  if (!changed) {
    return
  }

  writeBackground(sid, next, backgroundWrittenAt.get(list))
}

function holdUnconfirmedStop(sid: string, id: string, error: unknown): void {
  paintUnknown(sid, id)
  notifyError(error, STOP_FAILED)
}

function applyKillOutcome(sid: string, id: string, result: unknown): void {
  if (killConfirmed(result)) {
    dismissBackgroundProcess(sid, id)

    return
  }

  notifyError(stopFailure(result), STOP_FAILED)
}

function awaitsStopConfirmation(state: StatusItemState): boolean {
  return state === 'running' || state === 'waiting' || state === 'unknown'
}

async function settleBackgroundStop(sid: string, id: string): Promise<void> {
  const gateway = $gateway.get()

  if (isSessionGone(sid) || !gateway) {
    holdUnconfirmedStop(sid, id, new Error(isSessionGone(sid) ? 'Gateway session is gone' : 'Gateway is not connected'))

    return
  }

  try {
    applyKillOutcome(
      sid,
      id,
      await requestForOwnedSession(sid, ambientRequestFor(gateway), 'process.kill', {
        process_id: id,
        session_id: sid
      })
    )
  } catch (err) {
    if (isSessionGoneForBackgroundPolling(err)) {
      markSessionGone(sid)
      holdUnconfirmedStop(sid, id, err)

      return
    }

    notifyError(err, STOP_FAILED)
  }
}

/** X on a waiting or running row. Drop it only after process.kill returns a
 *  confirmed terminal snapshot. A resolved running/unresolved/error result, a
 *  disconnected gateway, or a gone runtime leaves the row up. */
export async function stopBackgroundProcess(sid: string, id: string): Promise<void> {
  await settleBackgroundStop(sid, id)
}

/**
 * Rewind cleanup. Settled rows leave with the discarded turns. A waiting,
 * running, or unknown row stays until its own process.kill confirms a stop
 * or a later snapshot drops it. Rewind itself does not wait on that kill.
 */
export function resetSessionBackground(sid: string) {
  if (!sid) {
    return
  }

  // Every read already in flight belongs to the abandoned timeline.
  refreshAppliedBySession.set(sid, refreshSequence)
  const prefix = `${sid}\0`

  for (const key of outputProbeAtByKey.keys()) {
    if (key.startsWith(prefix)) {
      outputProbeAtByKey.delete(key)
    }
  }

  cancelAllAutoDismiss(sid)

  const list = $backgroundStatusBySession.get()[sid] ?? []
  const dismissed = dismissedBySession.get(sid) ?? new Set<string>()
  const kept: ComposerStatusItem[] = []

  for (const item of list) {
    if (!awaitsStopConfirmation(item.state)) {
      dismissed.add(item.id)

      continue
    }

    kept.push(item)
  }

  dismissedBySession.set(sid, dismissed)
  writeBackground(sid, kept, backgroundWrittenAt.get(list))
  noteBackgroundSettled(sid, kept, list)

  for (const item of kept) {
    void settleBackgroundStop(sid, item.id)
  }
}
