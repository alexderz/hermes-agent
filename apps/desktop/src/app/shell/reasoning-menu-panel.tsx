import { useStore } from '@nanostores/react'
import { useMemo } from 'react'

import { routeModelRequestForOwner, usePrimaryDraftModelScope } from '@/app/chat/primary-draft-model-scope'
import { useSessionView } from '@/app/chat/session-view'
import { DropdownMenuItem, dropdownMenuRow } from '@/components/ui/dropdown-menu'
import { useI18n } from '@/i18n'
import { catalogProviderMatches, currentModelCapabilities } from '@/lib/model-options'

import { ModelOptionsContent, resolveFastControl } from './model-edit-submenu'
import { type ModelMenuHostProps, useModelMenuController } from './use-model-menu-controller'

/**
 * The composer's reasoning menu: the same options rows the catalog shows per
 * model row (Thinking / Fast / Effort), opened directly for the ACTIVE model
 * from its own pill. Same controller as the model menu, so an edit here and an
 * edit in the catalog submenu are one code path — session write, preset,
 * optimistic store, rollback.
 */
export function ReasoningMenuPanel(props: ModelMenuHostProps) {
  const { t } = useI18n()
  const view = useSessionView()
  const primaryModelScope = usePrimaryDraftModelScope(view)
  const currentModel = useStore(view.$model)

  const effectiveRequestGateway = useMemo(
    () =>
      primaryModelScope
        ? (routeModelRequestForOwner(primaryModelScope.ownerScope, props.requestGateway) ?? props.requestGateway)
        : props.requestGateway,
    [primaryModelScope, props.requestGateway]
  )

  const effectiveProps: ModelMenuHostProps = primaryModelScope
    ? {
        ...props,
        gateway: undefined,
        onSelectModel:
          primaryModelScope.kind === 'draft' && primaryModelScope.selectDraftModel
            ? primaryModelScope.selectDraftModel
            : props.onSelectModel,
        ownerConnectionId: primaryModelScope.connectionId,
        profile: primaryModelScope.profile,
        requestGateway: effectiveRequestGateway,
        selectedOverride:
          primaryModelScope.kind === 'draft'
            ? primaryModelScope.override
              ? { model: primaryModelScope.override.model, provider: primaryModelScope.override.provider }
              : null
            : props.selectedOverride
      }
    : props

  const { controller, defaultEffort, modelOptions } = useModelMenuController(effectiveProps)
  const { model, provider } = controller.current
  const caps = currentModelCapabilities(modelOptions.data, provider, model)

  if (!model) {
    return (
      <DropdownMenuItem className={dropdownMenuRow} disabled>
        {t.shell.modelOptions.noOptions}
      </DropdownMenuItem>
    )
  }

  // The catalog's provider row is what gates fast; the live model id (which
  // may be the `-fast` sibling) decides which way the variant toggle points.
  const providerModels = modelOptions.data?.providers?.find(p => catalogProviderMatches(p, provider))?.models ?? []

  const row = { isActive: true, model, provider }

  return (
    <ModelOptionsContent
      canDisableReasoning={caps?.can_disable_reasoning ?? undefined}
      defaultEffort={defaultEffort}
      effort={controller.current.effort}
      effortWire={controller.current.effortWire}
      fastControl={resolveFastControl(
        (primaryModelScope?.kind === 'draft' ? model : currentModel) || model,
        providerModels,
        caps?.fast ?? false,
        controller.current.fast
      )}
      isActive
      model={model}
      onSelectModel={nextModel => controller.select(nextModel, provider)}
      onSetOptions={patch => controller.setOptions(patch, row)}
      provider={provider}
      reasoning={caps?.reasoning ?? true}
      serviceTier={controller.current.serviceTier}
      ultrafastSupported={caps?.ultrafast ?? false}
    />
  )
}
