import type { CSSProperties, DragEvent as ReactDragEvent, MouseEvent as ReactMouseEvent, ReactNode } from 'react'
import { Fragment, useEffect, useMemo, useState } from 'react'

import { requestComposerFocus, requestComposerInsertRefs } from '@/app/chat/composer/focus'
import { droppedFileInlineRef } from '@/app/chat/composer/inline-refs'
import { HERMES_PATHS_MIME } from '@/app/chat/hooks/use-composer-actions'
import { chunkTextLines, useFixedRowWindow } from '@/components/chat/fixed-row-window'
import { LazyShiki as ShikiHighlighter } from '@/components/chat/shiki-highlighter'
import { translateNow, useI18n } from '@/i18n'
import { isComposerChord } from '@/lib/keybinds/chords'
import { wrapsLongLines } from '@/lib/markdown-code'
import { downloadGatewayFileWithFeedback } from '@/lib/media'
import { cn } from '@/lib/utils'
import type { PreviewTarget } from '@/store/preview'
import { $currentCwd } from '@/store/session'

import { type PreviewHeaderModeOption } from './preview-header'
import { usePreviewSelectAll } from './preview-select-all'
import { type SourceBodyProps, WrappedSource } from './preview-wrapped-source'

const SHIKI_THEME = { dark: 'github-dark-default', light: 'github-light-default' } as const
const SOURCE_CHUNK_LINES = 200
const SOURCE_LINE_PX = 20
const SOURCE_OVERSCAN_LINES = 400

type EmptyStateTone = 'neutral' | 'warning'

const TONE_STYLES: Record<EmptyStateTone, { cube: string; primary: string }> = {
  neutral: {
    cube: 'text-muted-foreground/35',
    primary: 'border-border bg-background text-foreground hover:bg-accent'
  },
  warning: {
    cube: 'text-ds-warning/70',
    primary: 'border-ds-warning/40 bg-ds-warning/10 text-ds-warning hover:bg-ds-warning/15'
  }
}

function PreviewCubeIcon({ className }: { className?: string }) {
  return (
    <svg aria-hidden="true" className={cn('size-16', className)} viewBox="0 0 64 64">
      <path
        d="M32 5 56 18.5v27L32 59 8 45.5v-27L32 5Z"
        fill="none"
        stroke="currentColor"
        strokeLinejoin="round"
        strokeWidth="1.25"
      />
      <path
        d="M8 18.5 32 32l24-13.5M32 32v27"
        fill="none"
        stroke="currentColor"
        strokeLinejoin="round"
        strokeWidth="1.25"
      />
      <path d="M20 11.75 44 25.25" fill="none" opacity="0.45" stroke="currentColor" strokeWidth="0.9" />
    </svg>
  )
}

interface PreviewEmptyStateAction {
  disabled?: boolean
  label: string
  onClick: () => void
}

interface PreviewEmptyStateProps {
  body?: ReactNode
  consoleHeight?: number
  extraAction?: PreviewEmptyStateAction
  primaryAction?: PreviewEmptyStateAction
  secondaryAction?: PreviewEmptyStateAction
  title: string
  tone?: EmptyStateTone
}

export function PreviewEmptyState({
  body,
  consoleHeight = 0,
  extraAction,
  primaryAction,
  secondaryAction,
  title,
  tone = 'neutral'
}: PreviewEmptyStateProps) {
  const styles = TONE_STYLES[tone]

  return (
    <div
      className="absolute inset-x-0 top-0 z-10 grid place-items-center bg-background px-8 py-10 text-center bottom-(--preview-error-bottom)"
      style={{ '--preview-error-bottom': `${consoleHeight}px` } as CSSProperties}
    >
      <div className="grid max-w-sm justify-items-center gap-5">
        <PreviewCubeIcon className={styles.cube} />
        <div className="grid gap-2">
          <div className="text-sm font-medium text-foreground">{title}</div>
          {body && <div className="text-xs leading-relaxed text-muted-foreground">{body}</div>}
        </div>
        {(primaryAction || secondaryAction || extraAction) && (
          <div className="grid justify-items-center gap-2">
            {primaryAction && (
              <button
                className={cn(
                  'rounded-full border px-3.5 py-1.5 text-xs font-medium shadow-xs transition-colors disabled:cursor-default disabled:opacity-60',
                  styles.primary
                )}
                disabled={primaryAction.disabled}
                onClick={primaryAction.onClick}
                type="button"
              >
                {primaryAction.label}
              </button>
            )}
            {(secondaryAction || extraAction) && (
              <div className="flex flex-wrap items-center justify-center gap-3">
                {secondaryAction && (
                  <button
                    className="text-[0.6875rem] font-medium text-muted-foreground underline decoration-current/20 underline-offset-4 transition-colors hover:text-foreground disabled:cursor-default disabled:text-muted-foreground/55 disabled:no-underline"
                    disabled={secondaryAction.disabled}
                    onClick={secondaryAction.onClick}
                    type="button"
                  >
                    {secondaryAction.label}
                  </button>
                )}
                {extraAction && (
                  <button
                    className="text-[0.6875rem] font-medium text-muted-foreground underline decoration-current/20 underline-offset-4 transition-colors hover:text-foreground disabled:cursor-default disabled:text-muted-foreground/55 disabled:no-underline"
                    disabled={extraAction.disabled}
                    onClick={extraAction.onClick}
                    type="button"
                  >
                    {extraAction.label}
                  </button>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}

function formatBytes(bytes: number | undefined): string {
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

export function previewDownloadPath(target: PreviewTarget): string | null {
  if (
    target.kind !== 'file' ||
    target.inlineText !== undefined ||
    (target.transient && target.dataUrl && !target.path)
  ) {
    return null
  }

  const raw = target.path || target.source

  return raw?.trim() ? raw.trim() : null
}

export function FilePreviewWarning({
  target,
  state,
  onSelectRendered,
  sessionId,
  showHistory,
  showSource
}: {
  target: PreviewTarget
  state: { binary?: boolean; byteSize?: number }
  onSelectRendered?: () => void
  sessionId?: string
  showHistory: () => void
  showSource: () => void
}) {
  const { t } = useI18n()
  const binary = target.binary || state.binary
  const size = target.byteSize || state.byteSize
  const downloadPath = previewDownloadPath(target)
  const downloadAction = downloadPath
    ? {
        label: t.fileMenu.download,
        onClick: () => void downloadGatewayFileWithFeedback(downloadPath, sessionId ? { sessionId } : undefined)
      }
    : undefined

  if (!binary && target.transient && !target.dataUrl && onSelectRendered) {
    return (
      <PreviewEmptyState
        body={`${target.label} · ${formatBytes(size)}`}
        extraAction={downloadAction}
        primaryAction={{ label: t.preview.previewAnyway, onClick: onSelectRendered }}
        secondaryAction={{ label: t.preview.source, onClick: showSource }}
        title={t.preview.largeTitle}
        tone="warning"
      />
    )
  }

  if (binary && downloadAction) {
    return (
      <PreviewEmptyState
        body={t.preview.binaryBody(target.label)}
        extraAction={{ label: t.preview.versionHistory.title, onClick: showHistory }}
        primaryAction={downloadAction}
        secondaryAction={{ label: t.preview.previewAnyway, onClick: showSource }}
        title={t.preview.binaryTitle}
        tone="warning"
      />
    )
  }

  return (
    <PreviewEmptyState
      body={binary ? t.preview.binaryBody(target.label) : t.preview.largeBody(target.label, formatBytes(size))}
      extraAction={downloadAction ? { label: t.preview.versionHistory.title, onClick: showHistory } : undefined}
      primaryAction={{ label: t.preview.previewAnyway, onClick: showSource }}
      secondaryAction={downloadAction ?? { label: t.preview.versionHistory.title, onClick: showHistory }}
      title={binary ? t.preview.binaryTitle : t.preview.largeTitle}
      tone="warning"
    />
  )
}

export type PreviewViewMode = 'diff' | 'rendered' | 'source'

export function PreviewModeSwitcher({
  active,
  modes,
  onSelect,
  trailing
}: {
  active: PreviewViewMode
  modes: PreviewViewMode[]
  onSelect: (mode: PreviewViewMode) => void
  trailing?: ReactNode
}) {
  const { t } = useI18n()
  const showModes = modes.length > 1

  if (!showModes && !trailing) {
    return null
  }

  const label: Record<PreviewViewMode, string> = {
    diff: t.preview.diff,
    rendered: t.preview.renderedPreview,
    source: t.preview.source
  }

  return (
    // Minimum height so the header is byte-identical between read and edit modes —
    // swapping the trailing controls must never move the body below it.
    <div
      className="flex min-h-7 shrink-0 items-center justify-end gap-3 border-b border-border/40 px-3"
      data-preview-mode-switcher=""
    >
      {showModes &&
        modes.map(mode => (
          <button
            className={cn(
              'text-[0.625rem] font-bold underline-offset-4 transition-colors',
              mode === active
                ? 'text-foreground underline decoration-current/30'
                : 'text-muted-foreground hover:text-foreground'
            )}
            data-preview-mode-action=""
            key={mode}
            onClick={() => onSelect(mode)}
            type="button"
          >
            {label[mode]}
          </button>
        ))}
      {trailing && <div className="flex items-center gap-1.5">{trailing}</div>}
    </div>
  )
}

export function previewModeOptions(
  modes: readonly PreviewViewMode[],
  active: PreviewViewMode,
  onSelect: (mode: PreviewViewMode) => void,
  labels: Record<PreviewViewMode, string>
): PreviewHeaderModeOption[] {
  return modes.map(mode => ({
    active: mode === active,
    id: mode,
    label: labels[mode],
    onSelect: () => onSelect(mode)
  }))
}

interface LineSelection {
  end: number
  start: number
}

function startLineDrag(event: ReactDragEvent<HTMLElement>, filePath: string, { end, start }: LineSelection) {
  const lineEnd = end > start ? end : undefined
  const label = lineEnd ? `${filePath}:${start}-${end}` : `${filePath}:${start}`

  event.dataTransfer.setData(HERMES_PATHS_MIME, JSON.stringify([{ line: start, lineEnd, path: filePath }]))
  event.dataTransfer.setData('text/plain', label)
  event.dataTransfer.effectAllowed = 'copy'
}

/** Windowed, syntax-highlighted source. The gutter's line selection produces a
 *  `path:line` composer ref, so it is inert without a `filePath` (artifact
 *  content has no path to reference lines against). */
export function SourceView({ filePath, language, text }: { filePath?: string; language: string; text: string }) {
  const { t } = useI18n()
  const [selection, setSelection] = useState<LineSelection | null>(null)
  const inSelection = (line: number) => selection != null && line >= selection.start && line <= selection.end

  const handleLineClick = (event: ReactMouseEvent, line: number) => {
    if (!filePath) {
      return
    }

    if (event.shiftKey && selection) {
      setSelection({ end: Math.max(selection.end, line), start: Math.min(selection.start, line) })

      return
    }

    if (selection?.start === line && selection.end === line) {
      setSelection(null)

      return
    }

    setSelection({ end: line, start: line })
  }

  const handleDragStart = (event: ReactDragEvent<HTMLElement>, line: number) => {
    if (!filePath) {
      return
    }

    startLineDrag(event, filePath, inSelection(line) && selection ? selection : { end: line, start: line })
  }

  // ⌘/Ctrl+L with a line selection drops the same `@line:path:start-end` ref the
  // gutter drag produces — so the keyboard path mirrors dragging the lines into
  // the composer. Capture-phase + stopPropagation so it beats the terminal's
  // global ⌘L handler (which would otherwise grab the native text selection).
  useEffect(() => {
    if (!selection || !filePath) {
      return
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (!isComposerChord(event)) {
        return
      }

      const lineEnd = selection.end > selection.start ? selection.end : undefined
      const ref = droppedFileInlineRef({ line: selection.start, lineEnd, path: filePath }, $currentCwd.get())

      if (!ref) {
        return
      }

      event.preventDefault()
      event.stopPropagation()
      // Insert into and focus the SAME composer — 'active' — so a tile that owns
      // focus keeps it instead of the ref landing in a tile but main stealing focus.
      requestComposerInsertRefs([ref])
      requestComposerFocus('active')
    }

    window.addEventListener('keydown', onKeyDown, { capture: true })

    return () => window.removeEventListener('keydown', onKeyDown, { capture: true })
  }, [filePath, selection])

  const renderGutterCell = (line: number) => {
    const selected = inSelection(line)

    return (
      <div
        className={cn(
          'h-5 w-9 pr-2 leading-5 tabular-nums transition-colors',
          filePath && 'cursor-pointer',
          // A line-selection highlight, not a status: stays off the ds- status roles.
          selected
            ? 'bg-amber-200/45 text-amber-900 dark:bg-amber-300/20 dark:text-amber-100'
            : filePath && 'hover:text-foreground'
        )}
        draggable={Boolean(filePath)}
        key={line}
        onClick={event => handleLineClick(event, line)}
        onDragStart={event => handleDragStart(event, line)}
        title={filePath ? t.preview.sourceLineTitle : undefined}
      >
        {line}
      </div>
    )
  }

  const Body = wrapsLongLines(language) ? WrappedSource : ScrollingSource

  return <Body language={language} renderGutterCell={renderGutterCell} text={text} theme={SHIKI_THEME} />
}

/** Code: every row is one fixed-height line, scrolled sideways when long. */
function ScrollingSource({ language, renderGutterCell, text, theme }: SourceBodyProps) {
  const { ref: selectAllRef, ...selectAllProps } = usePreviewSelectAll(text)
  const chunks = useMemo(() => chunkTextLines(text, SOURCE_CHUNK_LINES), [text])
  const lastChunk = chunks.at(-1)
  const totalLines = lastChunk ? lastChunk.start + lastChunk.lines.length : 0
  const findRows = useMemo(() => chunks.flatMap(chunk => chunk.lines), [chunks])

  const { afterRows, beforeRows, endChunk, onScroll, scrollerRef, startChunk } = useFixedRowWindow({
    findRows,
    overscanRows: SOURCE_OVERSCAN_LINES,
    rowPx: SOURCE_LINE_PX,
    rowsPerChunk: SOURCE_CHUNK_LINES,
    totalRows: totalLines
  })

  const visibleChunks = chunks.slice(startChunk, endChunk + 1)

  return (
    <div
      className="h-full overflow-auto"
      onScroll={onScroll}
      ref={node => {
        scrollerRef.current = node

        return selectAllRef(node)
      }}
      {...selectAllProps}
    >
      <div className="grid min-w-max grid-cols-[auto_minmax(0,1fr)] font-mono text-[0.7rem] leading-relaxed">
        {beforeRows > 0 && <div aria-hidden className="col-span-2" style={{ height: beforeRows * SOURCE_LINE_PX }} />}
        {visibleChunks.map(chunk => (
          <Fragment key={chunk.start}>
            <div className="select-none text-right text-muted-foreground/55">
              {chunk.lines.map((_lineText, offset) => renderGutterCell(chunk.start + offset + 1))}
            </div>
            <div
              className="preview-source-code min-w-0 [&_pre]:m-0"
              data-find-row-start={chunk.start}
              data-selectable-text="true"
            >
              <ShikiHighlighter code={chunk.text} language={language || 'text'} theme={theme} />
            </div>
          </Fragment>
        ))}
        {afterRows > 0 && <div aria-hidden className="col-span-2" style={{ height: afterRows * SOURCE_LINE_PX }} />}
      </div>
    </div>
  )
}
