import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { PreviewDocumentFrame } from './preview-document-frame'

afterEach(() => {
  cleanup()
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  vi.unstubAllGlobals()
})

it.each([
  ['allow-scripts', true],
  ['', false],
  [undefined, true],
  ['allow-scripts allow-forms', true],
  ['allow-same-origin', false]
])('sends browser HTML only to its own isolated frame (%s)', (sandbox, scripts) => {
  document.documentElement.dataset.hermesDesktopHost = 'browser'
  vi.stubGlobal('__HERMES_BASE_PATH__', '/hermes')
  vi.stubGlobal('__HERMES_UI_SURFACE__', 'webapp')
  const { container, rerender } = render(<PreviewDocumentFrame sandbox={sandbox} srcDoc="<h1>private</h1>" />)
  const frame = container.querySelector('iframe')!
  expect(frame.getAttribute('srcdoc')).toBeNull()
  expect(frame.src).toBe(`${window.location.origin}/hermes/assets/webapp-preview.html`)
  expect(frame.getAttribute('sandbox')).toBe('allow-scripts')
  const send = vi.spyOn(frame.contentWindow!, 'postMessage')
  fireEvent.load(frame)
  expect(send).toHaveBeenLastCalledWith(
    {
      type: 'hermes-preview-document',
      html: '<h1>private</h1>',
      scripts
    },
    '*'
  )
  rerender(<PreviewDocumentFrame sandbox={sandbox} srcDoc="<h1>updated</h1>" />)
  expect(send).toHaveBeenLastCalledWith(expect.objectContaining({ html: '<h1>updated</h1>' }), '*')
})

it('replays the document on hermes-preview-shell-ready and forwards validated metrics', () => {
  globalThis.document.documentElement.dataset.hermesDesktopHost = 'browser'
  vi.stubGlobal('__HERMES_BASE_PATH__', '')
  vi.stubGlobal('__HERMES_UI_SURFACE__', 'webapp')
  const onMetrics = vi.fn()
  const { container } = render(
    <PreviewDocumentFrame onMetrics={onMetrics} sandbox="allow-scripts" srcDoc="<h1>replay</h1>" />
  )
  const frame = container.querySelector('iframe')!
  const send = vi.spyOn(frame.contentWindow!, 'postMessage')
  send.mockClear()

  window.dispatchEvent(
    new MessageEvent('message', {
      data: { type: 'hermes-preview-shell-ready' },
      origin: window.location.origin,
      source: frame.contentWindow
    })
  )
  expect(send).toHaveBeenCalledWith({ html: '<h1>replay</h1>', scripts: true, type: 'hermes-preview-document' }, '*')

  window.dispatchEvent(
    new MessageEvent('message', {
      data: {
        hasViewportMeta: false,
        maxCanvasHeight: 500,
        maxCanvasWidth: 900,
        scrollHeight: 500,
        scrollWidth: 900,
        type: 'hermes-preview-metrics',
        version: 1
      },
      origin: window.location.origin,
      source: frame.contentWindow
    })
  )
  expect(onMetrics).toHaveBeenCalledWith({
    hasViewportMeta: false,
    maxCanvasHeight: 500,
    maxCanvasWidth: 900,
    scrollHeight: 500,
    scrollWidth: 900
  })

  window.dispatchEvent(
    new MessageEvent('message', {
      data: { type: 'hermes-preview-metrics', version: 1 },
      origin: window.location.origin,
      source: frame.contentWindow
    })
  )
  expect(onMetrics).toHaveBeenCalledOnce()
})

it('accepts opaque-origin ("null") shell beats from its own frame and rejects foreign origins', () => {
  globalThis.document.documentElement.dataset.hermesDesktopHost = 'browser'
  vi.stubGlobal('__HERMES_BASE_PATH__', '')
  vi.stubGlobal('__HERMES_UI_SURFACE__', 'webapp')
  const onMetrics = vi.fn()
  const { container } = render(
    <PreviewDocumentFrame onMetrics={onMetrics} sandbox="allow-scripts" srcDoc="<h1>opaque</h1>" />
  )
  const frame = container.querySelector('iframe')!
  const send = vi.spyOn(frame.contentWindow!, 'postMessage')
  send.mockClear()

  // A sandboxed preview shell serializes its opaque origin as "null".
  window.dispatchEvent(
    new MessageEvent('message', {
      data: { type: 'hermes-preview-shell-ready' },
      origin: 'null',
      source: frame.contentWindow
    })
  )
  expect(send).toHaveBeenCalledWith({ html: '<h1>opaque</h1>', scripts: true, type: 'hermes-preview-document' }, '*')
  send.mockClear()

  window.dispatchEvent(
    new MessageEvent('message', {
      data: {
        hasViewportMeta: false,
        maxCanvasHeight: 400,
        maxCanvasWidth: 700,
        scrollHeight: 400,
        scrollWidth: 700,
        type: 'hermes-preview-metrics',
        version: 1
      },
      origin: 'null',
      source: frame.contentWindow
    })
  )
  expect(onMetrics).toHaveBeenCalledWith({
    hasViewportMeta: false,
    maxCanvasHeight: 400,
    maxCanvasWidth: 700,
    scrollHeight: 400,
    scrollWidth: 700
  })
  expect(onMetrics).toHaveBeenCalledOnce()

  // The right frame window claiming a foreign origin is still rejected.
  send.mockClear()
  onMetrics.mockClear()
  window.dispatchEvent(
    new MessageEvent('message', {
      data: { type: 'hermes-preview-shell-ready' },
      origin: 'https://evil.test',
      source: frame.contentWindow
    })
  )
  expect(send).not.toHaveBeenCalled()

  window.dispatchEvent(
    new MessageEvent('message', {
      data: {
        hasViewportMeta: false,
        maxCanvasHeight: 400,
        maxCanvasWidth: 700,
        scrollHeight: 400,
        scrollWidth: 700,
        type: 'hermes-preview-metrics',
        version: 1
      },
      origin: 'https://evil.test',
      source: frame.contentWindow
    })
  )
  expect(onMetrics).not.toHaveBeenCalled()
})

it('keeps native Desktop srcdoc and its original script permission', () => {
  const { container } = render(<PreviewDocumentFrame sandbox="" srcDoc="<h1>native</h1>" />)
  const frame = container.querySelector('iframe')!
  expect(frame.getAttribute('srcdoc')).toBe('<h1>native</h1>')
  expect(frame.getAttribute('sandbox')).toBe('')
  expect(frame.getAttribute('src')).toBeNull()
})

it.each([
  [undefined, 'allow-scripts'],
  ['ALLOW-SCRIPTS', 'allow-scripts'],
  ['allow-scripts ALLOW-SAME-ORIGIN allow-top-navigation', 'allow-scripts'],
  ['allow-same-origin', '']
])('never gives a native srcdoc frame the app origin (sandbox %s)', (sandbox, expected) => {
  const { container } = render(<PreviewDocumentFrame sandbox={sandbox} srcDoc="<h1>native</h1>" />)

  expect(container.querySelector('iframe')!.getAttribute('sandbox')).toBe(expected)
})
