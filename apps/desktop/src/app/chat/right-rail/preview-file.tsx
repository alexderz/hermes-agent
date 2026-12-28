import { fileUrlToNativePath } from '@hermes/shared'
import { useStore } from '@nanostores/react'
import type * as React from 'react'
import type { ComponentProps, ReactNode } from 'react'
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { defaultRehypePlugins, defaultRemarkPlugins, Streamdown } from 'streamdown'

import { getApiRequestConnection } from '@/api/client'
import { RichCodeBlock } from '@/components/assistant-ui/embeds'
import { CodeEditor } from '@/components/chat/code-editor'
import { FileDiffPanel } from '@/components/chat/diff-lines'
import { FileHistoryButton } from '@/components/chat/file-history-button'
import { LazyShiki as ShikiHighlighter } from '@/components/chat/shiki-highlighter'
import { ShowInFolderFrom } from '@/components/chat/show-in-folder'
import { PageLoader } from '@/components/page-loader'
import { Tip } from '@/components/ui/tooltip'
import { translateNow, useI18n } from '@/i18n'
import {
  desktopFileDiff,
  DesktopFileMissingError,
  desktopFsCacheKey,
  desktopFsRequestRouteKey,
  desktopFsSessionOwner,
  desktopGitRoot,
  isReadFileErrorResult,
  readDesktopFileText,
  type TextFileSource,
  writeDesktopFileText
} from '@/lib/desktop-fs'
import { ExternalLink } from '@/lib/external-link'
import { Check, Pencil, X } from '@/lib/icons'
import { createMemoizedMathPlugin } from '@/lib/katex-memo'
import { normalizeOrLocalPreviewTarget } from '@/lib/local-preview'
import { shikiLanguageForFilename, wrapsLongLines } from '@/lib/markdown-code'
import { normalizeFilePreviewMath } from '@/lib/markdown-preprocess'
import { isBrowserHostedDesktop } from '@/lib/platform'
import {
  decodeHashFragment,
  noteDirectory,
  rehypePreviewHeadingIds,
  remarkPreviewFileLinks,
  scrollPreviewHeading
} from '@/lib/preview-markdown-links'
import { type PreviewMountActive, releasePreviewMount, requestPreviewMount } from '@/lib/preview-mounts'
import { previewTargetFromMarkdownHref } from '@/lib/preview-targets'
import { $touchPointer } from '@/lib/touch-interaction'
import { cn } from '@/lib/utils'
import { getFileRenameSeq, wasFilePathRenamedSince, withFileSaveLock } from '@/store/file-actions'
import { openFileHistory } from '@/store/file-history'
import {
  isPreviewTargetRetargeted,
  isRenamedPreviewTarget,
  markPreviewTabMissing,
  openPreview,
  type PreviewTarget
} from '@/store/preview'
import { setPreviewDirty } from '@/store/preview-edit'
import { $connection } from '@/store/session'
import { notifyWorkspaceChanged } from '@/store/workspace-events'

import {
  PreviewEmptyState,
  previewModeOptions,
  PreviewModeSwitcher,
  type PreviewViewMode,
  SourceView
} from './preview-file-views'
export {
  PreviewEmptyState,
  previewModeOptions,
  PreviewModeSwitcher,
  type PreviewViewMode,
  SourceView
} from './preview-file-views'
import { resolveBinaryPreviewDataUrl, useLocalFileAutoRefresh } from './preview-file-watch'
import { PreviewZoomPopover } from './preview-header'
import {
  type PreviewHeaderSlotModel,
  usePreviewHeaderSlotsEnabled,
  usePreviewHeaderZoom,
  useReportPreviewHeaderSlots
} from './preview-header-slots'
import { usePreviewSelectAll } from './preview-select-all'
import { ReportExportMenu } from './report-export-menu'
import { usePreviewZoom } from './use-preview-zoom'

const SHIKI_THEME = { dark: 'github-dark-default', light: 'github-light-default' } as const
const TEXT_PREVIEW_MAX_BYTES = 8 * 1024 * 1024

// Math plugin for the static file preview, configured once at module scope.
// Mirrors the chat transcript's plugin (`markdown-text.tsx`) — same memoized
// KaTeX wrapper, with `singleDollarTextMath: true` so `$x$` renders inline.
const previewMathPlugin = createMemoizedMathPlugin({ singleDollarTextMath: true })

interface LocalPreviewState {
  binary?: boolean
  byteSize?: number
  dataUrl?: string
  /** Working-tree-vs-HEAD unified diff, when the file has uncommitted changes. */
  diff?: string
  error?: string
  language?: string
  /** The read confirmed the file is gone (not a transient failure) — renders
   *  the explicit tombstone and prunes the tab from future restores. */
  missing?: boolean
  text?: string
  /** The read `text` came from; a save needs it to keep the file's line endings. */
  source?: TextFileSource
  loading: boolean
  /** Some bytes are not UTF-8: they were read as U+FFFD, and writing `text` back would destroy them. */
  lossy?: boolean
  truncated?: boolean
}

// True when focus is in a field that should swallow plain keystrokes (so the
// bare-`e` edit shortcut never fires while the user is typing in the composer,
// a search box, or the editor itself).
function isTypableElement(el: Element | null): boolean {
  if (!el) {
    return false
  }

  const tag = el.tagName

  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (el as HTMLElement).isContentEditable
}

function fileEditScopeKey() {
  // The REST wrapper has its own routing authority. Include it while the
  // resolved connection descriptor is catching up with an activation.
  return JSON.stringify([desktopFsCacheKey(), getApiRequestConnection()])
}

function filePathForTarget(target: PreviewTarget) {
  if (target.path) {
    return target.path
  }

  return fileUrlToNativePath(target.url) ?? target.url
}

function formatBytes(bytes: number | undefined) {
  if (!bytes) {
    return translateNow('preview.unknownSize')
  }

  const units = ['B', 'KB', 'MB', 'GB']
  let value = bytes
  let unit = 0

  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }

  return `${value >= 10 || unit === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[unit]}`
}

function looksBinaryBytes(bytes: Uint8Array) {
  if (!bytes.length) {
    return false
  }

  let suspicious = 0

  for (const byte of bytes.slice(0, 4096)) {
    if (byte === 0) {
      return true
    }

    if (byte < 32 && byte !== 9 && byte !== 10 && byte !== 13) {
      suspicious += 1
    }
  }

  return suspicious / Math.min(bytes.length, 4096) > 0.12
}

function dataUrlToBlob(dataUrl: string) {
  const comma = dataUrl.indexOf(',')

  if (comma < 0 || !dataUrl.startsWith('data:')) {
    throw new Error('Invalid PDF data URL')
  }

  const metadata = dataUrl
    .slice(5, comma)
    .split(';')
    .map(part => part.trim().toLowerCase())

  const payload = dataUrl.slice(comma + 1)

  if (metadata[0] !== 'application/pdf' || !metadata.slice(1).includes('base64')) {
    throw new Error('Invalid PDF data URL type')
  }

  let binary: string

  try {
    binary = atob(decodeURIComponent(payload))
  } catch {
    throw new Error('Invalid PDF data URL payload')
  }

  if (!binary.startsWith('%PDF-')) {
    throw new Error('Invalid PDF file header')
  }

  const bytes = new Uint8Array(binary.length)

  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index)
  }

  return new Blob([bytes], { type: 'application/pdf' })
}

async function readTextPreview(filePath: string, sessionId?: string, full?: boolean) {
  try {
    return await readDesktopFileText(filePath, { sessionId }, full ? { full: true } : undefined)
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)

    if (!message.includes("No handler registered for 'hermes:readFileText'")) {
      throw error
    }
  }

  // Back-compat for a running Electron process whose preload hasn't been
  // restarted since readFileText was added. readFileDataUrl already existed.
  const dataUrl = await window.hermesDesktop.readFileDataUrl(filePath)

  if (isReadFileErrorResult(dataUrl)) {
    throw new Error(dataUrl.message || `File read failed: ${dataUrl.error}`)
  }

  const [, metadata = '', data = ''] = dataUrl.match(/^data:([^,]*),(.*)$/) || []
  const base64 = metadata.includes(';base64')
  const mimeType = metadata.replace(/;base64$/, '') || undefined
  const raw = base64 ? atob(data) : decodeURIComponent(data)
  const bytes = Uint8Array.from(raw, ch => ch.charCodeAt(0))

  return {
    binary: looksBinaryBytes(bytes),
    byteSize: bytes.byteLength,
    mimeType,
    path: filePath,
    text: new TextDecoder().decode(bytes)
  }
}

// Lightweight markdown renderer for file previews. Streamdown does the parse;
// our components keep typography simple and route fenced code through the highlighter
// without the library's copy/download/fullscreen chrome.
const MD_TAG_CLASSES = {
  h1: 'mb-3 mt-6 text-3xl font-bold leading-tight tracking-tight first:mt-0',
  h2: 'mb-2.5 mt-5 text-2xl font-semibold leading-snug tracking-tight first:mt-0',
  h3: 'mb-2 mt-4 text-xl font-semibold leading-snug first:mt-0',
  h4: 'mb-2 mt-3 text-base font-semibold leading-snug first:mt-0',
  p: 'mb-4 leading-relaxed text-foreground last:mb-0',
  ul: 'mb-4 list-disc pl-6 marker:text-muted-foreground/70 last:mb-0',
  ol: 'mb-4 list-decimal pl-6 marker:text-muted-foreground/70 last:mb-0',
  li: 'mt-1 leading-relaxed',
  blockquote: 'mb-4 border-l-2 border-border pl-3 text-muted-foreground italic last:mb-0',
  pre: 'mb-4 overflow-hidden rounded-lg border border-border bg-card font-mono text-xs leading-relaxed last:mb-0 [&_pre]:m-0 [&_pre]:overflow-x-auto [&_pre]:bg-transparent! [&_pre]:p-3 [&_pre]:font-mono',
  hr: 'my-6 border-border',
  th: 'px-3 py-2 text-left text-sm font-semibold text-foreground',
  td: 'px-3 py-2 align-top text-sm leading-relaxed',
  thead: 'bg-muted/35 text-muted-foreground'
} as const

function tagged<T extends keyof typeof MD_TAG_CLASSES>(Tag: T) {
  const base = MD_TAG_CLASSES[Tag]

  const Component = (({ className, ...rest }: ComponentProps<T>) => {
    const Element = Tag as React.ElementType

    return <Element className={cn(base, className)} {...rest} />
  }) as React.FC<ComponentProps<T>>

  Component.displayName = `Md.${Tag}`

  return Component
}

function MarkdownCode({ className, children, ...props }: ComponentProps<'code'>) {
  const language = /language-([^\s]+)/.exec(className || '')?.[1]

  if (!language) {
    return (
      <code
        className={cn(
          'rounded bg-muted px-1 py-0.5 font-mono text-[0.86em] text-pink-700 dark:text-pink-300',
          className
        )}
        {...props}
      >
        {children}
      </code>
    )
  }

  const code = String(children).replace(/\n$/, '')

  const highlighted = <ShikiHighlighter code={code} language={language} theme={SHIKI_THEME} />

  // ```mermaid / ```svg fences route to the shared lazy renderers (same
  // registry the chat transcript uses); everything else stays on the highlighter.
  return <RichCodeBlock code={code} fallback={highlighted} language={language} />
}

function MarkdownTable({ className, ...rest }: ComponentProps<'table'>) {
  return (
    <div className="mb-4 w-full overflow-x-auto rounded-lg border border-border last:mb-0">
      <table
        className={cn(
          'm-0 w-full min-w-[18rem] border-collapse [&_tr]:border-b [&_tr]:border-border last:[&_tr]:border-0',
          className
        )}
        {...rest}
      />
    </div>
  )
}

function MarkdownImage({ alt, src, ...rest }: ComponentProps<'img'>) {
  return (
    <img
      alt={alt ?? ''}
      className="my-3 max-h-96 w-auto max-w-full rounded-lg border border-border object-contain shadow-sm"
      src={src}
      {...rest}
    />
  )
}

const PreviewNoteContext = createContext<string | undefined>(undefined)

const MARKDOWN_LINK_CLASS = 'text-foreground underline underline-offset-2 hover:text-primary'

async function openLinkedNote(target: string, filePath?: string) {
  const preview = await normalizeOrLocalPreviewTarget(target, noteDirectory(filePath))

  if (preview) {
    openPreview(preview)
  }
}

// Same doors as chat links: web → ExternalLink (in-app browser, Cmd/Ctrl for
// native; a blank window is denied by Electron), `#preview/…` → the preview
// rail, `#fragment` → scroll this note (the hash must never reach the router).
function MarkdownLink({ children, className, href, node: _node, ...rest }: ComponentProps<'a'> & { node?: unknown }) {
  const filePath = useContext(PreviewNoteContext)
  const raw = href?.trim() ?? ''
  const fileTarget = previewTargetFromMarkdownHref(raw)
  const linkClass = cn(MARKDOWN_LINK_CLASS, className)

  if (!raw) {
    return <span className={linkClass}>{children}</span>
  }

  if (!fileTarget && !raw.startsWith('#')) {
    return (
      <ExternalLink className={linkClass} href={raw}>
        {children}
      </ExternalLink>
    )
  }

  return (
    <a
      {...rest}
      className={linkClass}
      href={raw}
      onAuxClick={event => void event.preventDefault()}
      onClick={event => {
        event.preventDefault()
        event.stopPropagation()

        if (fileTarget) {
          void openLinkedNote(fileTarget, filePath)

          return
        }

        const root = event.currentTarget.closest('[data-preview-markdown]')

        if (root) {
          scrollPreviewHeading(root, decodeHashFragment(raw))
        }
      }}
    >
      {children}
    </a>
  )
}

const MARKDOWN_COMPONENTS = {
  h1: tagged('h1'),
  h2: tagged('h2'),
  h3: tagged('h3'),
  h4: tagged('h4'),
  p: tagged('p'),
  ul: tagged('ul'),
  ol: tagged('ol'),
  li: tagged('li'),
  blockquote: tagged('blockquote'),
  pre: tagged('pre'),
  code: MarkdownCode,
  hr: tagged('hr'),
  table: MarkdownTable,
  th: tagged('th'),
  td: tagged('td'),
  thead: tagged('thead'),
  img: MarkdownImage,
  a: MarkdownLink
}

// Passing either plugin list REPLACES Streamdown's defaults, so both spread them.
const PREVIEW_REMARK_PLUGINS = [...Object.values(defaultRemarkPlugins), remarkPreviewFileLinks]
const PREVIEW_REHYPE_PLUGINS = [...Object.values(defaultRehypePlugins), rehypePreviewHeadingIds]

export function MarkdownPreview({ filePath, text }: { filePath?: string; text: string }) {
  const mathText = useMemo(() => normalizeFilePreviewMath(text), [text])

  return (
    <PreviewNoteContext.Provider value={filePath}>
      <div
        className="preview-markdown mx-auto max-w-3xl px-4 py-3 text-sm text-foreground"
        data-preview-markdown=""
        data-selectable-text="true"
      >
        <Streamdown
          components={MARKDOWN_COMPONENTS}
          controls={false}
          mode="static"
          parseIncompleteMarkdown={false}
          plugins={{ math: previewMathPlugin }}
          rehypePlugins={PREVIEW_REHYPE_PLUGINS}
          remarkPlugins={PREVIEW_REMARK_PLUGINS}
        >
          {mathText}
        </Streamdown>
      </div>
    </PreviewNoteContext.Provider>
  )
}

/** A scroll container that owns ⌘A / Ctrl+A for the read-only content inside
 *  it. The container, not the centered content, holds the visible empty space,
 *  so a click in the margin around rendered Markdown still scopes select-all. */
export function PreviewSelectAllScroller({
  children,
  className,
  findScope
}: {
  children: ReactNode
  className: string
  findScope?: string
}) {
  return (
    <div className={className} data-find-scope={findScope} {...usePreviewSelectAll()}>
      {children}
    </div>
  )
}

// Cancel / Save controls rendered as the header's trailing slot (not a bar of
// their own) so edit mode reuses the read-mode header row verbatim.
function EditControls({
  dirty,
  onCancel,
  onSave,
  saving
}: {
  dirty: boolean
  onCancel: () => void
  onSave: () => void
  saving: boolean
}) {
  const { t } = useI18n()

  return (
    <>
      <button
        className="flex items-center gap-1 rounded-md px-1.5 text-[0.625rem] font-bold text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
        data-preview-mode-action=""
        onClick={onCancel}
        type="button"
      >
        <X className="size-3" />
        {t.common.cancel}
      </button>
      <button
        className="flex items-center gap-1 rounded-md bg-primary px-2 py-0.5 text-[0.625rem] font-bold text-primary-foreground shadow-xs transition-opacity hover:opacity-90 disabled:opacity-50"
        data-preview-mode-action=""
        disabled={!dirty || saving}
        onClick={onSave}
        type="button"
      >
        <Check className="size-3" />
        {saving ? t.common.saving : t.common.save}
      </button>
    </>
  )
}

class FileRenamedDuringSaveError extends Error {
  constructor() {
    super('This file was renamed while saving. Save again to write to the new path.')
    this.name = 'FileRenamedDuringSaveError'
  }
}

async function runCoordinatedFileSave(options: {
  baseline: string
  draftRef: React.RefObject<string>
  filePath: string
  filePathRef: React.RefObject<string>
  force: boolean
  saveScope: string
  saveScopeChangedMessage: string
  saveTarget: PreviewTarget
  sessionId?: string
  source?: TextFileSource
}): Promise<{ kind: 'conflict' } | { kind: 'saved'; writtenDraft: string }> {
  const {
    baseline,
    draftRef,
    filePath,
    filePathRef,
    force,
    saveScope,
    saveScopeChangedMessage,
    saveTarget,
    sessionId,
    source
  } = options
  const saveRouteKey = desktopFsRequestRouteKey({ sessionScope: { sessionId } })
  const startFileRenameSeq = getFileRenameSeq()

  const requireEditorOwner = () => {
    if (
      fileEditScopeKey() !== saveScope ||
      desktopFsRequestRouteKey({ sessionScope: { sessionId } }) !== saveRouteKey
    ) {
      throw new Error(saveScopeChangedMessage)
    }
  }

  const requirePathUnchanged = () => {
    if (
      filePathRef.current !== filePath ||
      isPreviewTargetRetargeted(saveTarget) ||
      wasFilePathRenamedSince(startFileRenameSeq, saveRouteKey, filePath)
    ) {
      throw new FileRenamedDuringSaveError()
    }
  }

  return withFileSaveLock(saveRouteKey, filePath, async () => {
    requireEditorOwner()
    requirePathUnchanged()

    // Stale-on-disk guard: re-read what's on disk now and compare to the
    // snapshot the user started from. If something changed underneath (an
    // agent edit, an external save), don't clobber it silently — surface the
    // choice. `force` is the user picking "overwrite" from that banner.
    if (!force) {
      try {
        const current = await readTextPreview(filePath, sessionId)

        requireEditorOwner()
        requirePathUnchanged()

        if (!current.binary && (current.text ?? '') !== baseline) {
          return { kind: 'conflict' }
        }
      } catch (error) {
        if (
          error instanceof FileRenamedDuringSaveError ||
          (error instanceof Error && error.message === saveScopeChangedMessage)
        ) {
          throw error
        }
        // Couldn't re-read for the check — fall through after re-checking owner and rename state.
      }
    }

    // Also guards Overwrite and catches any rename that happened while readTextPreview waited.
    requireEditorOwner()
    requirePathUnchanged()

    // Sample the live draft immediately before writing so keystrokes typed
    // during a slow conflict read are included in the saved bytes.
    const writtenDraft = draftRef.current
    await writeDesktopFileText(filePath, writtenDraft, { sessionId }, source)
    requirePathUnchanged()

    return { kind: 'saved', writtenDraft }
  })
}

function useInPlaceRenameReset(
  filePath: string,
  reloadKey: number,
  target: PreviewTarget,
  onReset: (fileChanged: boolean) => void,
  onInPlaceRename: () => void
) {
  const prevFilePathRef = useRef(filePath)
  const prevReloadKeyRef = useRef(reloadKey)
  const targetRef = useRef(target)
  const onResetRef = useRef(onReset)
  const onInPlaceRenameRef = useRef(onInPlaceRename)
  targetRef.current = target
  onResetRef.current = onReset
  onInPlaceRenameRef.current = onInPlaceRename

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- tracks previous filePath/reloadKey props (not an atom) to detect in-place renames
  useEffect(() => {
    const fileChanged = prevFilePathRef.current !== filePath
    const isInPlaceRename =
      prevReloadKeyRef.current === reloadKey &&
      fileChanged &&
      isRenamedPreviewTarget(targetRef.current, prevFilePathRef.current)
    prevFilePathRef.current = filePath
    prevReloadKeyRef.current = reloadKey

    if (isInPlaceRename) {
      onInPlaceRenameRef.current()
    } else {
      onResetRef.current(fileChanged)
    }
  }, [filePath, reloadKey])
}

/** "Show in Explorer" for the previewed file, when its chat's agent runs on this computer. */
export function PreviewShowInFolder({ className, filePath, sessionId }: PreviewFileRef & { className?: string }) {
  const origin = useMemo(() => ({ sessionId }), [sessionId])

  return <ShowInFolderFrom className={cn('size-5', className)} origin={origin} path={filePath} />
}

interface PreviewFileRef {
  filePath: string
  sessionId?: string
}

/** What every view of a file offers: where it is on disk and its saved versions. */
export function PreviewFileActions(file: PreviewFileRef) {
  return (
    <>
      <PreviewShowInFolder {...file} />
      <FileHistoryButton {...file} />
    </>
  )
}

/** A PDF's own toolbar owns its corners, so the file's buttons sit in a header. */
function PdfHeader(file: PreviewFileRef) {
  return (
    <PreviewModeSwitcher active="rendered" modes={[]} onSelect={() => {}} trailing={<PreviewFileActions {...file} />} />
  )
}

function PreviewTrailingActions({
  canEdit,
  filePath,
  isMarkdown,
  mode,
  onEdit,
  sessionId,
  text,
  truncated
}: {
  canEdit: boolean
  filePath: string
  isMarkdown: boolean
  mode: PreviewViewMode
  onEdit: () => void
  sessionId?: string
  text: string
  truncated?: boolean
}) {
  const { t } = useI18n()
  // Export works on the whole rendered report, never a truncated read.
  const exportable = isMarkdown && mode === 'rendered' && !truncated

  return (
    <>
      <PreviewFileActions filePath={filePath} sessionId={sessionId} />
      {exportable && <ReportExportMenu filePath={filePath} sessionId={sessionId} text={text} />}
      {canEdit && (
        <Tip label={`${t.preview.edit} (e)`}>
          <button
            className="flex items-center gap-1 text-[0.625rem] font-bold text-muted-foreground underline-offset-4 transition-colors hover:text-foreground"
            data-preview-mode-action=""
            onClick={onEdit}
            type="button"
          >
            <Pencil className="size-3" />
            {t.preview.edit}
          </button>
        </Tip>
      )}
    </>
  )
}

function FilePreviewWarning({
  target,
  state,
  onSelectRendered,
  showHistory,
  showSource
}: {
  target: PreviewTarget
  state: LocalPreviewState
  onSelectRendered?: () => void
  showHistory: () => void
  showSource: () => void
}) {
  const { t } = useI18n()
  const binary = target.binary || state.binary
  const size = target.byteSize || state.byteSize

  if (!binary && target.transient && !target.dataUrl && onSelectRendered) {
    return (
      <PreviewEmptyState
        body={`${target.label} · ${formatBytes(size)}`}
        primaryAction={{ label: t.preview.previewAnyway, onClick: onSelectRendered }}
        secondaryAction={{ label: t.preview.source, onClick: showSource }}
        title={t.preview.largeTitle}
        tone="warning"
      />
    )
  }

  return (
    <PreviewEmptyState
      body={binary ? t.preview.binaryBody(target.label) : t.preview.largeBody(target.label, formatBytes(size))}
      primaryAction={{ label: t.preview.previewAnyway, onClick: showSource }}
      secondaryAction={{ label: t.preview.versionHistory.title, onClick: showHistory }}
      title={binary ? t.preview.binaryTitle : t.preview.largeTitle}
      tone="warning"
    />
  )
}

// A file can also hold U+FFFD itself. Its text then still encodes to the size on disk.
function lostBytes({ byteSize, text }: { byteSize?: number; text: string }): boolean {
  return text.includes('\uFFFD') && new TextEncoder().encode(text).length !== byteSize
}

/** Says why the pane does not offer the file as it is on disk. */
function PreviewNotice({ lossy, truncated }: Pick<LocalPreviewState, 'lossy' | 'truncated'>) {
  const { t } = useI18n()

  if (!lossy && !truncated) {
    return null
  }

  return (
    <div className="border-b border-border/60 bg-muted/35 px-3 py-1.5 text-[0.68rem] text-muted-foreground">
      {truncated ? t.preview.truncated : t.preview.notUtf8}
    </div>
  )
}

// Editing is only offered for whole, readable text within the save cap (8 MB) —
// never images, binaries, files whose tail was truncated, or files that are not UTF-8.
function canEditTextPreview(
  isText: boolean,
  isImage: boolean,
  blockedByTarget: boolean | undefined,
  state: LocalPreviewState,
  writing: boolean
) {
  return (
    !writing &&
    isText &&
    !isImage &&
    !blockedByTarget &&
    state.text !== undefined &&
    !state.truncated &&
    !state.binary &&
    !state.lossy &&
    (state.byteSize ?? 0) <= TEXT_PREVIEW_MAX_BYTES
  )
}

function buildTextPreviewState(
  result: Awaited<ReturnType<typeof readTextPreview>>,
  fallbackLanguage: string | undefined,
  forcePreview: boolean
): { shouldBlock: boolean; state: LocalPreviewState } {
  const shouldBlock = !forcePreview && (result.binary || (result.byteSize ?? 0) > TEXT_PREVIEW_MAX_BYTES)

  return {
    shouldBlock,
    state: {
      binary: result.binary,
      byteSize: result.byteSize,
      language: result.language || fallbackLanguage || 'text',
      loading: false,
      lossy: !result.binary && !result.truncated && lostBytes(result),
      source: { exactWrites: result.exactWrites, path: result.path },
      text: shouldBlock ? undefined : result.text,
      truncated: result.truncated
    }
  }
}

async function loadOptionalFileDiff(filePath: string): Promise<string> {
  try {
    const root = await desktopGitRoot(filePath)

    return root ? await desktopFileDiff(root, filePath) : ''
  } catch {
    return ''
  }
}

function PreviewZoomTrigger({ zoom }: { zoom: ReturnType<typeof usePreviewZoom> }) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const anchorRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) {
      return
    }

    const onPointerDown = (event: PointerEvent) => {
      const node = event.target

      if (node instanceof Node && anchorRef.current?.contains(node)) {
        return
      }

      setOpen(false)
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false)
      }
    }

    document.addEventListener('pointerdown', onPointerDown, true)
    document.addEventListener('keydown', onKeyDown, true)

    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true)
      document.removeEventListener('keydown', onKeyDown, true)
    }
  }, [open])

  const label =
    zoom.resolvedMode === 'fit'
      ? t.preview.fitToWidth
      : zoom.resolvedMode === 'actual'
        ? t.preview.actualSize
        : `${zoom.scalePercent}%`

  return (
    <div className="relative" ref={anchorRef}>
      <button
        aria-expanded={open}
        aria-haspopup="menu"
        className="flex min-h-11 items-center rounded-md px-2 text-[0.65rem] font-bold text-muted-foreground transition-colors hover:text-foreground"
        data-preview-zoom-trigger=""
        onClick={() => setOpen(current => !current)}
        type="button"
      >
        {label}
      </button>
      {open && (
        <div
          aria-label={t.preview.zoomMenu}
          className="absolute end-0 top-full z-30 mt-1 min-w-52 rounded-lg border border-(--ui-stroke-tertiary) bg-popover p-1 text-popover-foreground shadow-lg"
          role="menu"
        >
          <PreviewZoomPopover
            zoom={{
              onActual: zoom.setActual,
              onFit: zoom.setFit,
              onZoomIn: zoom.zoomIn,
              onZoomOut: zoom.zoomOut,
              resolvedMode: zoom.resolvedMode,
              scalePercent: zoom.scalePercent
            }}
          />
        </div>
      )}
    </div>
  )
}

function PreviewImageStage({ alt, src }: { alt: string; src: string }) {
  const unifiedHeader = usePreviewHeaderSlotsEnabled()
  const [natural, setNatural] = useState<{ height: number; width: number } | null>(null)
  const hints = useMemo(
    () =>
      natural
        ? {
            declared_canvas_height: natural.height,
            declared_canvas_width: natural.width,
            has_viewport_meta: true
          }
        : null,
    [natural]
  )
  const zoom = usePreviewZoom({ entryHints: hints })
  const headerZoom = usePreviewHeaderZoom(zoom)
  const slotModel = useMemo<PreviewHeaderSlotModel>(() => ({ zoom: headerZoom }), [headerZoom])

  useReportPreviewHeaderSlots('image', slotModel)

  const { geometry } = zoom

  return (
    <div className="flex h-full w-full flex-col overflow-hidden bg-transparent" data-preview-image-stage="">
      {!unifiedHeader && (
        <div className="flex h-10 shrink-0 items-center justify-end border-b border-(--ui-stroke-secondary) px-1.5">
          <PreviewZoomTrigger zoom={zoom} />
        </div>
      )}
      <div
        className="min-h-0 flex-1"
        data-preview-image-scroll=""
        ref={zoom.containerCallbackRef}
        style={{ overflow: 'auto', position: 'relative' }}
      >
        <div
          data-preview-clip-wrapper=""
          style={{
            height: `${geometry.clipHeight}px`,
            overflow: 'hidden',
            position: 'relative',
            width: `${geometry.clipWidth}px`
          }}
        >
          <img
            alt={alt}
            className="max-w-none select-none"
            draggable={false}
            onLoad={event => {
              const image = event.currentTarget

              if (image.naturalWidth > 0 && image.naturalHeight > 0) {
                setNatural({ height: image.naturalHeight, width: image.naturalWidth })
              }
            }}
            src={src}
            style={{
              display: 'block',
              height: 'auto',
              transform: geometry.transform,
              transformOrigin: '0 0',
              width: `${natural?.width ?? geometry.frameWidth}px`
            }}
          />
        </div>
      </div>
    </div>
  )
}

function PreviewSvgBody({
  dataUrl,
  filePath,
  label,
  text
}: {
  dataUrl: string
  filePath: string
  label: string
  text?: string
}) {
  const { t } = useI18n()
  const unifiedHeader = usePreviewHeaderSlotsEnabled()
  const [mode, setMode] = useState<'rendered' | 'source'>('rendered')
  const showSource = mode === 'source' && text !== undefined
  const selectMode = useCallback((next: PreviewViewMode) => {
    setMode(next === 'source' ? 'source' : 'rendered')
  }, [])
  const renderedLabel = t.preview.renderedPreview
  const sourceLabel = t.preview.source
  const slotModel = useMemo<PreviewHeaderSlotModel>(
    () => ({
      modes: previewModeOptions(['rendered', 'source'], mode, selectMode, {
        diff: t.preview.diff,
        rendered: renderedLabel,
        source: sourceLabel
      })
    }),
    [mode, renderedLabel, selectMode, sourceLabel, t.preview.diff]
  )

  useReportPreviewHeaderSlots('svg', slotModel)

  return (
    <div className="flex h-full w-full flex-col overflow-hidden bg-transparent">
      {!unifiedHeader && <PreviewModeSwitcher active={mode} modes={['rendered', 'source']} onSelect={selectMode} />}
      {showSource ? (
        <div className="min-h-0 flex-1 overflow-auto outline-none" data-find-scope="preview" tabIndex={-1}>
          <SourceView filePath={filePath} language="xml" text={text ?? ''} />
        </div>
      ) : (
        <div className="min-h-0 flex-1">
          <PreviewImageStage alt={label} src={dataUrl} />
        </div>
      )}
    </div>
  )
}

function PreviewPdfBody({ label, showAction, source }: { label: string; showAction: boolean; source: string }) {
  const { t } = useI18n()
  const unifiedHeader = usePreviewHeaderSlotsEnabled()
  const actionLabel = t.preview.openOrDownloadPdf
  const slotModel = useMemo<PreviewHeaderSlotModel | null>(
    () =>
      showAction
        ? {
            actions: (
              <ExternalLink
                className="inline-flex min-h-11 items-center rounded-md border border-(--ui-stroke-tertiary) bg-background px-3 text-xs font-semibold text-foreground no-underline transition-colors hover:bg-accent/55"
                data-preview-pdf-action=""
                href={source}
              >
                {actionLabel}
              </ExternalLink>
            )
          }
        : null,
    [actionLabel, showAction, source]
  )

  useReportPreviewHeaderSlots('local-pdf', slotModel)

  return (
    <div className="flex h-full w-full flex-col overflow-hidden bg-transparent">
      {showAction && !unifiedHeader && (
        <div className="flex shrink-0 justify-end border-b border-(--ui-stroke-secondary) p-1.5">
          <ExternalLink
            className="inline-flex min-h-11 items-center rounded-md border border-(--ui-stroke-tertiary) bg-background px-3 text-xs font-semibold text-foreground no-underline transition-colors hover:bg-accent/55"
            data-preview-pdf-action=""
            href={source}
          >
            {actionLabel}
          </ExternalLink>
        </div>
      )}
      <div className="min-h-0 flex-1 overflow-hidden">
        <iframe
          aria-label={label}
          className="h-full w-full border-0 bg-white"
          data-preview-pdf-frame=""
          src={source}
          title={label}
        />
      </div>
    </div>
  )
}

function pdfBranch(
  label: string,
  dataUrl: string | undefined,
  mount: PreviewMountActive | null,
  pdfUrl: string | undefined,
  showAction: boolean,
  loadingLabel: string
) {
  const source = mount?.preview_url ?? pdfUrl

  if (source) {
    return <PreviewPdfBody label={label} showAction={Boolean(mount) || showAction} source={source} />
  }

  return dataUrl ? <PageLoader label={loadingLabel} /> : null
}

function imageBranch(dataUrl: string, isSvg: boolean, filePath: string, label: string, text: string | undefined) {
  return isSvg ? (
    <PreviewSvgBody dataUrl={dataUrl} filePath={filePath} label={label} text={text} />
  ) : (
    <PreviewImageStage alt={label} src={dataUrl} />
  )
}

function usePdfPreviewMount(
  filePath: string,
  sessionId: string | undefined,
  enabled: boolean
): PreviewMountActive | null {
  const [mount, setMount] = useState<PreviewMountActive | null>(null)

  useEffect(() => {
    if (!enabled) {
      setMount(null)

      return
    }

    const controller = new AbortController()
    const owner = desktopFsSessionOwner({ sessionId })
    let active = true
    let mountId: string | null = null

    void requestPreviewMount({
      connectionId: owner.connectionId,
      path: filePath,
      profile: owner.profile,
      sessionId,
      signal: controller.signal
    })
      .then(result => {
        if (!active) {
          if (result.mode === 'mount') {
            void releasePreviewMount(result.mount_id, owner)
          }

          return
        }

        if (result.mode !== 'mount') {
          return
        }

        mountId = result.mount_id
        setMount(result)
      })
      .catch(() => {
        // Aborted or offline: the blob-backed PDF viewer stays.
      })

    return () => {
      active = false
      controller.abort()

      if (mountId) {
        void releasePreviewMount(mountId, owner)
      }
    }
  }, [enabled, filePath, sessionId])

  return mount
}

interface LoadLocalPreviewOptions {
  blockedByTarget: boolean
  filePath: string
  forcePreview: boolean
  forceReload: boolean
  isActive: () => boolean
  isImage: boolean
  isPdf: boolean
  isSvg: boolean
  isText: boolean
  sessionId?: string
  setState: React.Dispatch<React.SetStateAction<LocalPreviewState>>
  target: PreviewTarget
}

async function loadBinaryPreviewState({
  filePath,
  forceReload,
  isActive,
  isSvg,
  sessionId,
  target
}: LoadLocalPreviewOptions): Promise<LocalPreviewState | null> {
  const dataUrl = await resolveBinaryPreviewDataUrl(filePath, target.dataUrl, forceReload, sessionId)

  if (!isActive()) {
    return null
  }

  if (!isSvg) {
    return { dataUrl, loading: false }
  }

  try {
    const result = await readTextPreview(filePath, sessionId, true)

    if (!isActive()) {
      return null
    }

    return {
      byteSize: result.byteSize,
      dataUrl,
      language: 'xml',
      loading: false,
      text: result.text,
      truncated: result.truncated
    }
  } catch {
    return isActive() ? { dataUrl, language: 'xml', loading: false } : null
  }
}

async function loadTextPreviewState({
  filePath,
  forcePreview,
  isActive,
  sessionId,
  target
}: LoadLocalPreviewOptions): Promise<{ diff: string; state: LocalPreviewState } | null> {
  const result = await readTextPreview(filePath, sessionId, forcePreview)

  if (!isActive()) {
    return null
  }

  const { shouldBlock, state } = buildTextPreviewState(result, target.language, forcePreview)
  const diff = shouldBlock ? '' : await loadOptionalFileDiff(filePath)

  return isActive() ? { diff, state } : null
}

async function loadLocalPreviewState(options: LoadLocalPreviewOptions): Promise<void> {
  const { blockedByTarget, isActive, isImage, isPdf, isSvg, isText, setState, target } = options
  const inlineText = target.inlineText

  if (inlineText !== undefined) {
    const byteSize = new TextEncoder().encode(inlineText).byteLength

    if (isImage) {
      setState({
        byteSize,
        dataUrl: target.dataUrl,
        language: isSvg ? 'xml' : target.language,
        loading: false,
        text: isSvg ? inlineText : undefined,
        truncated: false
      })

      return
    }

    setState({
      byteSize,
      language: target.language || 'text',
      loading: false,
      text: inlineText,
      truncated: false
    })

    return
  }

  if (blockedByTarget || (!isImage && !isPdf && !isText)) {
    setState({ loading: false })

    return
  }

  setState({ loading: true })

  try {
    if (isImage || isPdf) {
      const next = await loadBinaryPreviewState(options)

      if (next) {
        setState(next)
      }

      return
    }

    const loaded = await loadTextPreviewState(options)

    if (!loaded) {
      return
    }

    setState(loaded.diff.trim() ? { ...loaded.state, diff: loaded.diff } : loaded.state)
  } catch (error) {
    if (!isActive()) {
      return
    }

    const missing = error instanceof DesktopFileMissingError

    if (missing) {
      markPreviewTabMissing(target.url)
    }

    setState({
      error: error instanceof Error ? error.message : String(error),
      loading: false,
      missing
    })
  }
}

function useLocalFileHeaderSlots(input: {
  beginEditAction: () => void
  cancelEdit: () => void
  canEdit: boolean
  dirty: boolean
  editing: boolean
  filePath: string
  isText: boolean
  onSelectRendered?: () => void
  saveEditAction: () => void
  saving: boolean
  sessionId?: string
  setUserMode: (mode: PreviewViewMode) => void
  state: LocalPreviewState
  target: PreviewTarget
  userMode: null | PreviewViewMode
}): {
  isMarkdown: boolean
  mode: PreviewViewMode
  selectMode: (next: PreviewViewMode) => void
  textModes: PreviewViewMode[]
} {
  const { t } = useI18n()
  const {
    beginEditAction,
    cancelEdit,
    canEdit,
    dirty,
    editing,
    filePath,
    isText,
    onSelectRendered,
    saveEditAction,
    saving,
    sessionId,
    setUserMode,
    state,
    target,
    userMode
  } = input
  const textReady = isText && state.text !== undefined
  const isMarkdown = (state.language || target.language) === 'markdown'
  const hasDiff = Boolean(state.diff && state.diff.trim())
  const textModes = useMemo<PreviewViewMode[]>(() => {
    if (!textReady) {
      return []
    }

    const modes: PreviewViewMode[] = []

    if (isMarkdown || onSelectRendered) {
      modes.push('rendered')
    }

    modes.push('source')

    if (hasDiff) {
      modes.push('diff')
    }

    return modes
  }, [hasDiff, isMarkdown, onSelectRendered, textReady])
  const autoMode: PreviewViewMode = hasDiff ? 'diff' : isMarkdown ? 'rendered' : 'source'
  const mode = userMode && textModes.includes(userMode) ? userMode : onSelectRendered ? 'source' : autoMode
  const selectMode = useCallback(
    (next: PreviewViewMode) => {
      if (next === 'rendered' && onSelectRendered) {
        onSelectRendered()
      } else {
        setUserMode(next)
      }
    },
    [onSelectRendered, setUserMode]
  )
  const renderedLabel = t.preview.renderedPreview
  const sourceLabel = t.preview.source
  const diffLabel = t.preview.diff
  const textModeOptions = useMemo(
    () =>
      previewModeOptions(textModes, mode, selectMode, {
        diff: diffLabel,
        rendered: renderedLabel,
        source: sourceLabel
      }),
    [diffLabel, mode, renderedLabel, selectMode, sourceLabel, textModes]
  )
  const editingActions = useMemo(
    () => <EditControls dirty={dirty} onCancel={cancelEdit} onSave={saveEditAction} saving={saving} />,
    [cancelEdit, dirty, saveEditAction, saving]
  )
  const textActions = useMemo(
    () => (
      <PreviewTrailingActions
        canEdit={canEdit}
        filePath={filePath}
        isMarkdown={isMarkdown}
        mode={mode}
        onEdit={beginEditAction}
        sessionId={sessionId}
        text={state.text ?? ''}
        truncated={state.truncated}
      />
    ),
    [beginEditAction, canEdit, filePath, isMarkdown, mode, sessionId, state.text, state.truncated]
  )
  const editingModel = useMemo<PreviewHeaderSlotModel>(() => ({ actions: editingActions }), [editingActions])
  const textModel = useMemo<PreviewHeaderSlotModel | null>(
    () => (textReady ? { actions: textActions, modes: textModeOptions } : null),
    [textActions, textModeOptions, textReady]
  )

  useReportPreviewHeaderSlots('local-file', editing ? editingModel : textModel)

  return { isMarkdown, mode, selectMode, textModes }
}

function usePdfPreviewObjectUrl(
  isPdf: boolean,
  dataUrl: string | undefined,
  setPdfUrl: (url: string | undefined) => void,
  setPdfError: (message: string | undefined) => void
): void {
  useEffect(() => {
    setPdfUrl(undefined)
    setPdfError(undefined)

    if (!isPdf || !dataUrl) {
      return
    }

    // Chromium's PDF viewer is blank for large data: URLs in an iframe. Use a
    // blob URL instead, and revoke it when the target or loaded bytes change.
    if (typeof URL.createObjectURL !== 'function') {
      setPdfError('PDF preview requires object URL support')

      return
    }

    let objectUrl: string

    try {
      objectUrl = URL.createObjectURL(dataUrlToBlob(dataUrl))
      setPdfUrl(objectUrl)
    } catch (error) {
      setPdfError(error instanceof Error ? error.message : String(error))

      return
    }

    return () => URL.revokeObjectURL(objectUrl)
  }, [dataUrl, isPdf, setPdfError, setPdfUrl])
}

// Publish the unsaved state to the rail so the tab can show a modified dot.
// Keyed by url; cleared on unmount/tab-change so a stale dot never lingers.
function usePreviewDirtyState(url: string, dirty: boolean): void {
  useEffect(() => {
    setPreviewDirty(url, dirty)

    return () => setPreviewDirty(url, false)
  }, [dirty, url])
}

function useEditorChangeTracker(
  draftRef: { current: string },
  baselineRef: { current: string },
  setDirty: React.Dispatch<React.SetStateAction<boolean>>
): (value: string) => void {
  return useCallback(
    (value: string) => {
      draftRef.current = value
      const next = value !== baselineRef.current
      setDirty(prev => (prev === next ? prev : next))
    },
    [baselineRef, draftRef, setDirty]
  )
}

function FileSaveNotices({
  conflict,
  onDiscard,
  onOverwrite,
  saveError
}: {
  conflict: boolean
  onDiscard: () => void
  onOverwrite: () => void
  saveError: null | string
}) {
  const { t } = useI18n()

  return (
    <>
      {conflict && (
        <div className="shrink-0 border-b border-ds-warning/40 bg-ds-warning/10 px-3 py-2 text-[0.7rem] text-ds-warning">
          <div className="font-semibold">{t.preview.diskChangedTitle}</div>
          <div className="mt-0.5 leading-relaxed">{t.preview.diskChangedBody}</div>
          <div className="mt-1.5 flex gap-3">
            <button
              className="font-bold underline underline-offset-4 transition-opacity hover:opacity-80"
              onClick={onOverwrite}
              type="button"
            >
              {t.preview.overwrite}
            </button>
            <button
              className="font-bold underline underline-offset-4 transition-opacity hover:opacity-80"
              onClick={onDiscard}
              type="button"
            >
              {t.preview.discardReload}
            </button>
          </div>
        </div>
      )}
      {saveError && (
        <div className="shrink-0 border-b border-destructive/40 bg-destructive/10 px-3 py-1.5 text-[0.7rem] text-destructive">
          {t.preview.saveFailed(saveError)}
        </div>
      )}
    </>
  )
}

export function LocalFilePreview({
  autoReloadKey = 0,
  initialSource = false,
  onClose,
  onSelectRendered,
  reloadKey,
  sessionId,
  target
}: {
  autoReloadKey?: number
  initialSource?: boolean
  onClose?: () => void
  onSelectRendered?: () => void
  reloadKey: number
  sessionId?: string
  target: PreviewTarget
}) {
  const { t } = useI18n()
  const unifiedHeader = usePreviewHeaderSlotsEnabled()
  const [state, setState] = useState<LocalPreviewState>({ loading: true })
  const [forcedPath, setForcedPath] = useState<string | null>(initialSource ? filePathForTarget(target) : null)
  const [pdfError, setPdfError] = useState<string>()
  const [pdfUrl, setPdfUrl] = useState<string>()
  // User-picked view; null = auto (diff when changed, else rendered markdown,
  // else source). Reset when the previewed file changes.
  const [userMode, setUserMode] = useState<null | PreviewViewMode>(null)
  // Spot-editor state. The editor owns its buffer (keyed by `editorKey`); the
  // live draft + the snapshot the user started from live in refs so typing
  // never re-renders this (large) component — `dirty` is the only render-worthy
  // signal and it flips just once when crossing the clean↔dirty boundary.
  // `selfReload` re-runs the load after a save without the parent.
  const [editing, setEditing] = useState(false)
  const editingRef = useRef(editing)
  editingRef.current = editing
  const editStartAutoKeyRef = useRef(0)
  const draftRef = useRef('')
  const baselineRef = useRef('')
  const editorScopeRef = useRef('')
  const [dirty, setDirty] = useState(false)
  const [editorKey, setEditorKey] = useState(0)
  const [saving, setSaving] = useState(false)
  // The file whose write has not answered yet, even when its editor was closed meanwhile. It cannot be
  // edited again before that: the new edit would start on the text from before the save.
  const [writingPath, setWritingPath] = useState<null | string>(null)
  const [saveError, setSaveError] = useState<null | string>(null)
  const [conflict, setConflict] = useState(false)
  const [selfReload, setSelfReload] = useState(0)
  // For the bare-`e` shortcut: the read-view root (to detect focus-within) and a
  // hover flag (no state — only the keydown handler reads it).
  const readViewRef = useRef<HTMLDivElement>(null)
  const hoverRef = useRef(false)
  const connection = useStore($connection)
  const touchPointer = useStore($touchPointer)
  const fsCacheKey = desktopFsCacheKey(connection)
  const filePath = filePathForTarget(target)
  const forcePreview = forcedPath === filePath
  const filePathRef = useRef(filePath)
  filePathRef.current = filePath
  const renameAbortErrorRef = useRef(false)
  const isSvg = target.previewKind === 'svg'
  const isImage = target.previewKind === 'image' || isSvg
  const isPdf = target.previewKind === 'pdf'
  const mountablePdf = isPdf && isBrowserHostedDesktop()
  const pdfMount = usePdfPreviewMount(filePath, sessionId, mountablePdf)

  useLocalFileAutoRefresh(
    autoReloadKey,
    filePath,
    sessionId,
    editingRef,
    baselineRef,
    setConflict,
    setSelfReload,
    readTextPreview
  )

  useInPlaceRenameReset(
    filePath,
    reloadKey,
    target,
    fileChanged => {
      if (fileChanged) {
        setForcedPath(null)
      }

      setUserMode(null)
      setEditing(false)
      setDirty(false)
      setSaving(false)
      renameAbortErrorRef.current = false
      setSaveError(null)
      setConflict(false)
    },
    () => {
      setForcedPath(previous => (previous === null ? null : filePath))
      if (renameAbortErrorRef.current) {
        renameAbortErrorRef.current = false
      } else {
        setSaveError(null)
      }
    }
  )

  // In source mode HTML files take the same path as plain text files; the
  // pane owns the rendered (webview) mode. `previewKind === 'binary'` arrives
  // when the file is forcibly previewed past the binary refusal screen.
  const isText = target.previewKind === 'text' || target.previewKind === 'binary' || target.previewKind === 'html'

  const blockedByTarget = !isImage && !isPdf && !forcePreview && Boolean(target.binary || target.large)

  useEffect(() => {
    let active = true

    void loadLocalPreviewState({
      blockedByTarget,
      filePath,
      forcePreview,
      forceReload: reloadKey > 0 || selfReload > 0,
      isActive: () => active,
      isImage,
      isPdf,
      isSvg,
      isText,
      sessionId,
      setState,
      target
    })

    return () => {
      active = false
    }
  }, [
    blockedByTarget,
    filePath,
    forcePreview,
    fsCacheKey,
    isImage,
    isPdf,
    isSvg,
    isText,
    reloadKey,
    selfReload,
    sessionId,
    target
  ])

  usePdfPreviewObjectUrl(isPdf, state.dataUrl, setPdfUrl, setPdfError)

  const sourceLanguage = shikiLanguageForFilename(filePath) || state.language || 'text'
  const canEdit =
    target.inlineText === undefined &&
    canEditTextPreview(isText, isImage, blockedByTarget, state, writingPath === filePath)

  // Per-keystroke: update the draft ref (no render) and only set `dirty` when it
  // actually changes — React bails on an identical value, so a long typing run
  // triggers a single re-render at most.
  const handleEditorChange = useEditorChangeTracker(draftRef, baselineRef, setDirty)

  usePreviewDirtyState(target.url, editing && dirty)

  const beginEdit = () => {
    editStartAutoKeyRef.current = autoReloadKey
    const text = state.text ?? ''
    editorScopeRef.current = fileEditScopeKey()
    baselineRef.current = text
    draftRef.current = text
    setDirty(false)
    setEditorKey(key => key + 1)
    setSaving(false)
    setSaveError(null)
    setConflict(false)
    setEditing(true)
  }

  // Latest `beginEdit` for the keydown listener, so the listener can stay
  // subscribed across renders without recreating itself or going stale.
  const beginEditRef = useRef(beginEdit)
  beginEditRef.current = beginEdit
  const beginEditAction = useCallback(() => beginEditRef.current(), [])
  const saveEditActionRef = useRef<() => void>(() => undefined)
  const saveEditAction = useCallback(() => saveEditActionRef.current(), [])

  // Bare `e` enters edit mode when the file pane is hovered or focused and no
  // typable field has focus — a fast, button-free path (double-click felt laggy
  // because of the browser's click-disambiguation delay).
  useEffect(() => {
    if (!canEdit || editing) {
      return
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'e' || event.metaKey || event.ctrlKey || event.altKey) {
        return
      }

      if (isTypableElement(document.activeElement)) {
        return
      }

      const root = readViewRef.current
      const focusWithin = Boolean(root && document.activeElement && root.contains(document.activeElement))

      if (!hoverRef.current && !focusWithin) {
        return
      }

      event.preventDefault()
      beginEditRef.current()
    }

    window.addEventListener('keydown', onKeyDown)

    return () => window.removeEventListener('keydown', onKeyDown)
  }, [canEdit, editing])

  // Drops the loaded text together with the editor: it is older than the file now, and an Edit
  // pressed before the reload starts would open on it.
  const closeAndReload = () => {
    setEditing(false)
    setState({ loading: true })
    setSelfReload(n => n + 1)
  }

  const cancelEdit = () => {
    setSaveError(null)
    setConflict(false)

    // The baseline moves when a save lands while the user types on, which leaves the editor open.
    if (autoReloadKey !== editStartAutoKeyRef.current || baselineRef.current !== state.text) {
      closeAndReload()
    } else {
      setEditing(false)
    }
  }

  const discardAndReload = () => {
    setConflict(false)
    setSaveError(null)
    closeAndReload()
  }

  const saveEdit = async (force = false) => {
    if (saving) {
      return
    }

    setSaving(true)
    renameAbortErrorRef.current = false
    setSaveError(null)

    const savePath = filePath
    const closedMeanwhile = () => !editingRef.current && filePathRef.current === savePath
    let closedByThisSave = false
    setWritingPath(savePath)

    try {
      const outcome = await runCoordinatedFileSave({
        baseline: baselineRef.current,
        draftRef,
        filePath: savePath,
        filePathRef,
        force,
        saveScope: editorScopeRef.current,
        saveScopeChangedMessage: t.preview.saveScopeChanged,
        saveTarget: target,
        sessionId,
        source: state.source
      })

      if (closedMeanwhile()) {
        notifyWorkspaceChanged()

        return
      }

      if (outcome.kind === 'conflict') {
        setConflict(true)

        return
      }

      baselineRef.current = outcome.writtenDraft
      setConflict(false)
      notifyWorkspaceChanged()

      // Keep the editor open and dirty if the user typed additional edits while
      // the write request was in flight, so those keystrokes are never dropped.
      if (draftRef.current !== outcome.writtenDraft) {
        setDirty(true)
      } else {
        // At once: a key pressed before a scheduled close would still reach the editor and go down with it.
        closedByThisSave = true
        flushSync(() => {
          setDirty(false)
          closeAndReload()
        })
      }
    } catch (error) {
      if (error instanceof FileRenamedDuringSaveError && filePathRef.current === savePath) {
        renameAbortErrorRef.current = true
      }

      setSaveError(error instanceof Error ? error.message : String(error))
    } finally {
      setSaving(false)
      setWritingPath(path => (path === savePath ? null : path))

      // Cancel came first: what is on disk now is only known from a new read.
      if (!closedByThisSave && closedMeanwhile()) {
        closeAndReload()
      }
    }
  }

  saveEditActionRef.current = () => void saveEdit()

  const { isMarkdown, mode, selectMode, textModes } = useLocalFileHeaderSlots({
    beginEditAction,
    cancelEdit,
    canEdit,
    dirty,
    editing,
    filePath,
    isText,
    onSelectRendered,
    saveEditAction,
    saving,
    sessionId,
    setUserMode,
    state,
    target,
    userMode
  })

  // Rendered before the loading/error branches so a background re-read (file
  // watcher, workspace tick) can't unmount the editor and drop the draft. Uses
  // the SAME container + fixed-height header as the read view so entering edit
  // never shifts the body — only the trailing controls and the body swap.
  if (editing) {
    return (
      <div className="flex h-full flex-col overflow-hidden bg-transparent">
        {!unifiedHeader && (
          <PreviewModeSwitcher
            active="source"
            modes={[]}
            onSelect={() => {}}
            trailing={<EditControls dirty={dirty} onCancel={cancelEdit} onSave={saveEditAction} saving={saving} />}
          />
        )}
        <FileSaveNotices
          conflict={conflict}
          onDiscard={discardAndReload}
          onOverwrite={() => void saveEdit(true)}
          saveError={saveError}
        />
        <div className="min-h-0 flex-1 overflow-hidden">
          <CodeEditor
            filePath={filePath}
            initialValue={baselineRef.current}
            key={editorKey}
            onCancel={cancelEdit}
            onChange={handleEditorChange}
            onSave={() => void saveEdit()}
            wrap={wrapsLongLines(sourceLanguage)}
          />
        </div>
      </div>
    )
  }

  if (state.loading) {
    return <PageLoader label={t.preview.loading} />
  }

  if (state.missing) {
    return (
      <PreviewEmptyState body={t.preview.missingBody(target.label)} title={t.preview.missingTitle} tone="warning" />
    )
  }

  // A preview that can't load (the file was moved or deleted) is a dead end,
  // so it carries its own way out rather than leaving it to the tab strip.
  const closeAction = onClose ? { label: t.common.close, onClick: onClose } : undefined

  if (state.error) {
    return <PreviewEmptyState body={state.error} primaryAction={closeAction} title={t.preview.unavailable} />
  }

  if (pdfError) {
    return <PreviewEmptyState body={pdfError} primaryAction={closeAction} title={t.preview.unavailable} />
  }

  if (
    !isImage &&
    !isPdf &&
    !forcePreview &&
    (target.binary || target.large || state.binary || (state.byteSize ?? 0) > TEXT_PREVIEW_MAX_BYTES)
  ) {
    return (
      <FilePreviewWarning
        onSelectRendered={onSelectRendered}
        showHistory={() => openFileHistory({ path: filePath, storedId: sessionId })}
        showSource={() => setForcedPath(filePath)}
        state={state}
        target={target}
      />
    )
  }

  if (isImage && state.dataUrl) {
    return imageBranch(state.dataUrl, isSvg, filePath, target.label, state.text)
  }

  if (isPdf) {
    return pdfBranch(target.label, state.dataUrl, pdfMount, pdfUrl, touchPointer, t.preview.loading)
  }

  if (isText && state.text !== undefined) {
    return (
      <div
        className="flex h-full flex-col overflow-hidden bg-transparent"
        onMouseEnter={() => {
          hoverRef.current = true
        }}
        onMouseLeave={() => {
          hoverRef.current = false
        }}
        ref={readViewRef}
      >
        <PreviewNotice lossy={state.lossy} truncated={state.truncated} />
        {!unifiedHeader && (
          <PreviewModeSwitcher
            active={mode}
            modes={textModes}
            onSelect={selectMode}
            trailing={
              <PreviewTrailingActions
                canEdit={canEdit}
                filePath={filePath}
                isMarkdown={isMarkdown}
                mode={mode}
                onEdit={beginEditAction}
                sessionId={sessionId}
                text={state.text}
                truncated={state.truncated}
              />
            }
          />
        )}
        {/* Find scope for ⌘F while this preview has focus (#174650). */}
        {mode === 'rendered' ? (
          <PreviewSelectAllScroller className="min-h-0 flex-1 overflow-auto outline-none" findScope="preview">
            <MarkdownPreview filePath={filePath} text={state.text} />
          </PreviewSelectAllScroller>
        ) : (
          // Source owns its select-all (with the full windowed buffer); diff
          // keeps the native one. Focusable (not tabbable) so Escape from the
          // find bar can hand focus back.
          <div className="min-h-0 flex-1 overflow-auto outline-none" data-find-scope="preview" tabIndex={-1}>
            {mode === 'diff' ? (
              <FileDiffPanel
                className="mx-0 mb-0 h-full max-h-none"
                diff={state.diff ?? ''}
                fullText={state.text}
                path={filePath}
                showLineNumbers
              />
            ) : (
              <SourceView filePath={filePath} language={sourceLanguage} text={state.text} />
            )}
          </div>
        )}
      </div>
    )
  }

  return <PreviewEmptyState body={t.preview.noInlineBody(target.mimeType || '')} title={t.preview.noInlineTitle} />
}
