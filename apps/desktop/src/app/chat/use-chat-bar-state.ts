import type { ModelOptionsResult } from '@hermes/shared'
import { useQuery } from '@tanstack/react-query'
import type * as React from 'react'
import { useMemo } from 'react'

import type { HermesGateway } from '@/hermes'
import { quickModelOptions } from '@/lib/chat-runtime'
import { currentModelCapabilities, modelOptionsQueryKey, requestModelOptions } from '@/lib/model-options'

import type { ChatBarState } from './composer/types'

interface ChatBarStateOptions {
  activeGatewayProfile: string
  activeSessionId: null | string
  contextSuggestions: ChatBarState['tools']['suggestions']
  currentModel: string
  currentProvider: string
  gateway: HermesGateway | null
  gatewayOpen: boolean
  isolatedDraftModel?: {
    effort?: string
    fast?: boolean
    model: string
    pinned: boolean
    provider: string
    serviceTier?: string
  } | null
  modelMenuContent?: React.ReactNode
  modelOptionsOwnerConnectionId?: string
  modelOptionsProfile?: string
  reasoningMenuContent?: React.ReactNode
  requestModelOptionsForOwner?: <T>(method: string, params?: Record<string, unknown>) => Promise<T>
}

// The composer's model / tools / voice state, backed by the model-options query
// for the active session's profile.
export function useChatBarState({
  activeGatewayProfile,
  activeSessionId,
  contextSuggestions,
  currentModel,
  currentProvider,
  gateway,
  gatewayOpen,
  isolatedDraftModel,
  modelMenuContent,
  modelOptionsOwnerConnectionId,
  modelOptionsProfile,
  reasoningMenuContent,
  requestModelOptionsForOwner
}: ChatBarStateOptions): ChatBarState {
  const modelOptionsQuery = useQuery<ModelOptionsResult>({
    queryKey: modelOptionsQueryKey(
      modelOptionsProfile || activeGatewayProfile,
      activeSessionId,
      modelOptionsOwnerConnectionId
    ),
    queryFn: () =>
      requestModelOptions({
        gateway: gateway || undefined,
        profile: modelOptionsProfile || activeGatewayProfile,
        request: requestModelOptionsForOwner,
        sessionId: activeSessionId
      }),
    enabled: gatewayOpen
  })

  const effectiveModel = isolatedDraftModel
    ? isolatedDraftModel.model || modelOptionsQuery.data?.model || ''
    : currentModel

  const effectiveProvider = isolatedDraftModel
    ? isolatedDraftModel.provider || modelOptionsQuery.data?.provider || ''
    : currentProvider

  const quickModels = useMemo(
    () => quickModelOptions(modelOptionsQuery.data, effectiveProvider, effectiveModel),
    [effectiveModel, effectiveProvider, modelOptionsQuery.data]
  )

  const caps = currentModelCapabilities(modelOptionsQuery.data, effectiveProvider, effectiveModel)
  const supportsReasoning = caps?.reasoning
  const supportsFast = caps ? Boolean(caps.fast) : undefined
  const supportsUltrafast = caps ? Boolean(caps.ultrafast) : undefined

  return useMemo<ChatBarState>(
    () => ({
      model: {
        model: effectiveModel,
        provider: effectiveProvider,
        canSwitch: gatewayOpen,
        ...(isolatedDraftModel
          ? {
              isolatedDraft: true,
              isolatedDraftOptions: {
                effort: isolatedDraftModel.effort ?? '',
                fast: isolatedDraftModel.fast ?? false,
                serviceTier: isolatedDraftModel.serviceTier ?? ''
              },
              pinned: isolatedDraftModel.pinned
            }
          : {}),
        loading: !gatewayOpen || (!effectiveModel && !effectiveProvider),
        modelMenuContent,
        quickModels,
        reasoningMenuContent,
        supportsFast,
        supportsReasoning,
        supportsUltrafast
      },
      tools: {
        enabled: true,
        label: 'Add context',
        suggestions: contextSuggestions
      },
      voice: {
        enabled: true,
        active: false
      }
    }),
    [
      contextSuggestions,
      effectiveModel,
      effectiveProvider,
      gatewayOpen,
      isolatedDraftModel,
      modelMenuContent,
      quickModels,
      reasoningMenuContent,
      supportsFast,
      supportsReasoning,
      supportsUltrafast
    ]
  )
}
