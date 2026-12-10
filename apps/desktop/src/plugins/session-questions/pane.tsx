/**
 * The right-sidebar Questions pane body: the open list, or one question's
 * detail in the same tab. Escape closes the detail first; with the list
 * showing, the drawer's own handler closes the pane.
 */

import { useValue } from '@hermes/plugin-sdk'
import { useEffect } from 'react'

import { QuestionDetail } from './detail'
import { QuestionList } from './list'
import { $detailId, closeDetail } from './store'

export function QuestionsPane({
  onClose,
  onOpenAll
}: {
  onClose?: () => void
  onOpenAll?: () => void
} = {}) {
  const detailId = useValue($detailId)

  useEffect(() => {
    if (!detailId) {
      return
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') {
        return
      }

      event.preventDefault()
      event.stopPropagation()
      closeDetail()
    }

    window.addEventListener('keydown', onKeyDown, true)

    return () => window.removeEventListener('keydown', onKeyDown, true)
  }, [detailId])

  return (
    <div className="h-full min-h-0 flex-1" data-testid="questions-pane">
      {detailId ? <QuestionDetail key={detailId} /> : <QuestionList onClose={onClose} onOpenAll={onOpenAll} />}
    </div>
  )
}
