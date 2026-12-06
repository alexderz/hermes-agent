/**
 * Protected entry for one secret question. The pane never renders the value:
 * the masked input lives here only until the native `secret.capture` call
 * returns, its DOM value is cleared immediately, and the store receives only
 * the projected safe receipt. A viewer without that method shows
 * `No protected entry here` and leaves the question open.
 */

import { Badge, Button, Input, useValue } from '@hermes/plugin-sdk'
import { type FormEvent, useEffect, useRef, useState } from 'react'

import type { QuestionRow } from './api'
import { text } from './i18n'
import { $canCapture, captureSecret } from './store'

function factRows(row: QuestionRow): Array<[string, string]> {
  const facts = row.safe_receipt ?? row.secret_facts
  const rows: Array<[string, string]> = []

  if (row.secret_kind === 'secret_env') {
    const name = facts.name

    if (typeof name === 'string' && name) {
      rows.push([row.safe_receipt ? text.secret.storedAs : text.secret.name, name])
    }
  } else {
    const path = facts.path

    if (typeof path === 'string' && path) {
      rows.push([row.safe_receipt ? text.secret.storedAs : text.secret.path, path])
    }

    for (const field of ['mode', 'owner', 'group'] as const) {
      const value = facts[field]

      if (typeof value === 'string' && value) {
        rows.push([text.secret[field], value])
      }
    }
  }

  const bytes = facts.bytes ?? facts.byte_count

  if (typeof bytes === 'number' && Number.isInteger(bytes) && bytes >= 0) {
    rows.push([text.secret.bytes, String(bytes)])
  }

  if (typeof facts.warning === 'string' && facts.warning) {
    rows.push(['Warning', facts.warning])
  }

  return rows
}

function clearInputValue(ref: { current: HTMLInputElement | null }): void {
  if (ref.current) {
    ref.current.value = ''
  }
}

export function SecretPanel({ row }: { row: QuestionRow }) {
  const canCapture = useValue($canCapture)
  const [panelOpen, setPanelOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const rows = factRows(row)
  const hasReceipt = Boolean(row.safe_receipt)

  useEffect(() => {
    if (!panelOpen) {
      return
    }

    const node = inputRef.current

    return () => {
      if (node) {
        node.value = ''
      }
    }
  }, [panelOpen])

  const cancel = () => {
    clearInputValue(inputRef)
    setError(null)
    setPanelOpen(false)
  }

  const failureText = (status: 'cancelled' | 'refused' | 'unavailable', reason: string): string => {
    const safe = reason.trim()

    if (safe) {
      return safe
    }

    if (status === 'refused') {
      return text.secret.captureRefused
    }

    if (status === 'cancelled') {
      return text.secret.captureCancelled
    }

    return text.secret.captureUnavailable
  }

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()

    const value = inputRef.current?.value ?? ''

    clearInputValue(inputRef)

    if (!value.trim()) {
      setPanelOpen(false)

      return
    }

    setError(null)
    setBusy(true)

    try {
      const result = await captureSecret(row, value)

      if (result.status === 'staged') {
        setError(null)
        setPanelOpen(false)

        return
      }

      setError(failureText(result.status, result.reason ?? ''))

      if (result.status === 'unavailable') {
        setPanelOpen(false)
      }
    } catch {
      setError(text.secret.captureCancelled)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-3 rounded-md border border-(--ui-stroke-secondary) p-2" data-testid="questions-secret">
      {hasReceipt ? (
        <div className="mb-1 flex items-center gap-2 text-xs">
          <Badge size="xs" variant="success">
            {text.secret.receipt}
          </Badge>
        </div>
      ) : null}

      {rows.length > 0 ? (
        <dl className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-0.5 text-xs">
          {rows.map(([label, value]) => (
            <div className="contents" key={`${label}-${value}`}>
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="min-w-0 break-all font-mono">{value}</dd>
            </div>
          ))}
        </dl>
      ) : null}

      {error ? (
        <p className="mt-2 text-xs text-destructive" role="alert">
          {error}
        </p>
      ) : null}

      {!canCapture ? (
        <div className="mt-2 text-xs text-muted-foreground">{text.secret.noEntry}</div>
      ) : panelOpen ? (
        <form className="mt-2 grid gap-2" onSubmit={event => void submit(event)}>
          <Input
            aria-label={text.secret.value}
            autoComplete="off"
            disabled={busy}
            onChange={() => setError(null)}
            placeholder={text.secret.valuePlaceholder}
            ref={inputRef}
            type="password"
          />
          <div className="flex items-center gap-2">
            <Button disabled={busy} size="sm" type="submit">
              {text.secret.save}
            </Button>
            <Button onClick={cancel} size="sm" type="button" variant="ghost">
              {text.secret.cancel}
            </Button>
          </div>
        </form>
      ) : (
        <Button
          className="mt-2"
          onClick={() => {
            setError(null)
            setPanelOpen(true)
          }}
          size="sm"
          type="button"
          variant="secondary"
        >
          {hasReceipt ? text.secret.reenter : text.secret.enter}
        </Button>
      )}
    </div>
  )
}
