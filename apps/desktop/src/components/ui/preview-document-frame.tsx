import { type IframeHTMLAttributes, type RefObject, useCallback, useEffect, useRef } from 'react'

import { type HermesPreviewMetrics, parsePreviewMetricsMessage } from '@/app/chat/right-rail/use-preview-zoom'
import { browserBootstrap, endpointUrl } from '@/lib/browser-transport'
import { isBrowserHostedDesktop } from '@/lib/platform'

import { allowedSandboxTokens, SANDBOXED_FRAME_DEFAULT_SANDBOX } from './sandboxed-frame'

interface PreviewDocumentFrameProps extends IframeHTMLAttributes<HTMLIFrameElement> {
  frameRef?: RefObject<HTMLIFrameElement | null>
  /** Forwarded validated `hermes-preview-metrics` messages from the opaque shell. */
  onMetrics?: (metrics: HermesPreviewMetrics) => void
  srcDoc: string
}

interface ShellMessage {
  type?: unknown
}

/** A served preview gets its own CSP; srcdoc would inherit the renderer's.
 *  `sandbox` goes through SandboxedFrame's allowlist, and leaving it out means the
 *  default posture: a srcdoc frame with no sandbox attribute has the app's origin.
 *  An explicit '' stays '' (no scripts). */
export function PreviewDocumentFrame({
  frameRef,
  onLoad,
  onMetrics,
  srcDoc,
  sandbox,
  ...props
}: PreviewDocumentFrameProps) {
  const localFrame = useRef<HTMLIFrameElement>(null)
  const frame = frameRef ?? localFrame
  const browser = isBrowserHostedDesktop()
  const src = browser ? endpointUrl('/assets/webapp-preview.html', browserBootstrap()?.basePath || '').href : undefined
  const posture = sandbox === undefined ? SANDBOXED_FRAME_DEFAULT_SANDBOX : allowedSandboxTokens(sandbox)
  const scripts = posture.split(' ').includes('allow-scripts')

  const send = useCallback(() => {
    if (browser) {
      frame.current?.contentWindow?.postMessage({ type: 'hermes-preview-document', html: srcDoc, scripts }, '*')
    }
  }, [browser, frame, srcDoc, scripts])

  useEffect(send, [send])

  // The shell announces its own readiness and may report layout metrics. Replay
  // the document on every readiness beat (covers the shell load race) and keep a
  // capture-phase load listener on the frame itself.
  useEffect(() => {
    if (!browser) {
      return
    }

    const element = frame.current

    const onMessage = (event: MessageEvent) => {
      const expectedOrigin = typeof window === 'undefined' ? '' : window.location.origin

      if (
        !element?.contentWindow ||
        event.source !== element.contentWindow ||
        !expectedOrigin ||
        (event.origin !== 'null' && event.origin !== expectedOrigin)
      ) {
        return
      }

      const message = (event.data ?? {}) as ShellMessage

      if (message.type === 'hermes-preview-shell-ready') {
        send()

        return
      }

      if (message.type === 'hermes-preview-metrics') {
        const parsed = parsePreviewMetricsMessage(event.data)

        if (parsed) {
          onMetrics?.(parsed)
        }
      }
    }

    const onFrameLoad = () => send()

    window.addEventListener('message', onMessage)
    element?.addEventListener('load', onFrameLoad, true)

    return () => {
      window.removeEventListener('message', onMessage)
      element?.removeEventListener('load', onFrameLoad, true)
    }
  }, [browser, frame, onMetrics, send])

  if (!browser) {
    return <iframe {...props} onLoad={onLoad} ref={frame} sandbox={posture} srcDoc={srcDoc} />
  }

  return (
    <iframe
      {...props}
      onLoad={event => {
        send()
        onLoad?.(event)
      }}
      ref={frame}
      referrerPolicy="no-referrer"
      sandbox="allow-scripts"
      src={src}
    />
  )
}
