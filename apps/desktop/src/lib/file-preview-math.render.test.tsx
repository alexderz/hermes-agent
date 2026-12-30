import { cleanup, render, waitFor } from '@testing-library/react'
import { Streamdown } from 'streamdown'
import { afterEach, describe, expect, it } from 'vitest'

import { createMemoizedMathPlugin } from '@/lib/katex-memo'
import { normalizeFilePreviewMath, preprocessMarkdown } from '@/lib/markdown-preprocess'

// This is the exact pipeline the file preview runs: normalizeFilePreviewMath
// → Streamdown with the memoized math plugin. Rendering here (jsdom) proves the
// wiring produces KaTeX output, not raw `$..$` source text.
describe('file-preview math rendering', () => {
  const mathPlugin = createMemoizedMathPlugin({ singleDollarTextMath: true })

  afterEach(cleanup)

  it('renders inline $..$ math as KaTeX', async () => {
    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {normalizeFilePreviewMath('The formula $x^2 + y^2$ here.')}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex')).not.toBeNull()
    })
    expect(container.textContent).not.toContain('$x^2')
  })

  it('renders $$..$$ display math as KaTeX', async () => {
    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {normalizeFilePreviewMath('Block:\n\n$$E = mc^2$$')}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex-display') || container.querySelector('.katex')).not.toBeNull()
    })
  })

  it('renders delimited math as KaTeX', async () => {
    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {normalizeFilePreviewMath('A fraction \\(\\frac{a}{b}\\) inline.')}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex')).not.toBeNull()
    })
    expect(container.querySelector('.katex-mathml, .katex-html')).not.toBeNull()
  })

  it('leaves a literal code-fence $ alone as code, not math', async () => {
    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {normalizeFilePreviewMath('```bash\necho $HOME\n```')}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex')).toBeNull()
    })
    expect(container.querySelector('code')?.textContent).toContain('$HOME')
  })

  // #103546: the exact chat-pipeline shape (preprocessMarkdown → Streamdown
  // with the memoized single-dollar math plugin, as markdown-text.tsx wires
  // it). Before the CJK escape, micromark paired the two bare `$` signs and
  // the whole sentence rendered through KaTeX — per-character math-italic
  // copy-out, CJK in a serif fallback at 1.21em. After, it renders as prose
  // and the source text is recoverable from the DOM.
  it('does not typeset a bare dollar pair spanning CJK prose as KaTeX (#103546)', async () => {
    const source =
      '...的经典嫌疑是 **$connection 被别的写者整包覆盖**（丢了 `isFullscreen` 字段）...搜 `$connection` 的所有写者：'

    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {preprocessMarkdown(source)}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex')).toBeNull()
    })
    expect(container.textContent).toContain('$connection 被别的写者整包覆盖')
  })

  it('renders chat inline code ticker and price amounts verbatim with no backslashes', async () => {
    const source = 'Price `AGENT-TSLA +$487.00` and `$358` beside $5 and $10.'
    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {preprocessMarkdown(source)}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex')).toBeNull()
    })
    const codeTexts = Array.from(container.querySelectorAll('code'), code => code.textContent)
    expect(codeTexts).toContain('AGENT-TSLA +$487.00')
    expect(codeTexts).toContain('$358')
    expect(container.textContent).not.toContain('\\')
    expect(container.textContent).toContain('beside $5 and $10.')
  })

  it('renders file-preview inline code dollar amounts verbatim with no backslashes', async () => {
    const source = 'Run `AGENT-TSLA +$487.00` and `echo $HOME` now.'
    const { container } = render(
      <Streamdown mode="static" plugins={{ math: mathPlugin }}>
        {normalizeFilePreviewMath(source)}
      </Streamdown>
    )

    await waitFor(() => {
      expect(container.querySelector('.katex')).toBeNull()
    })
    const codeTexts = Array.from(container.querySelectorAll('code'), code => code.textContent)
    expect(codeTexts).toContain('AGENT-TSLA +$487.00')
    expect(codeTexts).toContain('echo $HOME')
    expect(container.textContent).not.toContain('\\')
  })
})
