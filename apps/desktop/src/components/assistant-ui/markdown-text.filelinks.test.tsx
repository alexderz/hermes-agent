import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $previewTabs } from '@/store/preview'

import { MarkdownTextContent, MessageTextContent } from './markdown-text'

const previousDesktop = window.hermesDesktop

// Regression for #82140 and inline prose flow: a plain filesystem href in
// assistant markdown (`[report](/home/user/report.md)`) must route through the
// preview pipeline as a compact inline link inside prose — never a dead <a>
// and never a full-width block card breaking sentences mid-line. Media-extension
// paths keep their inline player instead.
describe('MarkdownLink filesystem hrefs', () => {
  beforeEach(() => {
    $previewTabs.set([])
  })

  afterEach(() => {
    cleanup()
    $previewTabs.set([])
    window.hermesDesktop = previousDesktop
  })

  it('routes an absolute file path link as an inline link preserving the authored label inside the paragraph', async () => {
    const { container } = render(
      <MarkdownTextContent isRunning={false} text="Wrote it: [report](/home/user/report.md)." />
    )

    const button = await screen.findByRole('button', { name: 'report' })
    expect(button.getAttribute('data-inline-file-link')).toBe('')
    expect(button.getAttribute('title')).toBe('/home/user/report.md')
    expect(button.closest('p')?.textContent).toBe('Wrote it: report.')
    expect(button.closest('p')?.querySelector('div')).toBeNull()
    expect(container.querySelector('[data-preview-attachment]')).toBeNull()
    expect(document.querySelector('a[href="/home/user/report.md"]')).toBeNull()
  })

  it('keeps multiple inline file links and punctuation flowing inside one paragraph with zero mount-time IPC', async () => {
    const normalizePreviewTarget = vi.fn(async (target: string) => ({
      kind: 'file' as const,
      label: target.split('/').pop() || target,
      path: target,
      previewKind: 'text' as const,
      source: target,
      url: `file://${target}`
    }))
    window.hermesDesktop = { ...previousDesktop, normalizePreviewTarget } as never

    const { container } = render(
      <MarkdownTextContent
        isRunning={false}
        text="Shared pipeline specified in [SCHEMA_V3_LIVE.md](/srv/docs/SCHEMA_V3_LIVE.md) and [ORACLE_DESIGN.md](/srv/docs/ORACLE_DESIGN.md)."
      />
    )

    const schemaLink = await screen.findByRole('button', { name: 'SCHEMA_V3_LIVE.md' })
    const oracleLink = screen.getByRole('button', { name: 'ORACLE_DESIGN.md' })
    const paragraph = container.querySelector('p')

    expect(paragraph?.contains(schemaLink)).toBe(true)
    expect(paragraph?.contains(oracleLink)).toBe(true)
    expect(paragraph?.textContent).toBe('Shared pipeline specified in SCHEMA_V3_LIVE.md and ORACLE_DESIGN.md.')
    expect(paragraph?.querySelector('div')).toBeNull()
    expect(normalizePreviewTarget).not.toHaveBeenCalled()

    await act(async () => {
      fireEvent.click(schemaLink)
    })

    await waitFor(() => {
      expect($previewTabs.get().some(tab => tab.target.path === '/srv/docs/SCHEMA_V3_LIVE.md')).toBe(true)
    })
  })

  it('routes file:// and ~/ links inline and shortens raw-path labels to the filename', async () => {
    render(
      <MarkdownTextContent
        isRunning={false}
        text={'See [notes](file:///srv/data/notes.txt), [todo](~/todo.md), and [/srv/raw/spec.md](/srv/raw/spec.md).'}
      />
    )

    const notes = await screen.findByRole('button', { name: 'notes' })
    const todo = screen.getByRole('button', { name: 'todo' })
    const spec = screen.getByRole('button', { name: 'spec.md' })

    expect(notes.getAttribute('title')).toBe('file:///srv/data/notes.txt')
    expect(todo.getAttribute('title')).toBe('~/todo.md')
    expect(spec.getAttribute('title')).toBe('/srv/raw/spec.md')
  })

  it('routes angle-bracket file links whose path contains spaces', async () => {
    // CommonMark requires `<...>` destinations for paths with spaces; the
    // old FILE_LINK_RE charset `[^\)\s]*` couldn't match them, so the link
    // fell through to harden and rendered as "label [blocked]".
    render(<MarkdownTextContent isRunning={false} text={'See [notes](<~/My Notes/todo with spaces.md>)'} />)

    const notes = await screen.findByRole('button', { name: 'notes' })
    expect(notes.getAttribute('data-inline-file-link')).toBe('')
    expect(notes.getAttribute('title')).toBe('~/My Notes/todo with spaces.md')
    expect(screen.queryByText(/blocked/)).toBeNull()
  })

  it('routes percent-encoded file links through the same inline preview pipeline', async () => {
    render(<MarkdownTextContent isRunning={false} text={'See [notes](~/My%20Notes/todo%20with%20spaces.md)'} />)

    const notes = await screen.findByRole('button', { name: 'notes' })
    expect(notes.getAttribute('data-inline-file-link')).toBe('')
    expect(notes.getAttribute('title')).toBe('~/My%20Notes/todo%20with%20spaces.md')
  })

  it('renders a media player for a media-extension path link', async () => {
    const { container } = render(<MarkdownTextContent isRunning={false} text="[clip](/tmp/demo.mp4)" />)

    await waitFor(() => expect(container.querySelector('video')).not.toBeNull())
    expect(container.querySelector('a[href="/tmp/demo.mp4"]')).toBeNull()
  })

  it('routes workspace-relative links inline and leaves anchors/bare domains alone', async () => {
    render(
      <MarkdownTextContent
        isRunning={false}
        relativeFileLinks
        text={'[frag](#section-2) and [rel](docs/guide.md) and [site](https://example.com) and [domain](example.com)'}
      />
    )

    // Workspace-relative links with `/` or a known extension render as inline
    // file links; fragment anchors and web links stay anchors; bare domains drop [blocked].
    const rel = await screen.findByRole('button', { name: 'rel' })
    expect(rel.getAttribute('data-inline-file-link')).toBe('')
    expect(rel.getAttribute('title')).toBe('docs/guide.md')
    expect(document.querySelector('a[href="#section-2"]')).not.toBeNull()
    const external = [...globalThis.document.querySelectorAll('a')].filter(anchor => anchor.textContent !== 'rel')
    expect(external.some(anchor => (anchor.getAttribute('href') ?? '').includes('example.com'))).toBe(true)
    expect(external.some(anchor => (anchor.getAttribute('href') ?? '').startsWith('#preview'))).toBe(false)
  })

  it('routes explicit ./ and ../ links through the inline preview link', async () => {
    render(
      <MarkdownTextContent
        isRunning={false}
        relativeFileLinks
        text={'[demo](./canvas-app.html) and [notes](../notes/plan.md)'}
      />
    )

    const demo = await screen.findByRole('button', { name: 'demo' })
    const notes = screen.getByRole('button', { name: 'notes' })

    expect(demo.getAttribute('data-inline-file-link')).toBe('')
    expect(notes.getAttribute('data-inline-file-link')).toBe('')
  })

  it.each([
    ['[guide](docs/guide.md)', 'guide'],
    ['[`main.py:42`](main.py:42)', 'main.py:42'],
    ['[`main.py:42`](~/p/main.py:42)', 'main.py:42'],
    ['[page](src/app/(auth)/page.tsx#L4 "Page")', 'page'],
    ['[up](<../My Notes/todo.md>)', 'up'],
    ['[clip](out/demo.mp4)', 'clip'],
    ['[setup](docs/guide.md#install)', 'setup']
  ])('opens %s in the preview', async (text, label) => {
    render(<MarkdownTextContent isRunning={false} relativeFileLinks text={text} />)

    const button = await screen.findByRole('button', { name: label })
    expect(button.getAttribute('data-inline-file-link')).toBe('')
  })

  it('leaves anchors and web links alone', () => {
    render(<MarkdownTextContent isRunning={false} text="[frag](#section-2) and [site](https://example.com)" />)

    expect(screen.getAllByRole('link').map(link => link.getAttribute('href'))).toEqual([
      '#section-2',
      'https://example.com/'
    ])
  })

  it('shows a refused link as its plain label', () => {
    const { container } = render(
      <MarkdownTextContent
        isRunning={false}
        text="[plans](pricing) [v2](release.v2) [web](github.com/o/r/README.md) [x](javascript:alert(1))"
      />
    )

    expect(container.textContent).toBe('plans v2 web x')
    expect(container.querySelector('a')).toBeNull()
  })

  it('keeps a relative link inert in text not written in this chat, such as a room or report', () => {
    render(<MessageTextContent text="See [guide](docs/guide.md) and [report](/home/user/report.md)" />)

    const report = screen.getByRole('button', { name: 'report' })
    expect(report.getAttribute('data-inline-file-link')).toBe('')
    expect(screen.queryByRole('button', { name: 'guide' })).toBeNull()
    expect(screen.getByText('guide')).toBeTruthy()
  })
})
