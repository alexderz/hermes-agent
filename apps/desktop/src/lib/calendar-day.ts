/** Local calendar day for transcript dividers. Missing timestamps never invent a day. */

export function calendarDayKey(seconds: number): string | null {
  if (!Number.isFinite(seconds) || seconds <= 0) {
    return null
  }

  const date = new Date(seconds * 1000)

  if (Number.isNaN(date.getTime())) {
    return null
  }

  return `${date.getFullYear()}-${date.getMonth() + 1}-${date.getDate()}`
}

export function formatCalendarDayLabel(
  seconds: number,
  now = new Date(),
  labels: { today: string; yesterday: string } = { today: 'Today', yesterday: 'Yesterday' }
): string {
  const date = new Date(seconds * 1000)
  const key = calendarDayKey(seconds)
  const today = calendarDayKey(now.getTime() / 1000)
  const yesterdayNoon = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1, 12)
  const yesterday = calendarDayKey(yesterdayNoon.getTime() / 1000)

  if (key && key === today) {
    return labels.today
  }

  if (key && key === yesterday) {
    return labels.yesterday
  }

  const sameYear = date.getFullYear() === now.getFullYear()

  return new Intl.DateTimeFormat(undefined, sameYear
    ? { month: 'short', day: 'numeric' }
    : { month: 'short', day: 'numeric', year: 'numeric' }).format(date)
}

export interface DayBoundaryInput {
  timestamp?: number
}

/** Label for the day `current` starts, or null when either side has no timestamp or the day did not change. */
export function calendarDayBoundary(
  previous: DayBoundaryInput | null,
  current: DayBoundaryInput | null,
  now = new Date(),
  labels?: { today: string; yesterday: string }
): string | null {
  if (!previous?.timestamp || !current?.timestamp) {
    return null
  }

  const prevKey = calendarDayKey(previous.timestamp)
  const nextKey = calendarDayKey(current.timestamp)

  if (!prevKey || !nextKey || prevKey === nextKey) {
    return null
  }

  return formatCalendarDayLabel(current.timestamp, now, labels)
}
