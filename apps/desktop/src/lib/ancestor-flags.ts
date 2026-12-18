import { type RefObject, useCallback, useRef } from 'react'

export interface AncestorFlagEntry {
  /** Attribute added to the ancestor while active. */
  flag: string
  /** Whether this instance keeps the attribute present. */
  active: boolean
  /** Closest ancestor selector to stamp. */
  selector: string
}

/** Reference counts per element+flag shared across every mounted marker. */
const counts = new WeakMap<Element, Map<string, number>>()

/**
 * Returns a ref callback that stamps static attributes on ancestor elements
 * while the node is mounted, replacing CSS `:has()` relations with attributes
 * the components already know. Multiple markers on the same ancestor are
 * reference-counted.
 */
export function useAncestorFlags(...entries: AncestorFlagEntry[]) {
  const latest = useRef(entries)
  latest.current = entries
  const signature = entries.map(entry => `${entry.selector}\0${entry.flag}\0${entry.active ? '1' : '0'}`).join('|')

  return useCallback(
    (node: HTMLElement | null) => {
      if (!node || !signature) {
        return
      }

      const applied: { element: Element; flag: string }[] = []

      for (const entry of latest.current) {
        if (!entry.active) {
          continue
        }

        const element = node.closest(entry.selector)

        if (!element) {
          continue
        }

        let map = counts.get(element)

        if (!map) {
          map = new Map()
          counts.set(element, map)
        }

        map.set(entry.flag, (map.get(entry.flag) ?? 0) + 1)
        element.setAttribute(entry.flag, '')
        applied.push({ element, flag: entry.flag })
      }

      if (applied.length === 0) {
        return
      }

      return () => {
        for (const { element, flag } of applied) {
          const map = counts.get(element)

          if (!map) {
            continue
          }

          const remaining = (map.get(flag) ?? 1) - 1

          if (remaining <= 0) {
            map.delete(flag)

            if (map.size === 0) {
              counts.delete(element)
            }

            element.removeAttribute(flag)
          } else {
            map.set(flag, remaining)
          }
        }
      }
    },
    [signature]
  )
}

const SCAFFOLD_SLOTS = new Set(['tool-block', 'aui_thinking-disclosure', 'aui_turn-activity'])

function isScaffoldElement(element: Element | null): boolean {
  return Boolean(element && SCAFFOLD_SLOTS.has(element.getAttribute('data-slot') ?? ''))
}

/**
 * Marks the closest assistant message root when its content starts or ends with
 * a scaffolding block, replacing the adjacent-sibling `:has()` turn-rhythm rule.
 */
export function useScaffoldEdgeRef() {
  const dispose = useRef<(() => void) | null>(null)

  return useCallback((node: HTMLDivElement | null) => {
    dispose.current?.()
    dispose.current = null

    if (!node) {
      return
    }

    const root = node.closest<HTMLElement>('[data-slot="aui_assistant-message-root"]')

    if (!root) {
      return
    }

    const sync = () => {
      if (isScaffoldElement(node.firstElementChild)) {
        root.setAttribute('data-first-scaffold', '')
      } else {
        root.removeAttribute('data-first-scaffold')
      }

      if (isScaffoldElement(node.lastElementChild)) {
        root.setAttribute('data-last-scaffold', '')
      } else {
        root.removeAttribute('data-last-scaffold')
      }
    }

    sync()

    const observer = typeof MutationObserver === 'undefined' ? null : new MutationObserver(sync)

    observer?.observe(node, { childList: true })

    const cleanup = () => {
      observer?.disconnect()
      root.removeAttribute('data-first-scaffold')
      root.removeAttribute('data-last-scaffold')
    }

    dispose.current = cleanup

    return () => {
      cleanup()

      if (dispose.current === cleanup) {
        dispose.current = null
      }
    }
  }, [])
}

/** Combines a stored ref assignment with a callback ref's cleanup contract. */
export function useNodeRef<T extends HTMLElement>(
  target: RefObject<T | null>,
  onNode: (node: T | null) => (() => void) | void
) {
  return useCallback(
    (node: T | null) => {
      target.current = node
      const innerCleanup = onNode(node)

      return () => {
        innerCleanup?.()

        if (target.current === node) {
          target.current = null
        }
      }
    },
    [onNode, target]
  )
}
