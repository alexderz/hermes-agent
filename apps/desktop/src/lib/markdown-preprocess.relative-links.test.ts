import { describe, expect, it } from 'vitest'

import { isRelativePreviewLinkTarget, preprocessMarkdown } from './markdown-preprocess'

describe('isRelativePreviewLinkTarget', () => {
  it.each(['./canvas-app.html', '../notes/plan.md', 'docs/plan.md', 'README.md', 'images/logo.png', 'src/app.ts'])(
    'accepts workspace-relative path %s',
    target => {
      expect(isRelativePreviewLinkTarget(target)).toBe(true)
    }
  )

  it.each(['notes.md#section', 'docs/plan.md#part', './canvas-app.html#demo'])(
    'accepts relative link with optional fragment %s',
    target => {
      expect(isRelativePreviewLinkTarget(target)).toBe(true)
    }
  )

  it.each([
    '#section-2',
    'https://example.com/report.md',
    'mailto:someone@example.com',
    'javascript:alert(1)',
    '//cdn.example.test/app.js',
    'example.com',
    'sub.domain.org',
    'example.com/path/page',
    '/abs/path.md',
    '~/notes.md',
    'C:\\notes\\plan.md'
  ])('excludes scheme, fragment, network, bare-domain or absolute target %s', target => {
    expect(isRelativePreviewLinkTarget(target)).toBe(false)
  })
})

describe('preprocessMarkdown relative file links', () => {
  it('rewrites explicit ./ and sibling folder links to preview hrefs', () => {
    expect(preprocessMarkdown('[demo](./canvas-app.html)')).toContain('#preview/')
    expect(preprocessMarkdown('[demo](./canvas-app.html)')).toContain(encodeURIComponent('./canvas-app.html'))
    expect(preprocessMarkdown('[plan](docs/plan.md)')).toContain(encodeURIComponent('docs/plan.md'))
    expect(preprocessMarkdown('[notes](../notes/plan.md)')).toContain(encodeURIComponent('../notes/plan.md'))
  })

  it('leaves fragments, bare domains and schemes untouched', () => {
    const html = preprocessMarkdown('[frag](#section-2) [site](example.com) [web](https://example.com/x.html)')

    expect(html).toContain('[frag](#section-2)')
    expect(html).toContain('[site](example.com)')
    expect(html).toContain('https://example.com/x.html')
    expect(html).not.toContain('#preview/')
  })
})
