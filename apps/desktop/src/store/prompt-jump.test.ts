// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'

import {
  $promptJumpBySession,
  clearPromptJumpScrollSuppression,
  isPromptJumpScrollSuppressed,
  notePromptJumpScroll,
  type PromptJumpEntry,
  publishPromptJump,
  resetPromptJump,
  runWithPromptJumpScrollSuppressed,
  takePromptJumpScroll
} from './prompt-jump'

const entry = (preview: string, visible = true): PromptJumpEntry => ({
  visible,
  phase: 'idle',
  targetId: 'prompt-1',
  preview,
  previewKind: 'text'
})

afterEach(async () => {
  $promptJumpBySession.set({})
  vi.restoreAllMocks()
  await new Promise<void>(resolve => {
    requestAnimationFrame(() => resolve())
  })
})

it('writes only for a visible pane with a session id and deletes a hidden pill', () => {
  publishPromptJump(entry('Ship the footer'), { paneVisible: false, sessionId: 'visible-session' })
  publishPromptJump(entry('Ship the footer'), { paneVisible: true, sessionId: '' })
  publishPromptJump(entry('Ship the footer'), { paneVisible: true, sessionId: null })
  expect($promptJumpBySession.get()).toEqual({})

  publishPromptJump(entry('Ship the footer'), { paneVisible: true, sessionId: 'visible-session' })
  expect($promptJumpBySession.get()).toEqual({ 'visible-session': entry('Ship the footer') })

  publishPromptJump(entry('Other'), { paneVisible: false, sessionId: 'other-session' })
  resetPromptJump({ paneVisible: false, sessionId: 'visible-session' })
  expect($promptJumpBySession.get()).toEqual({ 'visible-session': entry('Ship the footer') })

  publishPromptJump(entry('Ship the footer', false), { paneVisible: true, sessionId: 'visible-session' })
  expect($promptJumpBySession.get()).toEqual({})
})

it('skips a publish that does not change the visible entry', () => {
  const seen: Array<Record<string, PromptJumpEntry>> = []

  const unsubscribe = $promptJumpBySession.subscribe(value => {
    seen.push(value)
  })

  publishPromptJump(entry('Ship the footer'), { paneVisible: true, sessionId: 'visible-session' })
  publishPromptJump(entry('Ship the footer'), { paneVisible: true, sessionId: 'visible-session' })

  expect(seen).toHaveLength(2)
  unsubscribe()
})

it('resetPromptJump removes only the visible pane entry', () => {
  publishPromptJump(entry('Ship the footer'), { paneVisible: true, sessionId: 'visible-session' })
  publishPromptJump(entry('Kept'), { paneVisible: true, sessionId: 'kept-session' })

  resetPromptJump({ paneVisible: true, sessionId: 'visible-session' })

  expect($promptJumpBySession.get()).toEqual({ 'kept-session': entry('Kept') })
  resetPromptJump({ paneVisible: true, sessionId: 'missing' })
  expect($promptJumpBySession.get()).toEqual({ 'kept-session': entry('Kept') })
})

it('clears scroll suppression on the next animation frame, not the microtask', async () => {
  const viewport = document.createElement('div')
  let during = false

  runWithPromptJumpScrollSuppressed(viewport, () => {
    during = isPromptJumpScrollSuppressed(viewport)
  })

  expect(during).toBe(true)
  await Promise.resolve()
  expect(isPromptJumpScrollSuppressed(viewport)).toBe(true)
  await new Promise<void>(resolve => {
    requestAnimationFrame(() => resolve())
  })
  expect(isPromptJumpScrollSuppressed(viewport)).toBe(false)
})

it('keeps scroll suppression on the viewport that wrote it', () => {
  const first = document.createElement('div')
  const second = document.createElement('div')
  let duringFirst = false
  let duringSecond = false

  runWithPromptJumpScrollSuppressed(first, () => {
    duringFirst = isPromptJumpScrollSuppressed(first)
    duringSecond = isPromptJumpScrollSuppressed(second)
    notePromptJumpScroll(first, 12)
  })

  expect(duringFirst).toBe(true)
  expect(duringSecond).toBe(false)
  expect(isPromptJumpScrollSuppressed(second)).toBe(false)
  expect(takePromptJumpScroll(second, 12)).toBe(false)
  expect(takePromptJumpScroll(first, 12)).toBe(true)

  runWithPromptJumpScrollSuppressed(second, () => {
    expect(isPromptJumpScrollSuppressed(second)).toBe(true)
    expect(isPromptJumpScrollSuppressed(first)).toBe(true)
  })

  clearPromptJumpScrollSuppression(first)
  expect(isPromptJumpScrollSuppressed(first)).toBe(false)
  expect(isPromptJumpScrollSuppressed(second)).toBe(true)
  clearPromptJumpScrollSuppression(second)
  expect(isPromptJumpScrollSuppressed(second)).toBe(false)
  clearPromptJumpScrollSuppression(null)
})
