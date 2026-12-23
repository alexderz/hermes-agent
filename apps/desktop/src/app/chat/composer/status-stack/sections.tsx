import { type ReactNode, useEffect } from 'react'

import { BillingBanner } from '@/components/billing-banner'
import { StatusSection } from '@/components/chat/status-section'
import { FreeTierNoticeStrip } from '@/components/free-tier/notice-strip'
import { SharedMetricsConsentStrip } from '@/components/shared-metrics/consent-strip'
import { Codicon } from '@/components/ui/codicon'
import { ContribBoundary } from '@/contrib/react/boundary'
import { registry } from '@/contrib/registry'
import type { Contribution } from '@/contrib/types'
import type { Translations } from '@/i18n'
import { type TodoItem, todoTree } from '@/lib/todos'
import type { SessionControlEntry } from '@/store/session-control'

import { STATUS_STACK_AREAS, type StatusStackRowContribution, type StatusStackRowProps } from '../contrib'

import { SessionControlSections, type SessionControlSectionsProps } from './session-control'
import { StatusItemRow } from './status-row'

/** One memory-only piece of status chrome, in paint order. */
export interface StatusStackSection {
  key: string
  node: ReactNode
}

/** The card's chrome above the queue, as already-read facts: a claim (from the
 *  stores and the contribution areas) and what to draw when it holds. */
export interface StatusStackChromeInputs {
  /** The billing wall of THIS session. */
  billing: boolean
  /** The structured controls of THIS session, when they have anything to draw. */
  control: SessionControlEntry | undefined
  freeTierNotice: boolean
  sharedMetricsOffer: boolean
  /** Already narrowed to THIS session's controls by `drawableControl`. */
  sessionId: null | string
  onSubmit?: SessionControlSectionsProps['onSubmit']
}

/** What the structured controls would draw, or undefined when they have
 *  nothing: an error, a goal, a loop, or a heartbeat. */
export function drawableControl(entry: SessionControlEntry | undefined): SessionControlEntry | undefined {
  return entry?.error || entry?.snapshot?.goal || entry?.snapshot?.loop || entry?.snapshot?.heartbeat
    ? entry
    : undefined
}

/** Billing wall, then the offers, then the structured controls: a blocker
 *  outranks an offer, which outranks what the session is itself doing. */
export function statusStackChromeSections({
  billing,
  control,
  freeTierNotice,
  onSubmit,
  sessionId,
  sharedMetricsOffer
}: StatusStackChromeInputs): StatusStackSection[] {
  const sections: StatusStackSection[] = []

  // Rendered here (not as a composer-disable) so slash commands stay usable.
  if (billing && sessionId) {
    sections.push({ key: 'billing', node: <BillingBanner sessionId={sessionId} /> })
  }

  // The strip retires itself the moment any of its actions acks the notice.
  if (freeTierNotice) {
    sections.push({ key: 'free-tier', node: <FreeTierNoticeStrip /> })
  }

  if (sharedMetricsOffer) {
    sections.push({ key: 'shared-metrics', node: <SharedMetricsConsentStrip /> })
  }

  if (control && sessionId) {
    sections.push({
      key: 'session-control',
      node: (
        <SessionControlSections
          displaySessionId={sessionId}
          entry={control}
          onSubmit={onSubmit}
          sessionId={sessionId}
        />
      )
    })
  }

  return sections
}

const rowData = (contribution: Contribution) => contribution.data as Partial<StatusStackRowContribution> | undefined

/** Whether a `statusStack.rows` contribution claims a row in `sessionId`
 *  right now. The contract needs both halves, and a throwing `present()`
 *  counts as absent. The card and `useSessionStatusPresence` both ask this, so
 *  they agree; it runs outside render, so `present()` must be hook-free. */
export function statusRowPresent(contribution: Contribution, sessionId: null | string): boolean {
  const row = rowData(contribution)

  if (typeof row?.present !== 'function' || typeof row.render !== 'function') {
    return false
  }

  try {
    return row.present(sessionId) === true
  } catch {
    return false
  }
}

/** The row's own component, so its hooks belong to it and not to whichever
 *  parent render called `render`. */
function StatusRowRender(props: StatusStackRowProps & { render: StatusStackRowContribution['render'] }) {
  const { render, ...rest } = props

  return <>{render(rest)}</>
}

/** One contributed row as a section for `sessionId`, or nothing when it claims
 *  no row. A throwing `render()` is contained by the row's own boundary. */
export function statusRowSection(contribution: Contribution, sessionId: null | string): null | StatusStackSection {
  if (!statusRowPresent(contribution, sessionId)) {
    return null
  }

  const { render } = contribution.data as StatusStackRowContribution
  const id = `${contribution.source ?? 'core'}:${contribution.id}`

  return {
    key: `status-row:${id}`,
    node: (
      <ContribBoundary id={id} variant="chip">
        <StatusRowRender render={render} sessionId={sessionId} />
      </ContribBoundary>
    )
  }
}

/** Subscriptions of the contributions in `rows` that supply one, tearing the
 *  previous wiring down first; a throwing `subscribe()` or unsubscribe is
 *  contained per contribution. */
function rewireRowSubscriptions(
  rows: readonly Contribution[],
  onChange: () => void,
  wiring: Map<string, () => void>
): void {
  for (const [id, off] of wiring) {
    off()
    wiring.delete(id)
  }

  for (const contribution of rows) {
    const subscribe = rowData(contribution)?.subscribe

    if (typeof subscribe !== 'function') {
      continue
    }

    const id = `${contribution.source ?? 'core'}:${contribution.id}`

    try {
      const off = subscribe(onChange)
      wiring.set(id, () => {
        try {
          off?.()
        } catch {
          // A broken teardown must not strand the rest of the subscriptions.
        }
      })
    } catch {
      // A broken subscription only costs this row its live updates.
    }
  }
}

/** Listen for the reasons a `statusStack.rows` claim can move: an area
 *  membership change, or one of its contributions' own `subscribe`. */
export function subscribeStatusRows(onChange: () => void): () => void {
  const wiring = new Map<string, () => void>()

  const offArea = registry.subscribeArea(STATUS_STACK_AREAS.rows, () => {
    rewireRowSubscriptions(registry.getArea(STATUS_STACK_AREAS.rows), onChange, wiring)
    onChange()
  })

  rewireRowSubscriptions(registry.getArea(STATUS_STACK_AREAS.rows), onChange, wiring)

  return () => {
    offArea()

    for (const [id, off] of wiring) {
      off()
      wiring.delete(id)
    }
  }
}

/** Re-render when a registered row's own subscription says its claim moved. */
export function useStatusRows(onChangeHint: () => void): void {
  useEffect(() => subscribeStatusRows(onChangeHint), [onChangeHint])
}

/** The retained todo disclosure: a settled snapshot, reviewable but never
 *  re-entering the live progress feed. */
export function retainedTodoSection(todos: readonly TodoItem[], s: Translations['statusStack']): StatusStackSection {
  const done = todos.filter(todo => todo.status === 'completed').length

  return {
    key: 'retained-todo',
    node: (
      <StatusSection
        defaultCollapsed
        icon={<Codicon className="text-muted-foreground/70" name="checklist" size="0.8rem" />}
        label={s.previousTodos(done, todos.length)}
      >
        {todoTree(todos).map(([todo, depth]) => (
          <StatusItemRow
            historical
            item={{
              depth,
              id: `retained-todo:${todo.id}`,
              state: 'done',
              title: todo.content,
              todoStatus: todo.status,
              type: 'todo'
            }}
            key={todo.id}
          />
        ))}
      </StatusSection>
    )
  }
}

/** The live artifact links, nearest the composer; none without rows. */
export function previewSections(previewRows: readonly ReactNode[]): StatusStackSection[] {
  return previewRows.length > 0 ? [{ key: 'preview', node: <div className="status-artifacts">{previewRows}</div> }] : []
}
