/** Jump a find/outline hit to its transcript row, revealing a bounded window when it is not mounted. */

type Reveal = (rowId: number, signal: AbortSignal) => Promise<string | null>

let revealRow: Reveal | null = null

export function registerTranscriptReveal(reveal: Reveal): () => void {
  revealRow = reveal

  return () => {
    if (revealRow === reveal) {
      revealRow = null
    }
  }
}

export function mountedTranscriptRow(rowId: number): HTMLElement | null {
  if (typeof document === 'undefined') {
    return null
  }

  return document.querySelector<HTMLElement>(`[data-transcript-row="${rowId}"]`)
}

function highlight(node: HTMLElement) {
  node.scrollIntoView({ block: 'center', inline: 'nearest' })
  node.dataset.findHit = 'true'
  window.setTimeout(() => {
    if (node.dataset.findHit === 'true') {
      delete node.dataset.findHit
    }
  }, 1600)
}

export async function jumpToTranscriptRow(rowId: number, signal: AbortSignal): Promise<'mounted' | 'revealed' | 'missing'> {
  const mounted = mountedTranscriptRow(rowId)

  if (mounted) {
    highlight(mounted)

    return 'mounted'
  }

  if (!revealRow) {
    return 'missing'
  }

  await revealRow(rowId, signal)

  if (signal.aborted) {
    return 'missing'
  }

  const landed = mountedTranscriptRow(rowId)

  if (!landed) {
    return 'missing'
  }

  highlight(landed)

  return 'revealed'
}
