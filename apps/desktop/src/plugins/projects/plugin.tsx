/**
 * Projects desktop plugin: linked thread anchors in the assistant footer, a
 * read-only composer bar for settled threads, a compact trailing sidebar thread
 * badge, the absorbed role badge (`SESSION_ROW_AREAS.lead`) and owner-first
 * project ordering (`projectSession.order`), and the one unified right-side
 * `projects:panel` while any linked threads or active work exist. Live state is
 * hydrated from this plugin's own REST namespace per `(connectionId, profile)`
 * scope. Every contribution collapses to nothing when Projects state is empty,
 * so stock views are unaffected.
 */

import {
  Codicon,
  COMPOSER_LOCK_AREA,
  type ComposerLockContext,
  type ComposerLockProvider,
  type HermesPlugin,
  host,
  PANES_AREA,
  type PluginContext,
  PROJECT_SESSION_ORDER_AREA,
  type RouteContribution,
  ROUTES_AREA,
  SESSION_ROW_AREAS,
  type SessionRowLeadProps,
  type SessionRowSlotProps,
  SIDEBAR_NAV_AREA,
  type SidebarNavContribution,
  Tip,
  TRANSCRIPT_MESSAGE_FOOTER_AREA,
  type TranscriptMessageFooterContribution,
  type TranscriptMessageFooterProps,
  useValue
} from '@hermes/plugin-sdk'
import type { ReadableAtom } from 'nanostores'
import type { ReactNode } from 'react'

import { createFollowUpThread, fetchProjectsState } from './api'
import { ProjectsMessageFooter } from './message-footer'
import { createProjectOwnerOrder } from './owner-order'
import { ProjectsPanel } from './projects-panel'
import { ProjectsRoleBadge } from './role-badge'
import { normalizeConnectionName, normalizeProfileName } from './roles'
import { resolveSettledComposerLock } from './settled-composer-bar'
import {
  $projectsThreads,
  $projectsWorkItems,
  activateProjectsScope,
  applyProjectsSnapshot,
  cacheProjectsThreadInScope,
  projectsScopeKey,
  setProjectsActions,
  threadBySessionId,
  upsertProjectsThread
} from './store'

const ID = 'projects'
const PANE_ID = 'panel'

const STATE_EVENTS = [
  'plugin.projects.threads.changed',
  'plugin.projects.work.changed',
  'plugin.projects.assignments.changed',
  'plugin.projects.roles.changed'
] as const

export interface ProjectsContext {
  onDispose: PluginContext['onDispose']
  onEvent?: PluginContext['onEvent']
  register: PluginContext['register']
  rest?: PluginContext['rest']
}

export interface ProjectsHost {
  connectionId?: ReadableAtom<null | string>
  gateway?: ReadableAtom<string>
  openSession?: (storedSessionId: string) => Promise<void> | void
  profile?: ReadableAtom<string>
}

function readAtom<T>(atomLike: ReadableAtom<T> | undefined, fallback: T): T {
  try {
    return atomLike && typeof atomLike.get === 'function' ? atomLike.get() : fallback
  } catch {
    return fallback
  }
}

/** Compact sidebar marker: only for sessions that ARE linked project threads,
 *  and never toggling `data-has-status` (owned by session-questions). */
export function ProjectsThreadSidebarBadge({ sessionId }: SessionRowSlotProps): ReactNode {
  const threads = useValue($projectsThreads)
  const thread = threadBySessionId(threads, sessionId)

  if (!thread) {
    return null
  }

  const settled = thread.state === 'settled'
  const label = settled ? 'Settled project thread' : 'Project thread'

  return (
    <Tip label={label}>
      <span
        aria-label={label}
        className="inline-flex shrink-0 items-center text-muted-foreground"
        data-testid="projects-session-thread-badge"
        role="img"
      >
        <Codicon name={settled ? 'lock' : 'comment-discussion'} size="0.75rem" />
      </span>
    </Tip>
  )
}

export function registerProjects(ctx: ProjectsContext, adapter: ProjectsHost = {}): () => void {
  let disposed = false
  const disposers: Array<() => void> = []
  const paneDisposers: Array<() => void> = []

  setProjectsActions({
    onOpenThread: thread => {
      void adapter.openSession?.(thread.threadSessionId)
    },
    onFollowUpFromSettlement: async input => {
      const startScope = readScope()
      const source = $projectsThreads.get().find(thread => thread.threadSessionId === input.fromThreadId)

      if (!source || source.state !== 'settled' || !source.settlement) {
        throw new Error('Only settled threads can start a follow-up.')
      }

      if (!ctx.rest) {
        throw new Error('Follow-up is unavailable.')
      }

      const realThread = await createFollowUpThread({ rest: ctx.rest }, source.threadSessionId)

      cacheProjectsThreadInScope(startScope, realThread)

      if (!disposed && readScope() === startScope) {
        upsertProjectsThread(realThread)
        await adapter.openSession?.(realThread.threadSessionId)
      }
    }
  })

  disposers.push(
    ctx.register({
      area: TRANSCRIPT_MESSAGE_FOOTER_AREA,
      data: {
        render: (props: TranscriptMessageFooterProps) => <ProjectsMessageFooter {...props} />
      } satisfies TranscriptMessageFooterContribution,
      id: 'message-footer'
    })
  )
  disposers.push(
    ctx.register({
      area: COMPOSER_LOCK_AREA,
      data: {
        resolve: ({ sessionId }: ComposerLockContext) => resolveSettledComposerLock(sessionId),
        subscribe: (onChange: () => void) => $projectsThreads.listen(onChange)
      } satisfies ComposerLockProvider,
      id: 'composer-lock'
    })
  )
  disposers.push(
    ctx.register({
      area: SESSION_ROW_AREAS.trailing,
      data: {
        render: (props: SessionRowSlotProps) => <ProjectsThreadSidebarBadge {...props} />
      },
      id: 'sidebar-thread'
    })
  )
  disposers.push(
    ctx.register({
      area: SESSION_ROW_AREAS.lead,
      data: {
        render: (props: SessionRowLeadProps) => <ProjectsRoleBadge {...props} />
      },
      id: 'role-badge'
    })
  )

  // ── live hydration, strictly per (connectionId, profile) scope ───────────
  const rest = ctx.rest
  const readProfile = () => normalizeProfileName(readAtom(adapter.profile, 'default'))
  const readConnection = () => {
    const normalized = normalizeConnectionName(readAtom(adapter.connectionId, null))
    return normalized === 'local' ? undefined : normalized
  }
  const readScope = () => projectsScopeKey(readConnection(), readProfile())
  const readRestScope = () => {
    const profile = readProfile()
    const connectionId = readConnection()
    return { ...(connectionId ? { connectionId } : {}), profile }
  }

  let activeScopeKey = readScope()
  let requestSeq = 0
  let inFlightKey: null | string = null

  const refresh = (force: boolean) => {
    if (disposed || !rest) {
      return
    }

    const key = readScope()

    if (!force && inFlightKey === key) {
      return
    }

    const seq = ++requestSeq
    inFlightKey = key

    void fetchProjectsState({ rest }, readRestScope())
      .then(snapshot => {
        if (disposed || seq !== requestSeq || readScope() !== key) {
          return
        }

        applyProjectsSnapshot(key, snapshot)
      })
      .catch(() => undefined)
      .finally(() => {
        if (seq === requestSeq) {
          inFlightKey = null
        }
      })
  }

  const syncScope = (force: boolean) => {
    if (disposed) {
      return
    }

    const next = readScope()

    if (next === activeScopeKey) {
      if (force) {
        refresh(true)
      }

      return
    }

    activeScopeKey = next
    requestSeq += 1
    inFlightKey = null
    activateProjectsScope(next)
    refresh(true)
  }

  activateProjectsScope(activeScopeKey)
  refresh(false)

  if (adapter.profile && typeof adapter.profile.listen === 'function') {
    disposers.push(adapter.profile.listen(() => syncScope(false)))
  }

  if (adapter.connectionId && typeof adapter.connectionId.listen === 'function') {
    disposers.push(adapter.connectionId.listen(() => syncScope(false)))
  }

  if (adapter.gateway && typeof adapter.gateway.listen === 'function') {
    let lastGateway = readAtom(adapter.gateway, 'open')

    disposers.push(
      adapter.gateway.listen(next => {
        const previous = lastGateway
        lastGateway = next

        if (next === 'open' && previous !== 'open') {
          refresh(true)
        }
      })
    )
  }

  if (ctx.onEvent) {
    for (const event of STATE_EVENTS) {
      disposers.push(
        ctx.onEvent(event, () => {
          if (!disposed) {
            refresh(true)
          }
        })
      )
    }
  }

  const ownerOrder = createProjectOwnerOrder({
    connectionId: adapter.connectionId,
    onNeedsState: force => refresh(force),
    profile: adapter.profile
  })

  disposers.push(ownerOrder.dispose)
  disposers.push(
    ctx.register({
      area: PROJECT_SESSION_ORDER_AREA,
      data: ownerOrder.contribution,
      id: 'owner-order'
    })
  )

  // ── unified panel / page / sidebar nav while data exists ─────────────────
  const disposePane = () => {
    paneDisposers.splice(0).forEach(release => release())
  }

  // The panel, its page and its sidebar entry exist only while Projects has at
  // least one linked thread or active work item — no data, no pane, no DOM.
  const syncPane = () => {
    if (disposed) {
      return
    }

    const hasData = $projectsWorkItems.get().length > 0 || $projectsThreads.get().length > 0

    if (hasData && paneDisposers.length === 0) {
      paneDisposers.push(
        ctx.register({
          area: PANES_AREA,
          data: {
            closeBehavior: 'dismiss',
            collapsible: true,
            dock: { enforce: true, pane: 'files', pos: 'center' },
            narrowRevealWhenHidden: true,
            placement: 'right',
            tabLead: () => <Codicon name="project" size="0.8125rem" />,
            tabTitle: () => 'Projects',
            tabTitleText: () => 'Projects',
            toolPanel: true
          },
          id: PANE_ID,
          render: () => <ProjectsPanel />,
          title: 'Projects'
        })
      )
      paneDisposers.push(
        ctx.register({
          area: ROUTES_AREA,
          data: { path: '/projects' } satisfies RouteContribution,
          id: 'page',
          render: () => <ProjectsPanel />
        })
      )
      paneDisposers.push(
        ctx.register({
          area: SIDEBAR_NAV_AREA,
          data: { codicon: 'project', label: 'Projects', path: '/projects' } satisfies SidebarNavContribution,
          id: 'nav',
          order: 48
        })
      )

      return
    }

    if (!hasData && paneDisposers.length > 0) {
      disposePane()
    }
  }

  disposers.push($projectsWorkItems.listen(syncPane))
  disposers.push($projectsThreads.listen(syncPane))
  disposers.push(disposePane)
  syncPane()

  const dispose = () => {
    if (disposed) {
      return
    }

    disposed = true
    requestSeq += 1
    inFlightKey = null
    disposers.splice(0).forEach(release => release())
    disposePane()
    ownerOrder.dispose()
    setProjectsActions({})
  }

  ctx.onDispose(dispose)

  return dispose
}

const plugin: HermesPlugin = {
  defaultEnabled: true,
  description:
    'Unified Projects: linked thread anchors, settled read-only threads with follow-up, settlement outcomes and handoff links, role badges with owner-first ordering, and one Projects panel with Work and Threads.',
  id: ID,
  name: 'Projects',
  register: ctx => {
    registerProjects(ctx, {
      connectionId: host.state.connectionId,
      gateway: host.state.gateway,
      openSession: typeof host.openSession === 'function' ? sessionId => host.openSession(sessionId) : undefined,
      profile: host.state.profile
    })
  }
}

export default plugin
