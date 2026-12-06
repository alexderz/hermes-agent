import { useStore } from '@nanostores/react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { capabilityScoped, hermesApi, type ProfileScope, sessionReadOwnerPin } from '@/api/client'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { useI18n } from '@/i18n'
import { calendarDayKey, formatCalendarDayLabel } from '@/lib/calendar-day'
import { jumpToTranscriptRow } from '@/lib/transcript-jump'
import { $outlineSessionId, closeOutlineSheet } from '@/store/outline-sheet'

export interface OutlinePrompt {
  kind: 'prompt'
  preview: string
  rowId: number
  timestamp?: number
}

export interface OutlineCompaction {
  compactedMessages: number | null
  kind: 'compaction'
  preview: string
  rowId: number
  timestamp?: number
}

export type OutlineEntry = OutlineCompaction | OutlinePrompt

interface OutlinePage {
  compactions?: Array<{ compacted_messages?: number | null; preview: string; row_id: number; timestamp?: number }>
  entries: Array<{ preview: string; row_id: number; timestamp?: number }>
  pagination: { has_more: boolean; next_cursor: number | null }
}

export function outlinePath(beforeRowId?: number): string {
  const query = new URLSearchParams({ order: 'latest', limit: '200', include_compactions: 'true' })

  if (beforeRowId) {
    query.set('before_row_id', String(beforeRowId))
  }

  return query.toString()
}

export function mergeOutline(pages: readonly OutlinePage[]): { entries: OutlineEntry[]; hasMore: boolean; cursor: number | null } {
  const prompts: OutlineEntry[] = []
  const compactions: OutlineEntry[] = []

  for (const page of pages) {
    for (const entry of page.entries) {
      prompts.push({ kind: 'prompt', preview: entry.preview, rowId: entry.row_id, timestamp: entry.timestamp })
    }

    for (const mark of page.compactions ?? []) {
      compactions.push({
        kind: 'compaction',
        preview: mark.preview,
        rowId: mark.row_id,
        timestamp: mark.timestamp,
        compactedMessages: mark.compacted_messages ?? null
      })
    }
  }

  const seen = new Set<string>()

  const entries = [...prompts, ...compactions]
    .filter(entry => {
      const key = `${entry.kind}:${entry.rowId}`

      if (seen.has(key)) {
        return false
      }

      seen.add(key)

      return true
    })
    .sort((a, b) => b.rowId - a.rowId)

  const last = pages.at(-1)

  return { entries, hasMore: Boolean(last?.pagination.has_more), cursor: last?.pagination.next_cursor ?? null }
}

export function groupOutlineByDay(
  entries: readonly OutlineEntry[],
  now = new Date(),
  labels?: { today: string; yesterday: string }
): Array<{ entries: OutlineEntry[]; label: string }> {
  const groups: Array<{ entries: OutlineEntry[]; key: string; label: string }> = []

  for (const entry of entries) {
    const key = entry.timestamp ? calendarDayKey(entry.timestamp) ?? '' : ''
    const label = entry.timestamp ? formatCalendarDayLabel(entry.timestamp, now, labels) : ''
    const current = groups.at(-1)

    if (!current || current.key !== key) {
      groups.push({ key, label, entries: [entry] })
    } else {
      current.entries.push(entry)
    }
  }

  return groups.map(({ entries: groupEntries, label }) => ({ entries: groupEntries, label }))
}

export function OutlineSheet({
  open,
  scope,
  sessionId
}: {
  open: boolean
  scope: ProfileScope
  sessionId: string
}) {
  const { t } = useI18n()
  const [pages, setPages] = useState<OutlinePage[]>([])
  const [loading, setLoading] = useState(false)
  const generation = useRef(0)
  const flight = useRef<AbortController | null>(null)
  const labels = { today: t.assistant.thread.dayToday, yesterday: t.assistant.thread.dayYesterday }
  const merged = useMemo(() => mergeOutline(pages), [pages])
  const groups = useMemo(() => groupOutlineByDay(merged.entries, new Date(), labels), [labels, merged.entries])

  const load = useCallback(async (before?: number) => {
    flight.current?.abort()
    const controller = new AbortController()
    flight.current = controller
    const gen = ++generation.current
    const requested = sessionId
    setLoading(true)

    const route = {
      ...capabilityScoped(scope),
      ...(typeof scope === 'object' && scope?.connectionId === 'local' ? { connectionId: 'local' } : {}),
      ...sessionReadOwnerPin(sessionId, scope)
    }

    const query = outlinePath(before)

    try {
      const page = await hermesApi<OutlinePage>({
        ...route,
        method: 'GET',
        path: `/api/sessions/${encodeURIComponent(sessionId)}/timeline?${query}${route.profile ? `&profile=${encodeURIComponent(route.profile)}` : ''}`
      })

      if (controller.signal.aborted || gen !== generation.current || requested !== sessionId) {
        return
      }

      setPages(current => before ? [...current, page] : [page])
    } finally {
      if (gen === generation.current) {
        setLoading(false)
      }
    }
  }, [scope, sessionId])

  // eslint-disable-next-line no-restricted-syntax -- request generation, not an atom mirror
  useEffect(() => {
    setPages([])
    generation.current += 1
    flight.current?.abort()
  }, [sessionId])

  // eslint-disable-next-line no-restricted-syntax -- abort the in-flight outline read on close
  useEffect(() => {
    if (!open) {
      generation.current += 1
      flight.current?.abort()

      return undefined
    }

    void load()

    return () => {
      generation.current += 1
      flight.current?.abort()
    }
  }, [load, open])

  const jump = (rowId: number) => {
    closeOutlineSheet()
    void jumpToTranscriptRow(rowId, new AbortController().signal)
  }

  return (
    <Sheet onOpenChange={next => { if (!next) {closeOutlineSheet()} }} open={open}>
      <SheetContent className="max-h-[min(32rem,80vh)] rounded-t-xl" side="bottom">
        <SheetHeader>
          <SheetTitle>{t.assistant.thread.outline}</SheetTitle>
        </SheetHeader>
        <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-4">
          {groups.map(group => (
            <section key={`${group.label}-${group.entries[0]?.rowId ?? 'day'}`}>
              {group.label ? (
                <h3 className="sticky top-0 bg-(--ui-sidebar-surface-background) px-2 py-1 text-[0.6875rem] text-(--ui-text-tertiary)">
                  {group.label}
                </h3>
              ) : null}
              {group.entries.map(entry => (
                <button
                  className="flex min-h-11 w-full items-center gap-2 rounded-md px-2 text-left text-sm hover:bg-(--ui-control-hover-background)"
                  key={`${entry.kind}-${entry.rowId}`}
                  onClick={() => jump(entry.rowId)}
                  type="button"
                >
                  <span className="min-w-0 flex-1 truncate">
                    {entry.kind === 'compaction'
                      ? (entry.compactedMessages
                        ? t.assistant.thread.contextCompactedCount(entry.compactedMessages)
                        : t.assistant.thread.contextCompacted)
                      : entry.preview}
                  </span>
                </button>
              ))}
            </section>
          ))}
          {merged.hasMore ? (
            <button
              className="mx-auto mt-2 flex min-h-11 items-center px-3 text-sm text-(--ui-text-secondary)"
              disabled={loading}
              onClick={() => { if (merged.cursor) {void load(merged.cursor)} }}
              type="button"
            >
              {t.assistant.thread.loadEarlier}
            </button>
          ) : null}
        </div>
      </SheetContent>
    </Sheet>
  )
}

export function useOutlineOpen(sessionId: string | null): boolean {
  const openId = useStore($outlineSessionId)

  return Boolean(sessionId && openId === sessionId)
}
