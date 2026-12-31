import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type * as Nanostores from 'nanostores'
import type { WritableAtom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type * as PreviewStore from '@/store/preview'

const { openPreview, parseGithubBlobUrl, previewTargetFromLocalBlob, useLocalGithubBlob } = vi.hoisted(() => ({
  openPreview: vi.fn(),
  parseGithubBlobUrl: vi.fn(),
  previewTargetFromLocalBlob: vi.fn(),
  useLocalGithubBlob: vi.fn()
}))

vi.mock('@/lib/github-blob-links', () => ({ parseGithubBlobUrl, previewTargetFromLocalBlob, useLocalGithubBlob }))
vi.mock('@/store/preview', async importOriginal => {
  const { atom } = await vi.importActual<typeof Nanostores>('nanostores')

  return {
    ...(await importOriginal<typeof PreviewStore>()),
    $previewTabSources: atom<string[]>([]),
    openPreview
  }
})
vi.mock('@/app/chat/composer/scope', () => ({
  useComposerScope: () => ({ connectionId: null, profile: null }),
  useComposerSession: () => ({ sessionId: 'session-1', storedSessionId: 'session-1' })
}))

import { $previewTabSources } from '@/store/preview'

import { GithubBlobLink } from './github-blob-link'

const setPreviewTabSources = (sources: string[]) => ($previewTabSources as WritableAtom<string[]>).set(sources)

const HREF = 'https://github.com/octo/widgets/blob/main/demos/canvas.html'
const ref = {
  blobPath: 'main/demos/canvas.html',
  href: HREF,
  owner: 'octo',
  repo: 'widgets',
  url: HREF
}
const target = {
  kind: 'file' as const,
  label: 'canvas.html',
  path: '/work/widgets/demos/canvas.html',
  previewKind: 'html' as const,
  source: '/work/widgets/demos/canvas.html',
  url: 'file:///work/widgets/demos/canvas.html'
}

beforeEach(() => {
  vi.clearAllMocks()
  setPreviewTabSources([])
  parseGithubBlobUrl.mockReturnValue(ref)
  previewTargetFromLocalBlob.mockReturnValue(target)
  useLocalGithubBlob.mockReturnValue({ loading: false, result: { matched: true, path: 'demos/canvas.html' } })
})

afterEach(() => {
  cleanup()
  setPreviewTabSources([])
})

describe('GithubBlobLink', () => {
  it('renders an inline preview-first link and quiet GitHub icon for a matched local blob', () => {
    const { container } = render(
      <p>
        See <GithubBlobLink href={HREF}>the canvas demo</GithubBlobLink>.
      </p>
    )

    const root = container.querySelector('[data-github-blob-link]')
    expect(root).not.toBeNull()
    expect(root?.className).toContain('inline')
    expect(root?.className).not.toContain('w-full')
    expect(container.querySelector('p div')).toBeNull()

    const preview = screen.getByRole('button', { name: 'the canvas demo' })
    expect(preview.getAttribute('data-inline-file-link')).toBe('')
    expect(preview.getAttribute('data-github-blob-action')).toBe('preview')
    expect(preview.className).not.toContain('min-h-11')
    fireEvent.click(preview)
    expect(openPreview).toHaveBeenCalledWith(target)
    fireEvent.keyDown(preview, { key: 'Enter' })
    expect(openPreview).toHaveBeenCalledTimes(2)

    const github = screen.getByRole('link', { name: 'Open on GitHub' })
    expect(github.getAttribute('href')).toBe(HREF)
    expect(github.getAttribute('title')).toBe('Open on GitHub')
    expect(github.textContent).toBe('')
    expect(github.className).not.toContain('min-h-11')
  })

  it('falls back to the filename when the authored label is the raw GitHub URL and marks active state', () => {
    setPreviewTabSources([target.source])
    render(<GithubBlobLink href={HREF}>{HREF}</GithubBlobLink>)

    const preview = screen.getByRole('button', { name: 'canvas.html' })
    expect(preview.getAttribute('data-preview-active')).toBe('true')
    expect(preview.getAttribute('aria-pressed')).toBe('true')
  })

  it('falls back to an external link when the repo is not local', () => {
    useLocalGithubBlob.mockReturnValue({ loading: false, result: { matched: false, reason: 'repo_not_local' } })
    previewTargetFromLocalBlob.mockReturnValue(null)
    const { container } = render(<GithubBlobLink href={HREF}>canvas.html</GithubBlobLink>)

    expect(container.querySelector('[data-github-blob-link]')).toBeNull()
    const link = screen.getByRole('link', { name: 'canvas.html' })
    expect(link.getAttribute('href')).toBe(HREF)
  })

  it('keeps the plain link while the lookup is still loading', () => {
    useLocalGithubBlob.mockReturnValue({ loading: true, result: null })
    const { container } = render(<GithubBlobLink href={HREF}>canvas.html</GithubBlobLink>)

    expect(container.querySelector('[data-github-blob-link]')).toBeNull()
    expect(screen.getByRole('link', { name: 'canvas.html' })).toBeTruthy()
  })
})
