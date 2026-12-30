// @vitest-environment jsdom
import { beforeEach, expect, it, vi } from 'vitest'

const KEY = 'hermes.desktop.composerRepoBar.v1'

beforeEach(() => {
  vi.resetModules()
  localStorage.clear()
})

it('defaults to on when nothing has been stored', async () => {
  const { $composerRepoBar } = await import('./composer-repo-bar')

  expect($composerRepoBar.get()).toBe(true)
  expect(localStorage.getItem(KEY)).toBeNull()
})

it('keeps an explicit off across a reload and turning it back on', async () => {
  const first = await import('./composer-repo-bar')

  first.setComposerRepoBar(false)
  expect(first.$composerRepoBar.get()).toBe(false)
  expect(localStorage.getItem(KEY)).toBe('false')

  vi.resetModules()
  const restored = await import('./composer-repo-bar')
  expect(restored.$composerRepoBar.get()).toBe(false)

  restored.setComposerRepoBar(true)
  expect(localStorage.getItem(KEY)).toBe('true')

  vi.resetModules()
  const reEnabled = await import('./composer-repo-bar')
  expect(reEnabled.$composerRepoBar.get()).toBe(true)
})
