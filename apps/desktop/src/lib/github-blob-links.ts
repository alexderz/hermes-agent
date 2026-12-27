/**
 * GitHub blob links in chat that resolve to a LOCAL checkout through
 * `GET /api/git/local-blob` (C3). Never calls GitHub: the backend only reads a
 * local repo. Links without a local match stay ordinary external links.
 */

import { pathToFileUrl } from '@hermes/shared'
import { type QueryKey, queryOptions, useQuery } from '@tanstack/react-query'
import { useMemo } from 'react'

import { hermesApi } from '@/hermes'
import { queryClient } from '@/lib/query-client'
import type { PreviewTarget } from '@/store/preview'

import { classifyLocalPreviewFile } from './preview-file-target'

export interface GithubBlobRef {
  owner: string
  repo: string
  /** Raw decoded path after `/blob/` (e.g. `release/1.2/demos/canvas.html`). */
  blobPath: string
  /** Canonical URL without query/fragment for the backend lookup. */
  url: string
  /** The original href (fragment preserved) for “Open on GitHub”. */
  href: string
}

export type LocalGithubBlobSourceKind = 'git_object' | 'working_tree'

export interface LocalGithubBlobResult {
  matched: boolean
  reason?: 'path_not_found' | 'ref_not_found' | 'repo_not_local'
  owner?: string
  repo?: string
  ref?: string
  resolved_commit?: string
  path?: string
  repo_root?: string
  source_kind?: LocalGithubBlobSourceKind
  local_path?: string | null
  head_matches_ref?: boolean
  mime_type?: string
  preview_kind?: string
  text?: string | null
  data_url?: string | null
  truncated_blob?: boolean
}

export interface LocalGithubBlobScope {
  connectionId?: null | string
  profile?: null | string
  cwd?: null | string
  sessionId?: null | string
}

const OWNER_RE = /^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$/
const REPO_RE = /^[A-Za-z0-9._-]{1,100}$/
const GITHUB_HOSTS = new Set(['github.com', 'www.github.com'])
const BLOB_PATH_RE = /^\/([^/]+)\/([^/]+)\/blob\/(.+)$/

/** Parse `https://github.com/<owner>/<repo>/blob/<ref-and-path>[#fragment]`, else null. */
export function parseGithubBlobUrl(href: null | string | undefined): GithubBlobRef | null {
  if (!href) {
    return null
  }

  const raw = href.trim()
  const rawPath = raw.split(/[?#]/, 1)[0] || ''

  if (/(^|\/)\.\.(\/|$)/.test(rawPath)) {
    return null
  }

  let url: URL

  try {
    url = new URL(raw)
  } catch {
    return null
  }

  if (url.protocol !== 'https:' && url.protocol !== 'http:') {
    return null
  }

  if (!GITHUB_HOSTS.has(url.hostname.toLowerCase()) || url.username || url.password || url.port) {
    return null
  }

  const match = BLOB_PATH_RE.exec(url.pathname)

  if (!match) {
    return null
  }

  const [, owner, repo, encoded] = match

  if (!OWNER_RE.test(owner) || !REPO_RE.test(repo) || repo === '.' || repo === '..') {
    return null
  }

  let blobPath: string

  try {
    blobPath = decodeURIComponent(encoded).replace(/\/+$/, '')
  } catch {
    blobPath = encoded.replace(/\/+$/, '')
  }

  if (!blobPath || blobPath.split('/').some(segment => segment === '' || segment === '.' || segment === '..')) {
    return null
  }

  const canonical = new URL(url.href)
  canonical.hash = ''

  return { blobPath, href: url.href, owner, repo, url: canonical.href }
}

export function localGithubBlobQueryKey(ref: GithubBlobRef, scope: LocalGithubBlobScope): QueryKey {
  return [
    'local-github-blob',
    scope.connectionId ?? null,
    scope.profile ?? null,
    scope.cwd ?? null,
    scope.sessionId ?? null,
    ref.owner,
    ref.repo,
    ref.blobPath
  ]
}

export function localGithubBlobSearch(ref: GithubBlobRef, scope: LocalGithubBlobScope): string {
  const query = new URLSearchParams({ blob_path: ref.blobPath, owner: ref.owner, repo: ref.repo })

  if (scope.cwd) {
    query.set('cwd', scope.cwd)
  }

  if (scope.profile) {
    query.set('profile', scope.profile)
  }

  if (scope.sessionId) {
    query.set('session_id', scope.sessionId)
  }

  return query.toString()
}

export async function fetchLocalGithubBlob(
  ref: GithubBlobRef,
  scope: LocalGithubBlobScope,
  signal?: AbortSignal
): Promise<LocalGithubBlobResult> {
  if (typeof window === 'undefined' || !window.hermesDesktop?.api) {
    return { matched: false, reason: 'repo_not_local' }
  }

  if (signal?.aborted) {
    return { matched: false, reason: 'repo_not_local' }
  }

  try {
    const value = await hermesApi<unknown>({
      ...(scope.connectionId ? { connectionId: scope.connectionId } : {}),
      ...(scope.profile ? { passive: true, profile: scope.profile } : {}),
      path: `/api/git/local-blob?${localGithubBlobSearch(ref, scope)}`,
      timeoutMs: 15_000
    })

    return normalizeLocalGithubBlobResult(value)
  } catch {
    return { matched: false, reason: 'repo_not_local' }
  }
}

function optionalString(value: unknown): string | undefined {
  return typeof value === 'string' ? value : undefined
}

function nullableString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null
}

function normalizeUnmatchedReason(value: unknown): LocalGithubBlobResult['reason'] {
  const reasons: readonly NonNullable<LocalGithubBlobResult['reason']>[] = [
    'path_not_found',
    'ref_not_found',
    'repo_not_local'
  ]

  return reasons.find(reason => reason === value) ?? 'repo_not_local'
}

function normalizeSourceKind(value: unknown): LocalGithubBlobSourceKind | undefined {
  return value === 'working_tree' || value === 'git_object' ? value : undefined
}

export function normalizeLocalGithubBlobResult(value: unknown): LocalGithubBlobResult {
  if (!value || typeof value !== 'object') {
    return { matched: false, reason: 'repo_not_local' }
  }

  const record = value as Record<string, unknown>

  if (record.matched !== true) {
    return { matched: false, reason: normalizeUnmatchedReason(record.reason) }
  }

  return {
    data_url: nullableString(record.data_url),
    head_matches_ref: record.head_matches_ref === true,
    local_path: nullableString(record.local_path),
    matched: true,
    mime_type: optionalString(record.mime_type),
    owner: optionalString(record.owner),
    path: optionalString(record.path),
    preview_kind: optionalString(record.preview_kind),
    ref: optionalString(record.ref),
    repo: optionalString(record.repo),
    repo_root: optionalString(record.repo_root),
    resolved_commit: optionalString(record.resolved_commit),
    source_kind: normalizeSourceKind(record.source_kind),
    text: typeof record.text === 'string' ? record.text : null,
    truncated_blob: record.truncated_blob === true
  }
}

function utf8ToBase64(text: string): string {
  const bytes = new TextEncoder().encode(text)
  let binary = ''

  for (let index = 0; index < bytes.length; index += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(index, index + 0x8000))
  }

  return btoa(binary)
}

function previewKindFor(kind: string | undefined, path: string): PreviewTarget['previewKind'] {
  if (kind === 'html' || kind === 'image' || kind === 'pdf' || kind === 'svg' || kind === 'text') {
    return kind
  }

  return classifyLocalPreviewFile(path).previewKind
}

function transientBlobTarget(
  result: LocalGithubBlobResult,
  label: string,
  fields: {
    dataUrl: string
    inlineText?: string
    language?: string
    mimeType?: string
    previewKind: NonNullable<PreviewTarget['previewKind']>
    url: string
  }
): PreviewTarget {
  const path = result.path ?? ''

  return {
    dataUrl: fields.dataUrl,
    inlineText: fields.inlineText,
    kind: 'file',
    label,
    language: fields.language,
    mimeType: fields.mimeType,
    path,
    previewKind: fields.previewKind,
    source: path,
    transient: true,
    url: fields.url
  }
}

function workingTreeBlobTarget(result: LocalGithubBlobResult, label: string): PreviewTarget {
  const localPath = result.local_path ?? ''
  const classified = classifyLocalPreviewFile(localPath)

  return {
    kind: 'file',
    label: classified.label || label,
    language: classified.language,
    path: localPath,
    previewKind: previewKindFor(result.preview_kind, localPath) ?? classified.previewKind,
    source: localPath,
    url: pathToFileUrl(localPath)
  }
}

function gitObjectBlobTarget(result: LocalGithubBlobResult, label: string): PreviewTarget | null {
  const path = result.path ?? ''
  const kind = previewKindFor(result.preview_kind, path)

  if (kind === 'html' && result.text != null) {
    const dataUrl = `data:text/html;base64,${utf8ToBase64(result.text)}`

    return transientBlobTarget(result, label, {
      dataUrl,
      mimeType: 'text/html',
      previewKind: 'html',
      url: dataUrl
    })
  }

  if (kind === 'svg' && (result.data_url || result.text != null)) {
    const dataUrl = result.data_url ?? `data:image/svg+xml;base64,${utf8ToBase64(result.text ?? '')}`

    return transientBlobTarget(result, label, {
      dataUrl,
      inlineText: result.text ?? undefined,
      language: 'xml',
      mimeType: result.mime_type ?? 'image/svg+xml',
      previewKind: 'svg',
      url: dataUrl
    })
  }

  if (kind === 'image' && result.data_url) {
    return transientBlobTarget(result, label, {
      dataUrl: result.data_url,
      mimeType: result.mime_type,
      previewKind: 'image',
      url: result.data_url
    })
  }

  if (kind === 'text' && result.text != null) {
    const classified = classifyLocalPreviewFile(path)
    const dataUrl = `data:text/plain;charset=utf-8;base64,${utf8ToBase64(result.text)}`

    return transientBlobTarget(result, label, {
      dataUrl,
      inlineText: result.text,
      language: classified.language,
      mimeType: result.mime_type ?? 'text/plain',
      previewKind: 'text',
      url: dataUrl
    })
  }

  return null
}

/** Turn a matched local blob into a preview target, or null when nothing can be rendered locally. */
export function previewTargetFromLocalBlob(result: LocalGithubBlobResult | null | undefined): PreviewTarget | null {
  if (!result?.matched || !result.path) {
    return null
  }

  const label = result.path.split('/').filter(Boolean).pop() || result.path

  if (result.source_kind === 'working_tree' && result.local_path) {
    return workingTreeBlobTarget(result, label)
  }

  if (result.source_kind !== 'git_object' || result.truncated_blob) {
    return null
  }

  return gitObjectBlobTarget(result, label)
}

export interface LocalGithubBlobState {
  loading: boolean
  result: LocalGithubBlobResult | null
}

/** Query a local GitHub blob; exactly one lookup per (connection, profile, cwd, blob). */
export function useLocalGithubBlob(
  ref: GithubBlobRef | null,
  scope: LocalGithubBlobScope,
  enabled = true
): LocalGithubBlobState {
  const queryKey = useMemo<QueryKey>(
    () => (ref ? localGithubBlobQueryKey(ref, scope) : ['local-github-blob', 'none']),
    [ref, scope]
  )

  const options = queryOptions<LocalGithubBlobResult>({
    queryFn: ({ signal }) =>
      ref ? fetchLocalGithubBlob(ref, scope, signal) : Promise.resolve({ matched: false, reason: 'repo_not_local' }),
    queryKey,
    retry: false,
    staleTime: 30_000
  })

  const query = useQuery({ ...options, enabled: Boolean(ref) && enabled })

  return {
    loading: query.isLoading && Boolean(ref) && enabled,
    result: query.data ?? null
  }
}

/** Test seam: drop cached local-blob answers. */
export function clearLocalGithubBlobCacheForTests(): void {
  queryClient.removeQueries({ queryKey: ['local-github-blob'] })
}
