import { useI18n } from '@/i18n'
import { cn } from '@/lib/utils'

export function DateDivider({ label }: { label: string }) {
  return (
    <div
      aria-label={label}
      className="flex h-6 items-center gap-3 text-[0.6875rem] text-(--ui-text-tertiary)"
      role="separator"
    >
      <span aria-hidden="true" className="h-px flex-1 bg-(--ui-stroke-tertiary)" />
      <span>{label}</span>
      <span aria-hidden="true" className="h-px flex-1 bg-(--ui-stroke-tertiary)" />
    </div>
  )
}

export function CompactionDivider({
  compactedMessages,
  expanded,
  onToggle,
  rowId,
  summary
}: {
  compactedMessages: number | null
  expanded: boolean
  onToggle: () => void
  rowId?: number
  summary: string
}) {
  const { t } = useI18n()

  const label = compactedMessages != null && compactedMessages > 0
    ? t.assistant.thread.contextCompactedCount(compactedMessages)
    : t.assistant.thread.contextCompacted

  return (
    <div className="py-1" data-transcript-row={rowId}>
      <button
        aria-expanded={expanded}
        className={cn(
          'flex min-h-6 w-full items-center gap-3 text-left text-[0.6875rem] text-(--ui-text-tertiary)',
          'hover:text-(--ui-text-secondary)'
        )}
        onClick={onToggle}
        type="button"
      >
        <span aria-hidden="true" className="h-px flex-1 bg-(--ui-stroke-tertiary)" />
        <span>{label}</span>
        <span aria-hidden="true" className="h-px flex-1 bg-(--ui-stroke-tertiary)" />
      </button>
      {expanded && summary ? (
        <p className="mx-auto mt-1 max-w-prose whitespace-pre-wrap px-6 text-[0.75rem] leading-5 text-(--ui-text-secondary)">
          {summary}
        </p>
      ) : null}
    </div>
  )
}
