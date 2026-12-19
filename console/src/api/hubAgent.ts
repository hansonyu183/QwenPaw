import { addRouterBasename } from "@/utils/navigationMode";

// Freeze the route for this document. Requests still in flight while a tab
// switches workspaces must stay scoped to the old runtime.
export const HUB_AGENT_KEY = "qwenpaw-hub-agent";
export let hubAgentId: string | undefined;
export function bindHubAgent(id?: string) {
  hubAgentId = id;
  if (id) sessionStorage.setItem(HUB_AGENT_KEY, id);
  else sessionStorage.removeItem(HUB_AGENT_KEY);
}

// Hub instances each expose a native agent named "default". Use a distinct
// storage namespace without changing the native agent sent to the runtime.
export function hubStorageKey(key: string) {
  return hubAgentId ? `hub:${hubAgentId}:${key}` : key;
}

export function switchHubAgent(id: string) {
  sessionStorage.setItem(HUB_AGENT_KEY, id);
  window.location.assign(addRouterBasename(window.location.pathname, "/chat"));
}
