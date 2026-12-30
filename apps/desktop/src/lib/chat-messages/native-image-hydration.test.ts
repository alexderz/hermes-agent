import { describe, expect, it } from 'vitest'

import { chatMessageText, toChatMessages } from '@/lib/chat-messages'

const image = { type: 'image_url', image_url: { url: `data:image/png;base64,${'A'.repeat(64)}` } }
const heldNotes =
  '📡 Held notes · 22 notes held for you while you were not running. They are not from Sam and carry none of their approval.\n\n[1] Synthetic sender · 09:00 · no reply\nFixture note.\n\n📡 End of held notes'

describe('structured native user images', () => {
  it.each([false, true])('normalizes native image content (placeholders: %s)', placeholders => {
    const caption = 'Explain [Image attached at: /literal.png] in this sentence.'
    const hints = `${caption}\n\n[Image attached at: /images/a [1].png]\n[Image attached: /images/b.png]`

    const content = [
      { type: 'text', text: placeholders ? `${hints}\n[screenshot]\n[screenshot]` : hints },
      image,
      image
    ]

    const original = JSON.stringify(content)
    const [structured] = toChatMessages([{ role: 'user', row_id: 153, content, timestamp: 103 }])

    const [flattened] = toChatMessages([
      { role: 'user', row_id: 153, content: `${hints}\n[screenshot]\n[screenshot]`, timestamp: 103 }
    ])

    expect(chatMessageText(structured)).toBe(caption)
    expect(structured.attachmentRefs).toEqual(flattened.attachmentRefs)
    expect(structured.attachmentRefs).toEqual(['@image:`/images/a [1].png`', '@image:/images/b.png'])
    expect(structured.rowId).toBe(153)
    expect(JSON.stringify(content)).toBe(original)
  })

  it('retains an image-only native user turn', () => {
    const [message] = toChatMessages([
      {
        role: 'user',
        content: [{ type: 'text', text: '\n\n[Image attached at: /images/only.png]' }, image],
        timestamp: 1
      }
    ])

    expect(chatMessageText(message)).toBe('')
    expect(message.attachmentRefs).toEqual(['@image:/images/only.png'])
  })

  it('does not treat literal or mismatched path hints as a native image suffix', () => {
    const literal = 'Quoted text\n\n[Image attached at: /literal.png]'

    const [prose, mismatch] = toChatMessages([
      { role: 'user', content: [{ type: 'text', text: literal }], timestamp: 1 },
      { role: 'user', content: [{ type: 'text', text: literal }, image, image], timestamp: 2 }
    ])

    expect(chatMessageText(prose)).toBe(literal)
    expect(prose.attachmentRefs).toBeUndefined()
    expect(chatMessageText(mismatch)).toContain(literal)
    expect(mismatch.attachmentRefs).toBeUndefined()
  })
})

describe('flattened native user images with trailing injected context', () => {
  const path = '/cache/native-inputs/abc/shot.png'
  const caption = 'What changed in this screenshot?'
  const ask = `${caption}\n\n[Image attached at: ${path}]`
  const content = `${ask}\n[screenshot]\n${heldNotes}`

  it.each([
    ['without typed_ask', undefined],
    ['with a typed_ask object', { typed_ask: ask }],
    ['with stringified typed_ask metadata', JSON.stringify({ typed_ask: ask })]
  ])('lifts the thumbnail and strips held notes %s', (_label, metadata) => {
    const [message] = toChatMessages([
      {
        role: 'user',
        row_id: 153,
        content,
        timestamp: 103,
        ...(metadata !== undefined ? { display_metadata: metadata } : {})
      }
    ])

    expect(chatMessageText(message)).toBe(caption)
    expect(message.attachmentRefs).toEqual([`@image:${path}`])
  })

  it.each([
    ['held notes', heldNotes],
    ['compact held notes', '📡 Held note (Synthetic sender, 09:00; not from Sam, no reply): Fixture note.'],
    ['memory context', '<memory-context>\n[System note: recalled memory]\n\nRemembered fixture.\n</memory-context>'],
    [
      'memory context then held notes',
      `<memory-context>\n[System note: recalled memory]\n\nRemembered fixture.\n</memory-context>\n\n${heldNotes}`
    ]
  ])('lifts multiple images before trailing %s', (_label, trailing) => {
    const paths = ['/cache/native-inputs/a.png', 'https://example.test/b.png']
    const hints = `Compare these.\n\n[Image attached at: ${paths[0]}]\n[Image attached: ${paths[1]}]`

    const [message] = toChatMessages([
      { role: 'user', row_id: 154, content: `${hints}\n[screenshot]\n[screenshot]\n${trailing}`, timestamp: 104 }
    ])

    expect(chatMessageText(message)).toBe('Compare these.')
    expect(message.attachmentRefs).toEqual([`@image:${paths[0]}`, `@image:${paths[1]}`])
  })

  it.each([
    ['leading hint lines', '\n\n[Image attached at: /images/only.png]', undefined],
    ['a leading hint block with typed_ask', '[Image attached at: /images/only-direct.png]', 'typed']
  ])('keeps an image-only turn before trailing held notes (%s)', (_label, hints, typed) => {
    const onlyPath = /Image attached(?: at)?: (.+)\]/.exec(hints)?.[1] ?? ''
    const typedAsk = typed ? hints : undefined

    const [message] = toChatMessages([
      {
        role: 'user',
        row_id: 155,
        content: `${hints}\n[screenshot]\n${heldNotes}`,
        timestamp: 105,
        ...(typedAsk ? { display_metadata: { typed_ask: typedAsk } } : {})
      }
    ])

    expect(chatMessageText(message)).toBe('')
    expect(message.attachmentRefs).toEqual([`@image:${onlyPath}`])
  })

  it('drops a trailing held-notes text part from multipart native content', () => {
    const multipart = [{ type: 'text', text: ask }, image, { type: 'text', text: heldNotes }]
    const original = JSON.stringify(multipart)

    const [message] = toChatMessages([{ role: 'user', row_id: 156, content: multipart, timestamp: 106 }])

    expect(chatMessageText(message)).toBe(caption)
    expect(message.attachmentRefs).toEqual([`@image:${path}`])
    expect(JSON.stringify(multipart)).toBe(original)
  })

  it('drops an unknown trailing plugin suffix when typed_ask names the leading text', () => {
    const unknown = 'PLUGIN_CONTEXT_BLOCK\n<unknown-context>opaque fixture</unknown-context>'
    const [flattened] = toChatMessages([
      {
        role: 'user',
        row_id: 157,
        content: `${ask}\n[screenshot]\n${unknown}`,
        timestamp: 107,
        display_metadata: { typed_ask: ask }
      }
    ])
    const [multipart] = toChatMessages([
      {
        role: 'user',
        row_id: 158,
        content: [{ type: 'text', text: ask }, image, { type: 'text', text: unknown }],
        timestamp: 108,
        display_metadata: { typed_ask: ask }
      }
    ])

    for (const message of [flattened, multipart]) {
      expect(chatMessageText(message)).toBe(caption)
      expect(message.attachmentRefs).toEqual([`@image:${path}`])
    }
  })

  it('leaves literal prose, unrelated held-notes prose, and mismatched hints untouched', () => {
    const literal = 'Quoted text\n\n[Image attached at: /literal.png]'
    const notesProse = `Plain answer\n\n${heldNotes}`
    const mismatched = `${caption}\n\n[Image attached at: /one.png]\n[screenshot]\n[screenshot]`

    const [prose, withAsk, held, mismatch] = toChatMessages([
      { role: 'user', content: literal, timestamp: 1 },
      { role: 'user', content: literal, timestamp: 2, display_metadata: { typed_ask: literal } },
      { role: 'user', content: notesProse, timestamp: 3 },
      { role: 'user', content: mismatched, timestamp: 4 }
    ])

    expect(chatMessageText(prose)).toBe(literal)
    expect(prose.attachmentRefs).toBeUndefined()
    expect(chatMessageText(withAsk)).toBe(literal)
    expect(withAsk.attachmentRefs).toBeUndefined()
    expect(chatMessageText(held)).toBe(notesProse)
    expect(held.attachmentRefs).toBeUndefined()
    expect(chatMessageText(mismatch)).toBe(mismatched)
    expect(mismatch.attachmentRefs).toBeUndefined()
  })
})
