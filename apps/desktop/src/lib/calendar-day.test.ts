import { describe, expect, it } from 'vitest'

import { calendarDayBoundary, calendarDayKey, formatCalendarDayLabel } from './calendar-day'

describe('calendar day dividers', () => {
  const now = new Date(2026, 11, 6, 15, 0, 0)
  const seconds = (date: Date) => date.getTime() / 1000

  it('labels today, yesterday, same-year and prior-year days', () => {
    expect(formatCalendarDayLabel(seconds(new Date(2026, 11, 6, 9)), now)).toBe('Today')
    expect(formatCalendarDayLabel(seconds(new Date(2026, 11, 5, 21)), now)).toBe('Yesterday')
    expect(formatCalendarDayLabel(seconds(new Date(2026, 11, 2, 12)), now)).toBe('Dec 2')
    expect(formatCalendarDayLabel(seconds(new Date(2025, 11, 2, 12)), now)).toBe('Dec 2, 2025')
  })

  it('does not invent a divider when either timestamp is missing', () => {
    const current = { timestamp: seconds(new Date(2026, 11, 2, 12)) }
    expect(calendarDayBoundary(null, current, now)).toBeNull()
    expect(calendarDayBoundary({ timestamp: undefined }, current, now)).toBeNull()
    expect(calendarDayBoundary(current, { timestamp: undefined }, now)).toBeNull()
    expect(calendarDayKey(0)).toBeNull()
  })

  it('labels the day the later turn enters', () => {
    const previous = { timestamp: seconds(new Date(2026, 11, 5, 22)) }
    const current = { timestamp: seconds(new Date(2026, 11, 6, 1)) }
    expect(calendarDayBoundary(previous, current, now)).toBe('Today')
    expect(calendarDayBoundary(current, current, now)).toBeNull()
  })
})
