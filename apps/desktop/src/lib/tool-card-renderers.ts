import type { ReactNode } from 'react'

import { registry } from '@/contrib/registry'

import {
  claimPatternMatches,
  refusedClaimPatterns,
  resolveToolMediaClaim,
  type ToolMediaClaim,
  type ToolOwnership
} from './tool-media-renderers'

/**
 * TOOL CARD RENDERERS — a plugin draws the transcript card for ITS OWN tools.
 *
 * Shaped like `transcript.toolMedia`, with the same provenance rule: a
 * contribution lists the tool names its own package registered, and a claim
 * on any other tool (another plugin's, or a core tool) is refused and
 * reported. A claimed tool renders through its contribution instead of the
 * generic tool row, inside a contribution boundary, and the run splitter
 * classifies it as a card so `display.tool_progress` cannot fold it into a
 * summary.
 */

export const TOOL_CARD_RENDERER_AREA = 'transcript.toolCards'

/** Props handed to a tool card renderer's `render`. */
export interface ToolCardRendererProps {
  /** The tool call: registry name, call id, arguments and result. */
  toolName: string
  toolCallId: string
  args: Readonly<Record<string, unknown>>
  result: unknown
  /** The chat whose transcript renders this (stored id, else runtime id), or null. */
  sessionId: null | string
  /** The generic tool row for this call: return it for anything you don't draw. */
  fallback: ReactNode
}

/** Payload of a `transcript.toolCards` contribution's `data`. */
export interface ToolCardRendererContribution {
  /** Tool names this renderer draws. A trailing `*` matches by prefix
   *  (`mcp__server__*` for an MCP server's tools); either way only tools this
   *  plugin's package registered are served, and other claims are refused with
   *  a console warning. */
  tools: readonly string[]
  /** Mounted inside a contribution boundary whose fallback is the generic row. */
  render: (props: ToolCardRendererProps) => ReactNode
}

/** The same claim shape `transcript.toolMedia` uses. */
export type ToolCardClaim = ToolMediaClaim

export interface ResolveToolCardOptions {
  owners: ReadonlyMap<string, ToolOwnership>
  /** The package a contribution's plugin belongs to (null: none, e.g. a standalone desktop plugin). */
  packageOf: (source: string | undefined) => null | string
  onRefused?: (claim: ToolCardClaim, toolName: string) => void
}

/** The first claim on `toolName` whose plugin's package owns that tool. A
 *  matching claim from any other plugin is refused (and reported). */
export const resolveToolCardClaim = resolveToolMediaClaim as <C extends ToolCardClaim>(
  claims: readonly C[],
  toolName: string,
  options: ResolveToolCardOptions
) => C | null

/** Every pattern in `claims` its plugin's package does not own — what the
 *  host warns about once the ownership list is known. */
export const refusedToolCardClaimPatterns = refusedClaimPatterns as <C extends ToolCardClaim>(
  claims: readonly C[],
  owners: ReadonlyMap<string, ToolOwnership>,
  packageOf: (source: string | undefined) => null | string
) => { claim: C; pattern: string }[]

/**
 * Whether any render-capable contribution claims `toolName`. The run splitter
 * and the DOM render budget both classify through this, so a chip stays its
 * own row even when tool progress would summarize the activity around it.
 */
export function hasToolCardClaim(toolName: string): boolean {
  return registry.getArea(TOOL_CARD_RENDERER_AREA).some(claim => {
    const data = claim.data as Partial<ToolCardRendererContribution> | undefined

    return (
      typeof data?.render === 'function' &&
      Array.isArray(data.tools) &&
      data.tools.some(pattern => typeof pattern === 'string' && claimPatternMatches(pattern, toolName))
    )
  })
}
