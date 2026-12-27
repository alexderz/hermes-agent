/**
 * Local-checkout GitHub blob link card: `Preview in Hermes` opens the file in
 * the preview pane through the local blob resolver (C3); `Open on GitHub` keeps
 * the ordinary external link. Links with no local match stay plain links.
 */

import { useStore } from '@nanostores/react'
import { type ComponentProps, type ReactNode, useMemo } from 'react'

import { useComposerScope, useComposerSession } from '@/app/chat/composer/scope'
import { useI18n } from '@/i18n'
import { ExternalLink } from '@/lib/external-link'
import { parseGithubBlobUrl, previewTargetFromLocalBlob, useLocalGithubBlob } from '@/lib/github-blob-links'
import { cn } from '@/lib/utils'
import { openPreview } from '@/store/preview'
import { $currentCwd } from '@/store/session'

export interface GithubBlobLinkProps extends Omit<ComponentProps<'a'>, 'children' | 'href' | 'target'> {
  children?: ReactNode
  href: string
}

const ACTION_CLASS =
  'inline-flex min-h-11 items-center justify-center gap-1 rounded-md border border-(--ui-stroke-tertiary) px-3 text-xs font-semibold transition-colors'

export function GithubBlobLink({ children, className, href, ...rest }: GithubBlobLinkProps) {
  const { t } = useI18n()
  const cwd = useStore($currentCwd)
  const composerScope = useComposerScope()
  const composerSession = useComposerSession()
  const sessionId = composerSession.storedSessionId ?? composerSession.sessionId
  const blobRef = useMemo(() => parseGithubBlobUrl(href), [href])
  const scope = useMemo(
    () => ({
      connectionId: composerScope.connectionId,
      cwd,
      profile: composerScope.profile,
      sessionId
    }),
    [composerScope.connectionId, composerScope.profile, cwd, sessionId]
  )
  const { loading, result } = useLocalGithubBlob(blobRef, scope, Boolean(blobRef))
  const target = useMemo(() => previewTargetFromLocalBlob(result), [result])

  if (!blobRef || loading || !target) {
    return (
      <ExternalLink className={cn('wrap-anywhere', className)} href={href} {...rest}>
        {children}
      </ExternalLink>
    )
  }

  const filename = blobRef.blobPath.split('/').filter(Boolean).pop() || blobRef.blobPath

  return (
    <span
      className={cn(
        'my-1 flex w-full max-w-160 flex-wrap items-center gap-2 rounded-lg border border-(--ui-stroke-tertiary) bg-card/55 px-2.5 py-2 text-sm',
        className
      )}
      data-github-blob-link=""
      data-slot="github-blob-link"
    >
      <span className="min-w-0 flex-1 truncate text-[0.78rem] font-medium text-foreground/90" title={href}>
        {filename}
      </span>
      <button
        className={cn(ACTION_CLASS, 'bg-primary text-primary-foreground hover:opacity-90')}
        data-github-blob-action="preview"
        data-preview-attachment-action=""
        onClick={() => openPreview(target)}
        type="button"
      >
        {t.preview.previewInHermes}
      </button>
      <ExternalLink
        className={cn(ACTION_CLASS, 'text-muted-foreground hover:bg-accent/55 hover:text-foreground')}
        data-github-blob-action="github"
        data-preview-attachment-action=""
        href={href}
      >
        {t.preview.openOnGithub}
      </ExternalLink>
    </span>
  )
}
