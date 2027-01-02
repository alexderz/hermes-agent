import { fileUrlToNativePath, withoutLineReference } from '@hermes/shared'
import { useStore } from '@nanostores/react'
import { isValidElement, type ReactNode, useEffect, useRef, useState } from 'react'

import { useSessionView } from '@/app/chat/session-view'
import { DirectiveIcon, refAttrs } from '@/components/assistant-ui/directive-text'
import { useRevealLabel } from '@/components/chat/show-in-folder'
import { useTranscriptOrigin } from '@/hooks/use-local-file'
import { useI18n } from '@/i18n'
import { resolveAgentHostPath } from '@/lib/agent-path'
import { openExternalLink } from '@/lib/external-link'
import { Check, Download, FileText, FolderOpen } from '@/lib/icons'
import { fileBelongsHere, type FileOrigin, findLocalFile, isUserDeviceFile, settledOrigin } from '@/lib/local-file'
import { normalizeOrLocalPreviewTarget } from '@/lib/local-preview'
import { deferNetworkPreview, downloadGatewayMediaFile } from '@/lib/media'
import { previewName } from '@/lib/preview-targets'
import { cn } from '@/lib/utils'
import { notifyError } from '@/store/notifications'
import { $previewTabSources, closePreviewForSource, openPreview } from '@/store/preview'

/** What the Electron main process said about this target's LOCAL filesystem
 * state (#101683). `null` keeps the stock card — remote-backend targets keep
 * Download, and a bridge-less dev server can't classify. */
type LocalTargetState =
  /** `reached`: an agent on another machine put it here, so its gateway cannot preview or download it. */
  { path: string; reached?: boolean; type: 'directory' | 'file' } | { type: 'missing' } | null

async function classifyLocalTarget(rawTarget: string, from: FileOrigin, sessionId: string): Promise<LocalTargetState> {
  const bridge = window.hermesDesktop

  // Only files on this computer are knowable here; another machine's paths keep
  // the gateway-backed actions, unless its agent put the file here itself.
  // As with inline media, defer network shares to an explicit action.
  if (!bridge?.normalizePreviewTarget || deferNetworkPreview(rawTarget)) {
    return null
  }

  const origin = await settledOrigin(from)

  if (!fileBelongsHere(rawTarget, origin)) {
    return null
  }

  if (isUserDeviceFile(rawTarget, origin)) {
    const file = await findLocalFile(rawTarget, origin)

    return file && { path: file.path, reached: true, type: file.directory ? 'directory' : 'file' }
  }

  try {
    const resolved = await bridge.normalizePreviewTarget(rawTarget, origin.cwd || undefined, 'automatic')

    // A deferred automatic probe has no classification. Only a confirmed
    // miss should disable the explicit preview action.
    if (!resolved) {
      return null
    }

    if (resolved.previewKind === 'missing') {
      // A docker agent's container path: the gateway knows the host file behind it (#143098).
      const file = withoutLineReference(rawTarget)

      const hostPath =
        (await resolveAgentHostPath(rawTarget, { sessionId })) ??
        (file && (await resolveAgentHostPath(file, { sessionId })))

      return hostPath ? { path: hostPath, type: 'file' } : { type: 'missing' }
    }

    if (resolved.previewKind === 'directory' && resolved.path) {
      return { path: resolved.path, type: 'directory' }
    }

    if (resolved.kind === 'file' && resolved.path) {
      return { path: resolved.path, type: 'file' }
    }
  } catch {
    // An old Electron build without the normalizer keeps the stock card.
  }

  return null
}

function isWorkspaceRelativeTarget(target: string): boolean {
  const raw = target.trim()

  if (!raw || /^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.startsWith('#') || raw.startsWith('//')) {
    return false
  }

  if (raw.startsWith('/') || raw.startsWith('~') || raw.startsWith('\\\\') || /^[a-z]:[\\\\/]/i.test(raw)) {
    return false
  }

  return raw.startsWith('./') || raw.startsWith('../') || raw.includes('/') || /\.[a-z0-9]{1,8}$/i.test(raw)
}

/** The preview pane reads through the chat's gateway, which does not have a file its agent put on
 *  this computer: that one opens in its own app. */
const reachedPath = (target: LocalTargetState) => (target?.type === 'file' && target.reached ? target.path : null)

function flattenInlineText(node: ReactNode): string {
  if (node === null || node === undefined || typeof node === 'boolean') {
    return ''
  }

  if (typeof node === 'string' || typeof node === 'number') {
    return String(node)
  }

  if (Array.isArray(node)) {
    return node.map(flattenInlineText).join('')
  }

  if (isValidElement<{ children?: ReactNode }>(node)) {
    return flattenInlineText(node.props.children)
  }

  return ''
}

function matchesRawTargetPath(label: string, rawTarget: string): boolean {
  if (label === rawTarget) {
    return true
  }

  if (!/^file:\/\//i.test(rawTarget)) {
    return false
  }

  const nativePath = fileUrlToNativePath(rawTarget)
  const stripped = rawTarget.replace(/^file:\/\//i, '')

  return Boolean((nativePath && label === nativePath) || label === stripped)
}

/** Keep authored prose labels (`[the schema](/abs/SCHEMA.md)`), but shorten
 *  blank or raw-path labels (`[/abs/SCHEMA.md](/abs/SCHEMA.md)`) to the filename. */
export function resolveInlineFileLabel(children: ReactNode, target: string): ReactNode {
  const name = previewName(target)
  const trimmed = flattenInlineText(children).trim()
  const rawTarget = target.trim()

  if (!trimmed) {
    return name
  }

  if (rawTarget !== name && matchesRawTargetPath(trimmed, rawTarget)) {
    return name
  }

  return children
}

async function openNativePath(path: string, directory: boolean, revealMissing: string): Promise<void> {
  if (directory) {
    const result = await window.hermesDesktop?.openDir?.(path)

    if (!result?.ok) {
      throw new Error(result?.error || `Could not open directory: ${path}`)
    }

    return
  }

  const revealed = await window.hermesDesktop?.revealPath?.(path)

  if (revealed === false) {
    throw new Error(`${path} — ${revealMissing}`)
  }
}

function usePreviewAttachment(target: string, options: { deferClassify: boolean }) {
  const { deferClassify } = options
  const { t } = useI18n()
  // This link lives in one session's transcript; resolve it against THAT
  // session's cwd, not the primary chat's.
  const view = useSessionView()
  const origin = useTranscriptOrigin()
  const revealLabel = useRevealLabel()
  const busy = useStore(view.$busy)
  const cwd = useStore(view.$cwd)
  const storedId = useStore(view.$storedId)
  const runtimeId = useStore(view.$runtimeId)
  const sessionId = storedId || runtimeId || ''
  const openSources = useStore($previewTabSources)
  const [opening, setOpening] = useState(false)
  const [downloading, setDownloading] = useState(false)
  const [downloaded, setDownloaded] = useState(false)
  const [localTarget, setLocalTarget] = useState<LocalTargetState>(null)
  const cwdRef = useRef(cwd)
  const mountedRef = useRef(false)
  const requestTokenRef = useRef(0)
  const targetRef = useRef(target)
  const name = previewName(target)
  const isActive = openSources.includes(target)
  const relativeNeedsCwd = isWorkspaceRelativeTarget(target) && !cwd?.trim()
  const reached = reachedPath(localTarget)

  cwdRef.current = cwd
  targetRef.current = target

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- legitimate non-atom ref write (see eslint rule comment)
  useEffect(() => {
    mountedRef.current = true

    return () => {
      mountedRef.current = false
      requestTokenRef.current += 1
    }
  }, [])

  // eslint-disable-next-line hermes-desktop/no-atom-mirrored-ref -- legitimate non-atom ref write (see eslint rule comment)
  useEffect(() => {
    requestTokenRef.current += 1
    setOpening(false)
    setLocalTarget(null)
  }, [cwd, target])

  // Standalone cards classify on mount so the trailing button offers native
  // Reveal instead of Download (#101683). Inline prose links defer this IPC
  // until clicked so long transcripts never fire mount-time IPC storms.
  useEffect(() => {
    if (deferClassify) {
      return
    }

    let current = true

    void classifyLocalTarget(target, origin, sessionId).then(state => {
      if (current) {
        setLocalTarget(state)
      }
    })

    return () => {
      current = false
    }
  }, [busy, deferClassify, origin, sessionId, target])

  function isStale(requestToken: number, requestTarget: string, requestCwd: string): boolean {
    return (
      !mountedRef.current ||
      requestTokenRef.current !== requestToken ||
      targetRef.current !== requestTarget ||
      cwdRef.current !== requestCwd
    )
  }

  async function openInFileManager(path: string, directory: boolean) {
    if (opening) {
      return
    }

    setOpening(true)

    try {
      await openNativePath(path, directory, t.fileMenu.revealMissing)
    } catch (error) {
      if (mountedRef.current) {
        notifyError(error, t.preview.unavailable)
      }
    } finally {
      if (mountedRef.current) {
        setOpening(false)
      }
    }
  }

  async function handleClassifiedState(
    classified: LocalTargetState,
    requestTarget: string
  ): Promise<'handled' | 'preview'> {
    if (classified?.type === 'missing') {
      notifyError(new Error(`${requestTarget} — ${t.preview.missingTarget}`), t.preview.unavailable)

      return 'handled'
    }

    if (classified?.type === 'directory') {
      await openNativePath(classified.path, true, t.fileMenu.revealMissing)

      return 'handled'
    }

    const reachedTarget = reachedPath(classified)

    if (reachedTarget) {
      openExternalLink(reachedTarget)

      return 'handled'
    }

    return 'preview'
  }

  function tryImmediatePrimaryAction(): boolean {
    if (opening) {
      return true
    }

    if (!deferClassify && localTarget?.type === 'directory') {
      void openInFileManager(localTarget.path, true)

      return true
    }

    if (!deferClassify && reached) {
      openExternalLink(reached)

      return true
    }

    if (isActive) {
      closePreviewForSource(target)

      return true
    }

    if (relativeNeedsCwd) {
      notifyError(new Error(t.preview.relativePathNeedsCwd), t.preview.unavailable)

      return true
    }

    // The classifier already knows this path is not on this computer: report
    // instead of running a pipeline that would fabricate a broken tab.
    if (!deferClassify && localTarget?.type === 'missing') {
      notifyError(new Error(`${target} — ${t.preview.missingTarget}`), t.preview.unavailable)

      return true
    }

    return false
  }

  async function activatePrimary() {
    if (tryImmediatePrimaryAction()) {
      return
    }

    const requestToken = ++requestTokenRef.current
    const requestTarget = target
    const requestCwd = cwd

    setOpening(true)

    try {
      if (deferClassify) {
        const classified = await classifyLocalTarget(requestTarget, origin, sessionId)

        if (isStale(requestToken, requestTarget, requestCwd)) {
          return
        }

        setLocalTarget(classified)

        if ((await handleClassifiedState(classified, requestTarget)) === 'handled') {
          return
        }
      }

      const preview = await normalizeOrLocalPreviewTarget(
        requestTarget,
        requestCwd || undefined,
        { sessionId },
        { includeLocalDirectory: true }
      )

      if (isStale(requestToken, requestTarget, requestCwd)) {
        return
      }

      if (!preview) {
        throw new Error(`Could not open preview target: ${requestTarget}`)
      }

      if (preview.previewKind === 'directory' && preview.path) {
        await openNativePath(preview.path, true, t.fileMenu.revealMissing)

        return
      }

      openPreview(preview)
    } catch (error) {
      if (isStale(requestToken, requestTarget, requestCwd)) {
        return
      }

      notifyError(error, t.preview.unavailable)
    } finally {
      if (mountedRef.current && requestTokenRef.current === requestToken) {
        setOpening(false)
      }
    }
  }

  async function downloadFile() {
    if (downloading) {
      return
    }

    setDownloading(true)

    try {
      // Works in both modes: the Electron main process fetches the bytes
      // through the session's backend connection (local gateway or remote)
      // and prompts for a save location.
      const result = await downloadGatewayMediaFile(withoutLineReference(target) ?? target, sessionId ? { sessionId } : undefined)

      if (mountedRef.current && result.saved) {
        setDownloaded(true)
        setTimeout(() => mountedRef.current && setDownloaded(false), 2000)
      }
    } catch (error) {
      if (mountedRef.current) {
        notifyError(error, t.fileMenu.downloadFailed, { durationMs: 0 })
      }
    } finally {
      if (mountedRef.current) {
        setDownloading(false)
      }
    }
  }

  return {
    activatePrimary,
    downloaded,
    downloading,
    downloadFile,
    isActive,
    localTarget,
    name,
    opening,
    openInFileManager,
    reached,
    relativeNeedsCwd,
    revealLabel,
    t
  }
}

export interface InlineFileLinkProps {
  children?: ReactNode
  className?: string
  target: string
}

/** Inline preview-first file link for assistant prose: stays phrasing content
 *  inside `<p>`/`<li>`/`<blockquote>`, preserves authored labels, and opens
 *  Preview directly on click/tap with local classification deferred until click. */
export function InlineFileLink({ children, className, target }: InlineFileLinkProps) {
  const { activatePrimary, isActive, localTarget, opening, reached } = usePreviewAttachment(target, {
    deferClassify: true
  })
  const iconKind = localTarget?.type === 'directory' ? 'folder' : 'file'
  const label = resolveInlineFileLabel(children, target)
  const toggleable = localTarget?.type !== 'directory' && !reached

  // Use an inline `<span role="button">` rather than `<button>`: Chromium
  // forces `<button>` to `display: inline-block` even with `display: inline`,
  // which prevents multi-word or long filenames from wrapping across lines in
  // narrow prose paragraphs.
  return (
    <span
      {...refAttrs(iconKind, cn('wrap-anywhere cursor-pointer', className))}
      aria-disabled={opening || undefined}
      aria-pressed={toggleable ? isActive : undefined}
      data-inline-file-link=""
      data-preview-active={isActive ? 'true' : undefined}
      onClick={() => void activatePrimary()}
      onKeyDown={event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          void activatePrimary()
        }
      }}
      role="button"
      tabIndex={0}
      title={target}
    >
      <span aria-hidden="true" data-inline-file-icon="">
        <DirectiveIcon type={iconKind} />
      </span>
      {label}
    </span>
  )
}

const SECONDARY_ACTION_CLASS =
  'flex w-9 shrink-0 cursor-pointer items-center justify-center self-stretch border-s text-muted-foreground transition-colors hover:bg-accent/55 hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-50'

function StandaloneSecondaryAction({
  downloaded,
  downloading,
  isActive,
  localFilePath,
  onDownload,
  onReveal,
  opening,
  revealLabel
}: {
  downloaded: boolean
  downloading: boolean
  isActive: boolean
  localFilePath: string | null
  onDownload: () => void
  onReveal: (path: string) => void
  opening: boolean
  revealLabel: string
}) {
  const { t } = useI18n()
  const dividerClass = isActive ? 'border-primary/25' : 'border-(--ui-stroke-tertiary)/70'

  if (localFilePath) {
    // The file already exists on this machine: reveal it in the OS file
    // manager instead of offering to download it again (#101683).
    return (
      <button
        aria-label={revealLabel}
        className={cn(SECONDARY_ACTION_CLASS, dividerClass)}
        data-preview-attachment-action="secondary"
        disabled={opening}
        onClick={() => onReveal(localFilePath)}
        title={revealLabel}
        type="button"
      >
        <FolderOpen className="size-3.5" />
      </button>
    )
  }

  const label = downloaded ? t.fileMenu.downloadSaved : t.fileMenu.download

  return (
    <button
      aria-label={label}
      className={cn(SECONDARY_ACTION_CLASS, dividerClass)}
      data-preview-attachment-action="secondary"
      disabled={downloading}
      onClick={onDownload}
      title={label}
      type="button"
    >
      {downloaded ? <Check className="size-3.5 text-primary" /> : <Download className="size-3.5" />}
    </button>
  )
}

function standalonePrimaryCopy(input: {
  isActive: boolean
  isDirectory: boolean
  localTarget: LocalTargetState
  name: string
  opening: boolean
  reached: string | null
  t: ReturnType<typeof useI18n>['t']
}): { ariaLabel: string; statusCue: string | null } {
  const { isActive, isDirectory, localTarget, name, opening, reached, t } = input

  if (isDirectory) {
    return {
      ariaLabel: `${t.fileMenu.revealFileManager}: ${name}`,
      statusCue: opening ? t.preview.opening : null
    }
  }

  if (reached) {
    return {
      ariaLabel: `${t.artifactCard.open}: ${name}`,
      statusCue: null
    }
  }

  if (opening) {
    return {
      ariaLabel: `${t.preview.opening}: ${name}`,
      statusCue: t.preview.opening
    }
  }

  if (localTarget?.type === 'missing') {
    return {
      ariaLabel: `${t.preview.unavailable}: ${name}`,
      statusCue: t.preview.unavailable
    }
  }

  return {
    ariaLabel: `${isActive ? t.preview.hide : t.preview.openPreview}: ${name}`,
    statusCue: null
  }
}

export function PreviewAttachment({ target }: { target: string }) {
  const {
    activatePrimary,
    downloaded,
    downloading,
    downloadFile,
    isActive,
    localTarget,
    name,
    opening,
    openInFileManager,
    reached,
    relativeNeedsCwd,
    revealLabel,
    t
  } = usePreviewAttachment(target, { deferClassify: false })

  const isDirectory = localTarget?.type === 'directory'
  const { ariaLabel, statusCue } = standalonePrimaryCopy({
    isActive,
    isDirectory,
    localTarget,
    name,
    opening,
    reached,
    t
  })

  return (
    <div
      className={cn(
        'flex w-full max-w-160 flex-col overflow-hidden rounded-lg border text-sm transition-colors',
        isActive ? 'border-primary/45 bg-primary/10' : 'border-(--ui-stroke-tertiary) bg-card/55'
      )}
      data-preview-active={isActive ? 'true' : undefined}
      data-preview-attachment=""
    >
      <div className="flex min-w-0 items-center">
        <button
          aria-label={ariaLabel}
          aria-pressed={!isDirectory && !reached ? isActive : undefined}
          className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 px-2.5 py-1.5 text-start transition-colors hover:bg-accent/45 focus-visible:outline-2 focus-visible:outline-ring disabled:opacity-50"
          data-preview-attachment-action="primary"
          disabled={opening}
          onClick={() => void activatePrimary()}
          title={target}
          type="button"
        >
          <span
            className={cn(
              'grid size-6 shrink-0 place-items-center rounded-md',
              isActive ? 'bg-primary/15 text-primary' : 'bg-muted/55 text-muted-foreground/85'
            )}
          >
            {isDirectory ? <FolderOpen className="size-3.5" /> : <FileText className="size-3.5" />}
          </span>
          <span className="min-w-0 flex-1 truncate text-[0.78rem] font-medium text-foreground/90">{name}</span>
          {statusCue ? (
            <span className="shrink-0 text-[0.68rem] text-muted-foreground" data-preview-attachment-status="">
              {statusCue}
            </span>
          ) : null}
        </button>
        {isDirectory ? null : (
          <StandaloneSecondaryAction
            downloaded={downloaded}
            downloading={downloading}
            isActive={isActive}
            localFilePath={localTarget?.type === 'file' ? localTarget.path : null}
            onDownload={() => void downloadFile()}
            onReveal={path => void openInFileManager(path, false)}
            opening={opening}
            revealLabel={revealLabel}
          />
        )}
      </div>
      {relativeNeedsCwd ? (
        <span
          className="border-t border-(--ui-stroke-tertiary)/60 px-2.5 py-1 text-[0.65rem] text-muted-foreground"
          data-preview-relative-cwd-notice=""
        >
          {t.preview.relativePathNeedsCwd}
        </span>
      ) : null}
    </div>
  )
}
