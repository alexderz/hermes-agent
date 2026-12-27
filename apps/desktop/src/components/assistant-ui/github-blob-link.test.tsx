import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { openPreview, parseGithubBlobUrl, previewTargetFromLocalBlob, useLocalGithubBlob } = vi.hoisted(() => ({
  openPreview: vi.fn(),
  parseGithubBlobUrl: vi.fn(),
  previewTargetFromLocalBlob: vi.fn(),
  useLocalGithubBlob: vi.fn()
}))

vi.mock('@/lib/github-blob-links', () => ({ parseGithubBlobUrl, previewTargetFromLocalBlob, useLocalGithubBlob }))
vi.mock('@/store/preview', () => ({ openPreview }))
vi.mock('@/app/chat/composer/scope', () => ({
  useComposerScope: () => ({ connectionId: null, profile: null }),
  useComposerSession: () => ({ sessionId: 'session-1', storedSessionId: 'session-1' })
}))

import { GithubBlobLink } from './github-blob-link'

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
  parseGithubBlobUrl.mockReturnValue(ref)
  previewTargetFromLocalBlob.mockReturnValue(target)
  useLocalGithubBlob.mockReturnValue({ loading: false, result: { matched: true, path: 'demos/canvas.html' } })
})

afterEach(cleanup)

describe('GithubBlobLink', () => {
  it('renders Preview in Hermes and Open on GitHub for a matched local blob', () => {
    const { container } = render(<GithubBlobLink href={HREF}>canvas.html</GithubBlobLink>)

    expect(container.querySelector('[data-github-blob-link]')).not.toBeNull()
    const preview = screen.getByRole('button', { name: 'Preview in Hermes' })
    expect(preview.getAttribute('data-preview-attachment-action')).toBe('')
    expect(preview.className).toContain('min-h-11')
    fireEvent.click(preview)
    expect(openPreview).toHaveBeenCalledWith(target)

    const github = screen.getByRole('link', { name: 'Open on GitHub' })
    expect(github.getAttribute('href')).toBe(HREF)
    expect(github.className).toContain('min-h-11')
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
