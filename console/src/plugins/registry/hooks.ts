/**
 * registry/hooks.ts — React subscriptions for Menu / Route / Slot registries.
 *
 * All hooks use useSyncExternalStore against the shared notify bus, so any
 * registration triggers a single render pass for the affected consumers.
 */
import { HubModeContext } from "../../contexts/HubModeContext";
import { useContext, useMemo, useSyncExternalStore } from "react";
import { menuRegistry, routeRegistry, slotRegistry, subscribe } from "./store";
import type { MenuItem, MenuLocation, SlotName } from "./types";

const managedEntries = new Set([
  "core.marketplace",
  "core.import",
  "core.skill-pool",
  "core.channels",
  "core.skills",
  "core.tools",
  "core.mcp",
  "core.acp",
  "core.acp-alias",
  "core.agent-config",
  "core.models",
  "core.environments",
  "core.backups",
  "core.debug",
  "core.security",
  "core.offload-policy",
  "core.voice-transcription",
  "core.community",
]);
function useVisibleEntries<T extends { id: string; route?: string }>(
  entries: T[],
): T[] {
  const hub = useContext(HubModeContext);
  return useMemo(
    () =>
      hub
        ? entries.filter((item) => !managedEntries.has(item.route ?? item.id))
        : entries,
    [entries, hub],
  );
}

export function useMenuItems(location: MenuLocation): MenuItem[] {
  return useVisibleEntries(
    useSyncExternalStore(subscribe, () => menuRegistry.snapshot(location)),
  );
}

export function useAllMenuItems(): MenuItem[] {
  return useVisibleEntries(
    useSyncExternalStore(subscribe, () => menuRegistry.snapshot()),
  );
}

export function useRoutes(): ReturnType<typeof routeRegistry.snapshot> {
  return useVisibleEntries(
    useSyncExternalStore(subscribe, () => routeRegistry.snapshot()),
  );
}

export function useSlotEntries(name: SlotName) {
  return useSyncExternalStore(subscribe, () => slotRegistry.snapshot(name));
}
