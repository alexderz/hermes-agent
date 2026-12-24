import { useStore } from '@nanostores/react'
import { ContextMenu as ContextMenuPrimitive } from 'radix-ui'
import * as React from 'react'
import { createPortal } from 'react-dom'

import { $widthClass } from '@/app/redesign/breakpoints'
import { Codicon } from '@/components/ui/codicon'
import { usePopoverPortalContainer } from '@/components/ui/dialog-portal-context'
import { useWindowChromeCollision } from '@/components/ui/window-chrome-collision'
import { cn } from '@/lib/utils'

import {
  DrillContext,
  drilledSubContentProps,
  DrillPaneActiveContext,
  DrillParentIdContext,
  DrillSubContext,
  MenuCloseSessionContext,
  MenuDrillBack,
  MenuDrillBody,
  type SubmenuBehavior,
  useDrillItemDisabled,
  useDrillSubSync,
  useMenuCloseSession,
  useMenuDrill,
  useRememberSubTrigger
} from './menu-drilldown'
import { useClickOnlySubmenuHover } from './use-click-only-submenu-hover'

const SubOpenContext = React.createContext<{ open: boolean; setOpen: (open: boolean) => void } | null>(null)

function ContextMenu({ onOpenChange, ...props }: React.ComponentProps<typeof ContextMenuPrimitive.Root>) {
  const [closeSession, noteClose] = useMenuCloseSession()

  return (
    <MenuCloseSessionContext.Provider value={closeSession}>
      <ContextMenuPrimitive.Root
        data-slot="context-menu"
        onOpenChange={open => {
          noteClose(open)
          onOpenChange?.(open)
        }}
        {...props}
      />
    </MenuCloseSessionContext.Provider>
  )
}

function ContextMenuPortal({ ...props }: React.ComponentProps<typeof ContextMenuPrimitive.Portal>) {
  return <ContextMenuPrimitive.Portal data-slot="context-menu-portal" {...props} />
}

/** Coordinator marker that survives Radix `asChild` Slot merges.
 * `data-slot` is overwritten when the child sets its own `data-slot`
 * (status bar footer); this attribute is not. */
export const HERMES_CONTEXT_MENU_TRIGGER_ATTR = 'data-hermes-context-menu-trigger'

function ContextMenuTrigger({ ...props }: React.ComponentProps<typeof ContextMenuPrimitive.Trigger>) {
  return (
    <ContextMenuPrimitive.Trigger data-slot="context-menu-trigger" {...props} data-hermes-context-menu-trigger="" />
  )
}

function ContextMenuGroup({ ...props }: React.ComponentProps<typeof ContextMenuPrimitive.Group>) {
  return <ContextMenuPrimitive.Group data-slot="context-menu-group" {...props} />
}

function ContextMenuContent({
  children,
  className,
  collisionPadding,
  onKeyDown,
  ref,
  style,
  submenuBehavior = 'auto',
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.Content> & {
  /** `'side'` keeps sideways submenus on a compact viewport. Default drills in place. */
  submenuBehavior?: SubmenuBehavior
}) {
  const container = usePopoverPortalContainer()
  const compact = useStore($widthClass) === 'compact'
  const drillEnabled = compact && submenuBehavior !== 'side'
  const drill = useMenuDrill(drillEnabled)
  const drilledPadding = drill.drilled ? (collisionPadding ?? 8) : (collisionPadding ?? 0)
  // A right-click near the window top must not open the menu under the window controls.
  const chrome = useWindowChromeCollision(drilledPadding, ref)

  return (
    <ContextMenuPrimitive.Portal container={container}>
      <ContextMenuPrimitive.Content
        className={cn(
          'z-50 max-h-(--radix-context-menu-content-available-height) min-w-36 origin-(--radix-context-menu-content-transform-origin) overflow-x-hidden overflow-y-auto rounded-lg border border-(--ui-stroke-secondary) bg-[color-mix(in_srgb,var(--ui-bg-elevated)_96%,transparent)] p-1 text-[length:var(--conversation-text-font-size)] text-popover-foreground shadow-md backdrop-blur-md data-[side=bottom]:slide-in-from-top-1 data-[side=left]:slide-in-from-right-1 data-[side=right]:slide-in-from-left-1 data-[side=top]:slide-in-from-bottom-1 data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95',
          drill.drilled && 'max-w-[calc(100vw-1rem)]',
          className
        )}
        collisionPadding={chrome.collisionPadding}
        data-menu-drill={drillEnabled ? (drill.drilled ? 'sub' : 'root') : undefined}
        data-slot="context-menu-content"
        onKeyDown={event => {
          onKeyDown?.(event)
          drill.onArrowLeft(event)
        }}
        ref={chrome.ref}
        style={drill.drilled ? { maxWidth: 'calc(100vw - 1rem)', width: 'max-content', ...style } : style}
        {...props}
      >
        <DrillContext.Provider value={drill.api}>
          <MenuDrillBody
            chrome={<MenuDrillBack Item={ContextMenuItem} Separator={ContextMenuSeparator} />}
            enabled={drillEnabled}
          >
            {children}
          </MenuDrillBody>
        </DrillContext.Provider>
      </ContextMenuPrimitive.Content>
    </ContextMenuPrimitive.Portal>
  )
}

function ContextMenuItem({
  className,
  disabled,
  inset,
  variant = 'default',
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.Item> & {
  inset?: boolean
  variant?: 'default' | 'destructive'
}) {
  const itemDisabled = useDrillItemDisabled(disabled)

  return (
    <ContextMenuPrimitive.Item
      className={cn(
        "relative flex cursor-default items-center gap-2 rounded-md px-2 py-1 text-xs focus-visible:outline-hidden select-none focus:bg-(--ui-control-active-background) focus:text-foreground data-[disabled]:pointer-events-none data-[disabled]:opacity-50 data-[inset]:pl-7 data-[variant=destructive]:text-destructive data-[variant=destructive]:focus:bg-destructive/10 data-[variant=destructive]:focus:text-destructive dark:data-[variant=destructive]:focus:bg-destructive/20 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-3.5 [&_svg:not([class*='text-'])]:text-(--ui-text-tertiary) data-[variant=destructive]:*:[svg]:text-destructive!",
        className
      )}
      data-inset={inset}
      data-slot="context-menu-item"
      data-variant={variant}
      disabled={itemDisabled}
      {...props}
    />
  )
}

function ContextMenuCheckboxItem({
  className,
  children,
  checked,
  disabled,
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.CheckboxItem>) {
  const itemDisabled = useDrillItemDisabled(disabled)

  return (
    <ContextMenuPrimitive.CheckboxItem
      checked={checked}
      className={cn(
        "relative flex cursor-default items-center gap-2 rounded-md px-2 py-1 text-xs focus-visible:outline-hidden select-none focus:bg-(--ui-control-active-background) focus:text-foreground data-[disabled]:pointer-events-none data-[disabled]:opacity-50 [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-3.5",
        className
      )}
      data-slot="context-menu-checkbox-item"
      disabled={itemDisabled}
      {...props}
    >
      {children}
      <ContextMenuPrimitive.ItemIndicator className="ml-auto flex items-center pl-2 text-foreground">
        <Codicon name="check" size="0.75rem" />
      </ContextMenuPrimitive.ItemIndicator>
    </ContextMenuPrimitive.CheckboxItem>
  )
}

function ContextMenuLabel({
  className,
  inset,
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.Label> & {
  inset?: boolean
}) {
  return (
    <ContextMenuPrimitive.Label
      className={cn('px-2 py-1 text-xs font-medium text-(--ui-text-tertiary) data-[inset]:pl-7', className)}
      data-inset={inset}
      data-slot="context-menu-label"
      {...props}
    />
  )
}

function ContextMenuSeparator({ className, ...props }: React.ComponentProps<typeof ContextMenuPrimitive.Separator>) {
  return (
    <ContextMenuPrimitive.Separator
      className={cn('-mx-1 my-1 h-px bg-(--ui-stroke-tertiary)', className)}
      data-slot="context-menu-separator"
      {...props}
    />
  )
}

function ContextMenuSub({
  defaultOpen = false,
  onOpenChange,
  open: openProp,
  submenuBehavior,
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.Sub> & {
  submenuBehavior?: SubmenuBehavior
}) {
  const [openState, setOpenState] = React.useState(defaultOpen)
  const open = openProp ?? openState
  const onOpenChangeRef = React.useRef(onOpenChange)
  const id = React.useId()
  const contentDrill = React.useContext(DrillContext)
  const drills = Boolean(contentDrill?.enabled) && submenuBehavior !== 'side'

  React.useEffect(() => {
    onOpenChangeRef.current = onOpenChange
  })

  const setOpen = React.useCallback(
    (next: boolean) => {
      setOpenState(current => (current === next && openProp === undefined ? current : next))

      if ((openProp ?? openState) === next) {
        return
      }

      onOpenChangeRef.current?.(next)
    },
    [openProp, openState]
  )

  useDrillSubSync(id, drills, open, setOpen)

  const drillSub = React.useMemo(() => ({ drills, id }), [drills, id])
  const sub = React.useMemo(() => ({ open, setOpen }), [open, setOpen])

  return (
    <DrillSubContext.Provider value={drillSub}>
      <SubOpenContext.Provider value={sub}>
        <ContextMenuPrimitive.Sub data-slot="context-menu-sub" onOpenChange={setOpen} open={open} {...props} />
      </SubOpenContext.Provider>
    </DrillSubContext.Provider>
  )
}

function ContextMenuSubTrigger({
  className,
  disabled,
  inset,
  children,
  onClick,
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.SubTrigger> & {
  inset?: boolean
}) {
  const drillSub = React.useContext(DrillSubContext)
  const sub = React.useContext(SubOpenContext)
  const triggerRef = useRememberSubTrigger(drillSub?.id)
  const itemDisabled = useDrillItemDisabled(disabled)
  const subOpen = sub?.open ?? false
  const setSubOpen = sub?.setOpen
  const hoverProps = useClickOnlySubmenuHover(props, {
    disabled: itemDisabled,
    drills: Boolean(drillSub?.drills),
    open: subOpen
  })

  return (
    <ContextMenuPrimitive.SubTrigger
      className={cn(
        "flex cursor-default items-center gap-2 rounded-md px-2 py-1 text-xs focus-visible:outline-hidden select-none focus:bg-(--ui-control-active-background) focus:text-foreground data-[highlighted]:bg-(--ui-control-active-background) data-[highlighted]:text-foreground data-[inset]:pl-7 data-[state=open]:bg-(--ui-control-active-background) data-[state=open]:text-foreground [&_svg]:pointer-events-none [&_svg]:shrink-0 [&_svg:not([class*='size-'])]:size-3.5 [&_svg:not([class*='text-'])]:text-(--ui-text-tertiary)",
        className
      )}
      data-inset={inset}
      data-slot="context-menu-sub-trigger"
      disabled={itemDisabled}
      {...props}
      {...hoverProps}
      onClick={event => {
        onClick?.(event)

        if (event.defaultPrevented) {
          return
        }

        if (subOpen && !drillSub?.drills && setSubOpen) {
          event.preventDefault()
          setSubOpen(false)
        }
      }}
      ref={triggerRef}
    >
      {children}
      <Codicon className="ml-auto text-(--ui-text-tertiary)" name="chevron-right" size="1rem" />
    </ContextMenuPrimitive.SubTrigger>
  )
}

function ContextMenuSubContent({
  children,
  className,
  collisionPadding = 8,
  ref,
  style,
  ...props
}: React.ComponentProps<typeof ContextMenuPrimitive.SubContent>) {
  const container = usePopoverPortalContainer()
  const chrome = useWindowChromeCollision(collisionPadding, ref)
  const drill = React.useContext(DrillContext)
  const drillSub = React.useContext(DrillSubContext)
  const inPlace = Boolean(drill?.enabled && drillSub?.drills)

  if (inPlace && drill && drillSub) {
    const active = drill.stack.at(-1)?.id === drillSub.id

    if (!drill.stack.some(frame => frame.id === drillSub.id)) {
      return null
    }

    const pane = (
      <DrillPaneActiveContext.Provider value={active}>
        <DrillParentIdContext.Provider value={drillSub.id}>
          <div
            className={cn('max-w-[calc(100vw-1rem)]', className)}
            data-slot="context-menu-sub-content"
            hidden={active ? undefined : true}
            {...drilledSubContentProps(props)}
            style={style}
          >
            {children}
          </div>
        </DrillParentIdContext.Provider>
      </DrillPaneActiveContext.Provider>
    )

    return drill.slot ? createPortal(pane, drill.slot) : pane
  }

  return (
    // Portal the submenu out of the parent Content so it escapes that Content's
    // `overflow` clip — without this a submenu opening from a scrollable /
    // overflow-hidden menu gets visually cut off at the parent's edges. Radix
    // Popper still anchors it to the SubTrigger, so portaling is safe. Mirrors
    // DropdownMenuSubContent.
    <ContextMenuPrimitive.Portal container={container}>
      <ContextMenuPrimitive.SubContent
        className={cn(
          // `max-h-80` (not the Radix available-height var, which is published
          // only on Content) so a long submenu scrolls instead of collapsing.
          'dt-portal-scrollbar max-h-80 min-w-36 origin-(--radix-context-menu-content-transform-origin) overflow-y-auto rounded-lg border border-(--ui-stroke-secondary) bg-[color-mix(in_srgb,var(--ui-bg-elevated)_96%,transparent)] p-1 text-[length:var(--conversation-text-font-size)] text-popover-foreground shadow-md backdrop-blur-md data-[side=bottom]:slide-in-from-top-1 data-[side=left]:slide-in-from-right-1 data-[side=right]:slide-in-from-left-1 data-[side=top]:slide-in-from-bottom-1 data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95',
          // Sharing the parent's container means sharing its stacking context,
          // so step above the parent's z-50.
          container ? 'z-(--z-modal-popover)' : 'z-50',
          className
        )}
        collisionPadding={chrome.collisionPadding}
        data-slot="context-menu-sub-content"
        ref={chrome.ref}
        style={{ ...(container ? { pointerEvents: 'auto' } : null), ...style }}
        {...props}
      >
        {children}
      </ContextMenuPrimitive.SubContent>
    </ContextMenuPrimitive.Portal>
  )
}

export {
  ContextMenu,
  ContextMenuCheckboxItem,
  ContextMenuContent,
  ContextMenuGroup,
  ContextMenuItem,
  ContextMenuLabel,
  ContextMenuPortal,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger
}
