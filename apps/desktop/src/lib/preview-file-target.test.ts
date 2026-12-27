import { describe, expect, it } from 'vitest'

import { classifyLocalPreviewFile, fileExtension } from './preview-file-target'

describe('classifyLocalPreviewFile', () => {
  it.each([
    ['system-flow.svg', 'svg', 'xml'],
    ['diagram.SVG', 'svg', 'xml'],
    ['canvas.html', 'html', 'html'],
    ['shot.png', 'image', '']
  ])('classifies %s as %s', (path, previewKind, language) => {
    const classified = classifyLocalPreviewFile(path)

    expect(classified.previewKind).toBe(previewKind)
    if (language) {
      expect(classified.language).toBe(language)
    }
  })

  it('keeps image classification for raster files and pdf for documents', () => {
    expect(classifyLocalPreviewFile('/work/shot.png').previewKind).toBe('image')
    expect(classifyLocalPreviewFile('/work/report.pdf').previewKind).toBe('pdf')
    expect(classifyLocalPreviewFile('/work/notes.md')).toMatchObject({ language: 'markdown', previewKind: 'text' })
    expect(fileExtension('https://example.com/a.PNG?x=1')).toBe('.png')
  })
})
