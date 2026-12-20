const PLUGIN_CHANGE_EVENT = "qwenpaw:plugins-changed";

export function notifyPluginChange(): void {
  window.dispatchEvent(new Event(PLUGIN_CHANGE_EVENT));
}

export function subscribeToPluginChanges(
  listener: () => void,
  target: Window = window,
): () => void {
  target.addEventListener(PLUGIN_CHANGE_EVENT, listener);
  return () => target.removeEventListener(PLUGIN_CHANGE_EVENT, listener);
}
