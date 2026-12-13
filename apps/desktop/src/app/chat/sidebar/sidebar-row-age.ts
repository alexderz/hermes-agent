import { useEffect, useState } from 'react'

import { formatMessageTimestamp } from '@/components/assistant-ui/thread/timestamp'
import type { SessionInfo } from '@/hermes'
import type { Translations } from '@/i18n'
import { coarseElapsed } from '@/lib/time'

export interface SidebarRowAge {
  absolute: string
  age: string
  iso: string
}

/** Valid activity timestamp (Unix seconds) for sidebar freshness, or null when missing/non-positive. */
export function sessionActivitySeconds(row: Pick<SessionInfo, 'last_active' | 'started_at'>): number | null {
  const raw = Number(row.last_active || row.started_at || 0)

  return Number.isFinite(raw) && raw > 0 ? raw : null
}

/** Format a Unix-seconds timestamp using the sidebar's compact age rules (`now`, `2m`, `3h`, `4d`). */
export function formatSidebarAgeSeconds(seconds: number, now: number, t: Translations): SidebarRowAge {
  const timestamp = new Date(seconds * 1000)
  const { unit, value } = coarseElapsed(now - timestamp.getTime())
  const units = { day: t.sidebar.row.ageDay, hour: t.sidebar.row.ageHour, minute: t.sidebar.row.ageMin }
  const age = unit === 'second' ? t.sidebar.row.ageNow : `${value}${units[unit]}`

  return { absolute: formatMessageTimestamp(timestamp, t.assistant.thread), age, iso: timestamp.toISOString() }
}

/** Format a single session row's relative age and absolute tooltip timestamp. */
export function formatRowAge(
  row: Pick<SessionInfo, 'last_active' | 'started_at'>,
  now: number,
  t: Translations
): SidebarRowAge {
  return formatSidebarAgeSeconds(row.last_active || row.started_at, now, t)
}

/** Highest valid activity timestamp (Unix seconds) across non-provisional rows, or null. */
export function freshestSessionSeconds(
  rows: readonly Pick<SessionInfo, 'last_active' | 'provisional' | 'started_at'>[]
): number | null {
  let max: number | null = null

  for (const row of rows) {
    if (row.provisional) {
      continue
    }

    const seconds = sessionActivitySeconds(row)

    if (seconds !== null && (max === null || seconds > max)) {
      max = seconds
    }
  }

  return max
}

/** Live age labels refresh each minute while visible. */
export function useMinuteClock(enabled: boolean): number {
  const [now, setNow] = useState(Date.now)

  useEffect(() => {
    if (!enabled) {
      return
    }

    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 60_000)

    return () => window.clearInterval(timer)
  }, [enabled])

  return now
}
