// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

const { hermesApi } = vi.hoisted(() => ({ hermesApi: vi.fn() }))

vi.mock('@/hermes', () => ({ hermesApi }))

import {
  fetchLocalGithubBlob,
  localGithubBlobQueryKey,
  localGithubBlobSearch,
  normalizeLocalGithubBlobResult,
  parseGithubBlobUrl,
  previewTargetFromLocalBlob
} from './github-blob-links'

const desktopWindow = window as unknown as { hermesDesktop?: { api: ReturnType<typeof vi.fn> } }

afterEach(() => {
  delete desktopWindow.hermesDesktop
  vi.clearAllMocks()
})

describe('parseGithubBlobUrl', () => {
  it('preserves slashed branch names and strips the fragment from the API url', () => {
    expect(parseGithubBlobUrl('https://github.com/octo/widgets/blob/release/1.2/demos/canvas.html#L12')).toEqual({
      blobPath: 'release/1.2/demos/canvas.html',
      href: 'https://github.com/octo/widgets/blob/release/1.2/demos/canvas.html#L12',
      owner: 'octo',
      repo: 'widgets',
      url: 'https://github.com/octo/widgets/blob/release/1.2/demos/canvas.html'
    })
  })

  it('decodes percent-encoded nested paths and accepts www.github.com', () => {
    const ref = parseGithubBlobUrl('https://www.github.com/octo/widgets/blob/main/docs/My%20Notes.md')

    expect(ref?.blobPath).toBe('main/docs/My Notes.md')
  })

  it.each([
    'https://github.com/octo/widgets/pull/12',
    'https://gitlab.com/octo/widgets/blob/main/a.html',
    'https://example.test/octo/widgets/blob/main/a.html',
    'http://github.com/octo/widgets/tree/main/a.html',
    'https://github.com/octo/widgets/blob/',
    'https://github.com/octo/widgets/blob/main/../secret.txt',
    'not a url'
  ])('rejects non-blob or invalid urls: %s', url => {
    expect(parseGithubBlobUrl(url)).toBeNull()
  })
})

describe('local blob request helpers', () => {
  it('builds a query string and key including the owner scope', () => {
    const ref = parseGithubBlobUrl('https://github.com/octo/widgets/blob/main/demos/canvas.html')!

    expect(localGithubBlobSearch(ref, { cwd: '/work', profile: 'default', sessionId: 's-1' })).toBe(
      'blob_path=main%2Fdemos%2Fcanvas.html&owner=octo&repo=widgets&cwd=%2Fwork&profile=default&session_id=s-1'
    )
    expect(localGithubBlobQueryKey(ref, { connectionId: 'local', cwd: '/work' })).toEqual([
      'local-github-blob',
      'local',
      null,
      '/work',
      null,
      'octo',
      'widgets',
      'main/demos/canvas.html'
    ])
  })

  it('fetches the local blob route and normalizes a matched answer', async () => {
    desktopWindow.hermesDesktop = { api: vi.fn() }
    hermesApi.mockResolvedValue({
      data_url: null,
      head_matches_ref: true,
      local_path: '/work/widgets/demos/canvas.html',
      matched: true,
      mime_type: 'text/html',
      owner: 'octo',
      path: 'demos/canvas.html',
      preview_kind: 'html',
      ref: 'main',
      repo: 'widgets',
      repo_root: '/work/widgets',
      resolved_commit: 'a'.repeat(40),
      source_kind: 'working_tree',
      text: null,
      truncated_blob: false
    })
    const ref = parseGithubBlobUrl('https://github.com/octo/widgets/blob/main/demos/canvas.html')!

    const result = await fetchLocalGithubBlob(ref, { cwd: '/work' })

    expect(result).toMatchObject({ local_path: '/work/widgets/demos/canvas.html', matched: true })
    expect(hermesApi).toHaveBeenCalledWith(
      expect.objectContaining({ path: expect.stringContaining('/api/git/local-blob?') })
    )
  })

  it('returns not-local when there is no bridge or the request fails', async () => {
    const ref = parseGithubBlobUrl('https://github.com/octo/widgets/blob/main/a.html')!

    await expect(fetchLocalGithubBlob(ref, {})).resolves.toEqual({ matched: false, reason: 'repo_not_local' })

    desktopWindow.hermesDesktop = { api: vi.fn() }
    hermesApi.mockRejectedValue(new Error('403'))
    await expect(fetchLocalGithubBlob(ref, {})).resolves.toEqual({ matched: false, reason: 'repo_not_local' })
  })

  it('normalizes unmatched reasons', () => {
    expect(normalizeLocalGithubBlobResult({ matched: false, reason: 'ref_not_found' })).toEqual({
      matched: false,
      reason: 'ref_not_found'
    })
    expect(normalizeLocalGithubBlobResult({ matched: false, reason: 'other' })).toEqual({
      matched: false,
      reason: 'repo_not_local'
    })
    expect(normalizeLocalGithubBlobResult(null)).toEqual({ matched: false, reason: 'repo_not_local' })
  })
})

describe('previewTargetFromLocalBlob', () => {
  it('builds a working-tree file target with its local path', () => {
    const target = previewTargetFromLocalBlob({
      local_path: '/work/widgets/demos/canvas.html',
      matched: true,
      path: 'demos/canvas.html',
      preview_kind: 'html',
      source_kind: 'working_tree'
    })

    expect(target).toMatchObject({
      kind: 'file',
      label: 'canvas.html',
      path: '/work/widgets/demos/canvas.html',
      previewKind: 'html'
    })
    expect(target?.url).toMatch(/^file:\/\//)
  })

  it('encodes a non-HEAD git object HTML blob as a transient data URL', () => {
    const target = previewTargetFromLocalBlob({
      matched: true,
      path: 'demos/canvas.html',
      preview_kind: 'html',
      source_kind: 'git_object',
      text: '<!doctype html><h1>old</h1>',
      truncated_blob: false
    })

    expect(target).toMatchObject({ previewKind: 'html', transient: true })
    expect(target?.dataUrl).toBe(`data:text/html;base64,${btoa('<!doctype html><h1>old</h1>')}`)
  })

  it('returns an image data target and refuses truncated or unknown blobs', () => {
    expect(
      previewTargetFromLocalBlob({
        data_url: 'data:image/png;base64,AAAA',
        matched: true,
        path: 'shot.png',
        preview_kind: 'image',
        source_kind: 'git_object',
        truncated_blob: false
      })
    ).toMatchObject({ dataUrl: 'data:image/png;base64,AAAA', previewKind: 'image' })

    expect(
      previewTargetFromLocalBlob({
        matched: true,
        path: 'logo.svg',
        preview_kind: 'svg',
        source_kind: 'git_object',
        text: '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
        truncated_blob: false
      })
    ).toMatchObject({
      inlineText: '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
      previewKind: 'svg',
      transient: true
    })
    const svgTarget = previewTargetFromLocalBlob({
      data_url: 'data:image/svg+xml;base64,PHN2Zy8+',
      matched: true,
      path: 'logo.svg',
      preview_kind: 'svg',
      source_kind: 'git_object',
      truncated_blob: false
    })

    expect(svgTarget).toMatchObject({
      dataUrl: 'data:image/svg+xml;base64,PHN2Zy8+',
      previewKind: 'svg'
    })

    const textTarget = previewTargetFromLocalBlob({
      matched: true,
      path: 'docs/guide.md',
      preview_kind: 'markdown',
      source_kind: 'git_object',
      text: '# Guide',
      truncated_blob: false
    })

    expect(textTarget).toMatchObject({
      inlineText: '# Guide',
      language: 'markdown',
      previewKind: 'text',
      transient: true
    })

    expect(
      previewTargetFromLocalBlob({
        matched: true,
        path: 'big.png',
        preview_kind: 'image',
        source_kind: 'git_object',
        truncated_blob: true
      })
    ).toBeNull()
    expect(previewTargetFromLocalBlob({ matched: false })).toBeNull()
  })
})
