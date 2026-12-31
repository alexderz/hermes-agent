import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { isMarkdownDocumentPath, mediaMarkdownHref } from '@/lib/media'

import { MarkdownTextContent } from './markdown-text'

// Regression for #84951: a `.md` delivered via MEDIA has no entry in
// MEDIA_BY_EXT, so it classified as a generic 'file' and rendered as a
// download-style link. Markdown is renderable content — it must route to the
// preview rail (which renders .md with a rendered/source toggle) instead.
describe('markdown documents delivered via MEDIA', () => {
  afterEach(cleanup)

  it('classifies markdown extensions as markdown documents', () => {
    expect(isMarkdownDocumentPath('/tmp/report.md')).toBe(true)
    expect(isMarkdownDocumentPath('/tmp/notes.markdown')).toBe(true)
    expect(isMarkdownDocumentPath('C:\\Users\\a\\report.MD')).toBe(true)
    expect(isMarkdownDocumentPath('/tmp/report.md?x=1')).toBe(true)
    expect(isMarkdownDocumentPath('/tmp/archive.zip')).toBe(false)
    expect(isMarkdownDocumentPath('/tmp/clip.mp4')).toBe(false)
    expect(isMarkdownDocumentPath('/tmp/README')).toBe(false)
  })

  it('renders a MEDIA .md as a standalone preview-first attachment card, not a bare download link', async () => {
    const href = mediaMarkdownHref('/home/user/out/report.md')

    const { container } = render(<MarkdownTextContent isRunning={false} text={`[report.md](${href})`} />)

    // Standalone PreviewAttachment renders a preview-first primary button carrying
    // the filename + a compact icon-only Download button.
    const buttons = await screen.findAllByRole('button')
    expect(buttons.length).toBe(2)
    expect(container.querySelector('[data-preview-attachment]')).not.toBeNull()
    expect(screen.getByRole('button', { name: 'Open preview: report.md' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Download' })).toBeTruthy()
    expect(screen.queryByText(/^Loading /)).toBeNull()
    expect(screen.getByText('report.md')).toBeTruthy()
  })

  it('renders a MEDIA pdf as a standalone preview-first attachment card with an icon-only download action (#74564)', async () => {
    // Acceptance for the attachment-card half of #74564: the reporter saw
    // pdf artifacts as a bare "Open report.pdf" link instead of a card.
    const href = mediaMarkdownHref('/home/user/out/report.pdf')

    const { container } = render(
      <MarkdownTextContent isRunning={false} text={`Wrote the deck: [report.pdf](${href})`} />
    )

    const buttons = await screen.findAllByRole('button')
    expect(buttons.length).toBe(2)
    expect(container.querySelector('[data-preview-attachment]')).not.toBeNull()
    expect(screen.getByRole('button', { name: 'Open preview: report.pdf' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Download' })).toBeTruthy()
    expect(screen.getByText('report.pdf')).toBeTruthy()
    expect(screen.queryByText(/^Open report/)).toBeNull()
  })
})
