import { useSortable } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { useStore } from '@nanostores/react'
import { useVirtualizer } from '@tanstack/react-virtual'
import type * as React from 'react'
import { type FC, useEffect, useLayoutEffect, useRef, useState } from 'react'

import type { SessionInfo } from '@/hermes'
import { useI18n } from '@/i18n'
import { type SidebarListRow } from '@/lib/session-date-groups'
import { sessionBucketLabel } from '@/lib/time'
import { cn } from '@/lib/utils'
import { sessionPinId } from '@/store/session'
import { $sessionListDensity } from '@/store/session-list-density'

import { SidebarDateDivider } from './chrome'
import { SidebarSessionRow } from './session-row'
import { SESSION_CARD_ROW_ESTIMATE_PX, sessionRowEstimate } from './session-row-details'

interface SessionRowCommonProps {
  branchStem?: string
  card?: boolean
  isPinned: boolean
  isSelected: boolean
  unread: boolean
  onArchive: () => void
  onBranch?: () => void
  onDelete: () => void
  onPin: () => void
  onToggleUnread: () => void
  onResume: () => void
  reorderable?: boolean
  showProfile?: boolean
}

export interface VirtualSessionListProps {
  activeSessionId: null | string
  /** Render every session row as the three-line inbox card. */
  card?: boolean
  className?: string
  /** Hover-revealed control for date dividers (the group-level "+"). */
  dividerAction?: React.ReactNode
  /** Collapse/expand the sessions under a date or status divider. */
  dividerToggle?: {
    ariaLabel: (label: string, open: boolean) => string
    onToggle: (key: string) => void
    open: (key: string) => boolean
  }
  rows: SidebarListRow[]
  /** `session` is the clicked row: its `archived` flag is what the menu
   *  showed, so it decides Archive vs Unarchive. */
  onArchiveSession: (sessionId: string, session?: SessionInfo) => void
  onBranchSession?: (sessionId: string, profile?: string) => void
  onDeleteSession: (sessionId: string) => void
  onResumeSession: (sessionId: string, session?: SessionInfo) => void
  onTogglePin: (sessionId: string) => void
  onToggleUnread: (sessionId: string) => void
  pinned: boolean
  /** Optional outer scroll container shared with surrounding sidebar sections. */
  scrollElement?: HTMLElement | null
  showProfileTags?: boolean
  sortable: boolean
}

// Matches the card's typical rendered height (four lines when a preview
// exists) so long card lists don't jump under the scroll thumb before
// self-measurement catches up. Kept at/above the wrapped-title worst case —
// see SESSION_CARD_ROW_ESTIMATE_PX (#88473).
const DIVIDER_ESTIMATE_PX = 28
const OVERSCAN_ROWS = 12

function measureScrollMargin(listEl: HTMLElement, scrollEl: HTMLElement): number {
  const listRect = listEl.getBoundingClientRect()
  const scrollRect = scrollEl.getBoundingClientRect()
  const offset = listRect.top - scrollRect.top - scrollEl.clientTop + scrollEl.scrollTop

  return Number.isFinite(offset) ? Math.max(0, Math.round(offset)) : 0
}

export const VirtualSessionList: FC<VirtualSessionListProps> = ({
  activeSessionId,
  card = false,
  className,
  dividerAction,
  dividerToggle,
  rows: listRows,
  onArchiveSession,
  onBranchSession,
  onDeleteSession,
  onResumeSession,
  onTogglePin,
  onToggleUnread,
  pinned,
  scrollElement,
  showProfileTags = false,
  sortable
}) => {
  const { t } = useI18n()
  const dividerLabels = t.sidebar.dateDivider
  const scrollerRef = useRef<HTMLDivElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const density = useStore($sessionListDensity)
  const useExternalScroll = scrollElement !== undefined
  const [scrollMargin, setScrollMargin] = useState(0)

  useLayoutEffect(() => {
    const listEl = listRef.current

    if (!useExternalScroll || !scrollElement || !listEl) {
      return
    }

    const updateMargin = () => {
      const next = measureScrollMargin(listEl, scrollElement)
      setScrollMargin(prev => (prev === next ? prev : next))
    }

    updateMargin()

    if (typeof ResizeObserver === 'undefined') {
      return
    }

    const observer = new ResizeObserver(updateMargin)
    observer.observe(scrollElement)

    if (scrollElement.firstElementChild && scrollElement.firstElementChild !== listEl) {
      observer.observe(scrollElement.firstElementChild)
    }

    let cursor: Element | null = listEl

    while (cursor && cursor !== scrollElement) {
      let sibling = cursor.previousElementSibling

      while (sibling) {
        observer.observe(sibling)
        sibling = sibling.previousElementSibling
      }

      cursor = cursor.parentElement
    }

    return () => observer.disconnect()
  }, [useExternalScroll, scrollElement, listRows.length])

  const virtualizer = useVirtualizer({
    count: listRows.length,
    estimateSize: (index: number) => {
      const row = listRows[index]

      if (row?.kind === 'divider') {
        return DIVIDER_ESTIMATE_PX
      }

      return card ? SESSION_CARD_ROW_ESTIMATE_PX : sessionRowEstimate(density)
    },
    getItemKey: index => {
      const row = listRows[index]

      return row ? (row.kind === 'divider' ? row.key : row.entry.session.id) : index
    },
    getScrollElement: () => (useExternalScroll ? (scrollElement ?? null) : scrollerRef.current),
    // jsdom-friendly default; the real rect takes over on first observe.
    initialRect: { height: 600, width: 240 },
    overscan: OVERSCAN_ROWS,
    scrollMargin: useExternalScroll ? scrollMargin : 0
  })

  // Rows are measured after paint, so changing density OR toggling Inbox
  // cards must invalidate cached measurements from the previous mode before
  // off-screen rows re-enter (#88473).
  useEffect(() => virtualizer.measure(), [card, density, virtualizer])

  const virtualItems = virtualizer.getVirtualItems()
  const totalSize = virtualizer.getTotalSize()
  const effectiveScrollMargin = virtualizer.options?.scrollMargin ?? 0

  const rows = virtualItems.map(virtualItem => {
    const row = listRows[virtualItem.index]

    if (!row) {
      return null
    }

    const itemStyle: React.CSSProperties = {
      left: 0,
      position: 'absolute',
      top: 0,
      transform: `translateY(${virtualItem.start - effectiveScrollMargin}px)`,
      width: '100%'
    }

    // Dividers are non-sortable, self-measured rows interleaved with sessions.
    if (row.kind === 'divider') {
      const label = 'label' in row ? row.label : sessionBucketLabel(row.bucket, dividerLabels)
      const open = dividerToggle?.open(row.key) ?? true

      return (
        <div data-index={virtualItem.index} key={row.key} ref={virtualizer.measureElement} style={itemStyle}>
          <SidebarDateDivider
            action={dividerAction}
            label={label}
            toggle={
              dividerToggle
                ? {
                    ariaLabel: dividerToggle.ariaLabel(label, open),
                    onToggle: () => dividerToggle.onToggle(row.key),
                    open
                  }
                : undefined
            }
          />
        </div>
      )
    }

    const { branchStem, session } = row.entry
    const reorderable = sortable && !branchStem

    const commonProps: SessionRowCommonProps = {
      branchStem,
      card,
      isPinned: pinned,
      isSelected: session.id === activeSessionId,
      onArchive: () => onArchiveSession(session.id, session),
      onBranch: onBranchSession ? () => onBranchSession(session.id, session.profile) : undefined,
      onDelete: () => onDeleteSession(session.id),
      onPin: () => onTogglePin(sessionPinId(session)),
      onToggleUnread: () => onToggleUnread(session.id),
      onResume: () => onResumeSession(session.id, session),
      reorderable,
      showProfile: showProfileTags,
      unread: session.unread === true
    }

    // Key by (profile, id): twins with the same stored id in two profiles are
    // distinct rows (#92454) — a bare-id key misattributes rendered state.
    const rowKey = `${session.profile ?? ''}::${session.id}`

    return reorderable ? (
      <div data-index={virtualItem.index} key={rowKey} ref={virtualizer.measureElement} style={itemStyle}>
        <VirtualSortableRow rowProps={commonProps} session={session} />
      </div>
    ) : (
      <div data-index={virtualItem.index} key={rowKey} ref={virtualizer.measureElement} style={itemStyle}>
        <SidebarSessionRow {...commonProps} session={session} />
      </div>
    )
  })

  // When sortable, the caller wraps this in a ReorderableList that owns the
  // DndContext + SortableContext (keyed on the same ids); the virtualized rows
  // just consume that context via useSortable.
  if (useExternalScroll) {
    return (
      <div className={cn('relative', className)} ref={listRef}>
        <div className="relative" style={{ height: `${totalSize}px` }}>
          {rows}
        </div>
      </div>
    )
  }

  return (
    <div
      className={cn('scrollbar-fade relative min-h-0 flex-1 overflow-x-hidden overflow-y-auto', className)}
      ref={scrollerRef}
    >
      <div className="relative" style={{ height: `${totalSize}px` }}>
        {rows}
      </div>
    </div>
  )
}

interface VirtualSortableRowProps {
  rowProps: SessionRowCommonProps
  session: SessionInfo
}

function VirtualSortableRow({ rowProps, session }: VirtualSortableRowProps) {
  const { attributes, isDragging, listeners, setNodeRef, transform, transition } = useSortable({ id: session.id })

  return (
    <SidebarSessionRow
      {...rowProps}
      dragging={isDragging}
      dragHandleProps={{ ...attributes, ...listeners }}
      ref={setNodeRef}
      reorderable
      session={session}
      style={{ transform: CSS.Transform.toString(transform), transition }}
    />
  )
}
