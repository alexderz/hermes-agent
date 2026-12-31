/**
 * Local-checkout GitHub blob link: stays inline in prose with primary click/tap
 * opening Preview in Hermes directly (C3), paired with a quiet inline external
 * link icon to open on GitHub. Links with no local match stay plain links.
 */

import { useStore } from '@nanostores/react'
import { type ComponentProps, type ReactNode, useMemo } from 'react'

import { useComposerScope, useComposerSession } from '@/app/chat/composer/scope'
import { resolveInlineFileLabel } from '@/components/chat/preview-attachment'
import { useI18n } from '@/i18n'
import { ExternalLink } from '@/lib/external-link'
import { parseGithubBlobUrl, previewTargetFromLocalBlob, useLocalGithubBlob } from '@/lib/github-blob-links'
import { ArrowUpRight } from '@/lib/icons'
import { cn } from '@/lib/utils'
import { $previewTabSources, openPreview } from '@/store/preview'
import { $currentCwd } from '@/store/session'

import { DirectiveIcon, refAttrs } from './directive-text'

export interface GithubBlobLinkProps extends Omit<ComponentProps<'a'>, 'children' | 'href' | 'target'> {
  children?: ReactNode
  href: string
}

export function GithubBlobLink({ children, className, href, ...rest }: GithubBlobLinkProps) {
  const { t } = useI18n()
  const cwd = useStore($currentCwd)
  const openSources = useStore($previewTabSources)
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

  const label = resolveInlineFileLabel(children, href)
  const isActive = openSources.includes(target.source) || Boolean(target.path && openSources.includes(target.path))

  return (
    <span className={cn('inline', className)} data-github-blob-link="" data-slot="github-blob-link">
      <span
        {...refAttrs('file', 'wrap-anywhere cursor-pointer')}
        aria-pressed={isActive}
        data-github-blob-action="preview"
        data-inline-file-link=""
        data-preview-active={isActive ? 'true' : undefined}
        onClick={() => openPreview(target)}
        onKeyDown={event => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault()
            openPreview(target)
          }
        }}
        role="button"
        tabIndex={0}
        title={`${t.preview.previewInHermes}: ${target.path || blobRef.blobPath}`}
      >
        <span aria-hidden="true" data-inline-file-icon="">
          <DirectiveIcon type="file" />
        </span>
        {label}
      </span>
      <ExternalLink
        aria-label={t.preview.openOnGithub}
        data-github-blob-action="github"
        href={href}
        title={t.preview.openOnGithub}
      >
        <ArrowUpRight aria-hidden="true" />
      </ExternalLink>
    </span>
  )
}
