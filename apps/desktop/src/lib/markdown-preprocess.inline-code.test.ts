import { describe, expect, it } from 'vitest'

import { normalizeFilePreviewMath, preprocessMarkdown } from '@/lib/markdown-preprocess'

type Processor = (text: string) => string

const processors: [string, Processor][] = [
  ['preprocessMarkdown', preprocessMarkdown],
  ['normalizeFilePreviewMath', normalizeFilePreviewMath]
]

describe.each(processors)('inline code spans in %s', (_name, process) => {
  it.each([
    '`AGENT-TSLA +$487.00`',
    '`AGENT-CPLX -$38.41`',
    '`+$465.25`',
    '`$358`',
    '`$384`–`$390`',
    '`R$ 12.345`',
    '`echo $HOME`',
    '`\\(x + 1\\)`',
    '`\\[x\\]`',
    '`$$E=mc^2$$`',
    '`$$a\nb$$`',
    '`价格$10`',
    '``foo $5 bar``',
    '``$358``',
    '`` `$358` ``',
    '`` `a` and `$390` ``'
  ])('keeps inline code verbatim: %s', input => {
    expect(process(input)).toBe(input)
  })

  it('keeps several ticker and price spans on one line untouched', () => {
    const input = '`AGENT-TSLA +$487.00`, `AGENT-CPLX -$38.41`, `+$465.25` and `$358`.'

    expect(process(input)).toBe(input)
  })

  it.each([
    ['$100 and $200', '\\$100 and \\$200'],
    ['R$ 12.345 … R$ 98.765', 'R\\$ 12.345 … R\\$ 98.765'],
    ['$4\\in A$', '$4\\in A$'],
    ['A formula \\(x + 1\\) inline.', 'A formula $x + 1$ inline.'],
    ['价格$10', '价格\\$10'],
    ['Paid $50 for `+$487.00` and $25', 'Paid \\$50 for `+$487.00` and \\$25'],
    ['Price $5 (`$358`) and $10', 'Price \\$5 (`$358`) and \\$10'],
    ['Price $5 (`code`)$', 'Price \\$5 (`code`)$'],
    ['Prose 价格$10 and code `价格$10`.', 'Prose 价格\\$10 and code `价格$10`.'],
    [
      'Inline \\(x + 1\\) and `\\(x + 1\\)` and `\\[a + b\\]` and `$$E=mc^2$$`.',
      'Inline $x + 1$ and `\\(x + 1\\)` and `\\[a + b\\]` and `$$E=mc^2$$`.'
    ]
  ])('escapes or normalizes prose while keeping inline code untouched: %s', (input, expected) => {
    expect(process(input)).toBe(expected)
  })

  it('keeps mixed inline math and inline code on one line intact', () => {
    const input = 'The value `$358` satisfies $x + 1 = 2$ and `$390`.'

    expect(process(input)).toBe(input)
  })

  it('does not split mid-line display math after an inline code span', () => {
    expect(process('Intro `$358` $$x = 1$$ outro')).toBe('Intro `$358` $$x = 1$$ outro')
    expect(process('Intro `$358` $$\\begin{aligned}\na &= b\n\\end{aligned}$$')).toBe(
      'Intro `$358` $$\\begin{aligned}\na &= b\n\\end{aligned}$$'
    )
  })

  it('handles an unclosed backtick while streaming without losing text', () => {
    const input = 'Price $5 and `open $10'

    expect(process(input)).toBe('Price \\$5 and `open \\$10')
  })

  it('survives input that already contains the inline-code sentinel characters', () => {
    const input = 'Keep \uE002 and \uE003, price `$358` and $5'

    expect(process(input)).toBe('Keep \uE002 and \uE003, price `$358` and \\$5')
  })

  it('treats an escaped backtick outside code as prose, not an inline code span', () => {
    const input = 'Cost \\`$5\\` here'

    expect(process(input)).toBe('Cost \\`\\$5\\` here')
  })
})

describe('visible prose rewrites abutting inline code in preprocessMarkdown', () => {
  it('keeps inline code verbatim after a session reference without leaking sentinels', () => {
    expect(preprocessMarkdown('@session:20260101_120000_abcdef`code`')).toBe(
      '[20260101…](#session/20260101_120000_abcdef)`code`'
    )
  })

  it.each(['[doc](/tmp/foo`bar`.md)', '[doc](dir/foo`bar`.md)', '![pic](/tmp/foo`bar`.png)'])(
    'does not leak sentinels into file or image links containing backticks: %s',
    input => {
      expect(preprocessMarkdown(input)).toBe(input)
    }
  )

  it('keeps inline code outside autolinked bare URLs', () => {
    expect(preprocessMarkdown('https://example.com`code`')).toBe('<https://example.com>`code`')
    expect(preprocessMarkdown('~1 and https://example.com`code`~2')).toBe('\\~1 and <https://example.com>`code`\\~2')
  })

  it('does not pair odd double backticks inside a tilde fence with a following inline span', () => {
    const input = '~~~js\nconst x = ``;\n~~~\n`` `$358` ``'

    expect(preprocessMarkdown(input)).toBe(input)
  })

  it('handles many repeated double-backtick spans in linear time', () => {
    const input = '``a`` '.repeat(10_000).trimEnd()
    const startedAt = performance.now()
    const output = preprocessMarkdown(input)

    expect(output).toBe(input)
    expect(performance.now() - startedAt).toBeLessThan(150)
  })
})
