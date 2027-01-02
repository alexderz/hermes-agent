/**
 * Projects desktop plugin: linked thread anchors in the assistant footer, a
 * read-only composer bar for settled threads, a compact trailing sidebar thread
 * badge, and the one unified right-side `projects:panel` while any linked
 * threads or active work exist. Every contribution collapses to nothing when
 * Projects state is empty, so stock views are unaffected.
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
  type RouteContribution,
  ROUTES_AREA,
  SESSION_ROW_AREAS,
  type SessionRowSlotProps,
  SIDEBAR_NAV_AREA,
  type SidebarNavContribution,
  Tip,
  TRANSCRIPT_MESSAGE_FOOTER_AREA,
  type TranscriptMessageFooterContribution,
  type TranscriptMessageFooterProps,
  useValue
} from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'

import { ProjectsMessageFooter } from './message-footer'
import { ProjectsPanel } from './projects-panel'
import { resolveSettledComposerLock } from './settled-composer-bar'
import { $projectsThreads, $projectsWorkItems, setProjectsActions, threadBySessionId } from './store'

const ID = 'projects'
const PANE_ID = 'panel'

export interface ProjectsContext {
  onDispose: PluginContext['onDispose']
  register: PluginContext['register']
}

export interface ProjectsHost {
  openSession?: (storedSessionId: string) => Promise<void> | void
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
    disposers.splice(0).forEach(release => release())
    setProjectsActions({})
  }

  ctx.onDispose(dispose)

  return dispose
}

const plugin: HermesPlugin = {
  defaultEnabled: true,
  description:
    'Unified Projects: linked thread anchors, settled read-only threads with follow-up, settlement outcomes and handoff links, and one Projects panel with Work and Threads.',
  id: ID,
  name: 'Projects',
  register: ctx => {
    registerProjects(ctx, {
      openSession: typeof host.openSession === 'function' ? sessionId => host.openSession(sessionId) : undefined
    })
  }
}

export default plugin
