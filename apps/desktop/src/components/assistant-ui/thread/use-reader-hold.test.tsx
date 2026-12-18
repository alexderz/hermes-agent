// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { expect, it } from 'vitest'

import { useReaderHold } from './use-reader-hold'

it('keeps hold.set idempotent and skips redundant state renders', () => {
  let renders = 0
  const { result } = renderHook(() => {
    renders += 1

    return useReaderHold(
      false,
      target => target,
      () => false
    )
  })

  act(() => result.current.hold.set(true))
  expect(result.current.reading).toBe(true)
  const afterHold = renders

  act(() => result.current.hold.set(true))
  expect(result.current.reading).toBe(true)
  expect(renders).toBe(afterHold)

  act(() => result.current.hold.set(false))
  expect(result.current.reading).toBe(false)
})
