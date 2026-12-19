import { renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useMCPPlugin } from "./useMCPPlugin";

const api = vi.hoisted(() => ({ request: vi.fn(), templateDraft: "" }));
vi.mock("@/api/config", () => api);
vi.mock("@/api/request", () => api);
vi.mock("@/stores/agentStore", () => ({
  useAgentStore: () => ({ selectedAgent: "default" }),
}));
vi.mock("@/plugins/usePluginLoader", () => ({}));
vi.mock("@/hooks/useAppMessage", () => ({ useAppMessage: () => ({}) }));
vi.mock("@/api/modules/plugin", () => ({}));
vi.mock("../../Settings/PluginManager/dependencyUpgrade", () => ({}));

it.each([
  ["draft", "not_installed", true],
  ["draft", "disabled", true],
  ["draft", "active", false],
  ["", "not_installed", false],
] as const)("opens %s with MCP %s", async (draft, status, install) => {
  api.templateDraft = draft;
  api.request
    .mockReset()
    .mockResolvedValueOnce({ status })
    .mockResolvedValue({ status: "active" });
  const { result } = renderHook(() => useMCPPlugin(true));
  await waitFor(() =>
    expect(result.current.state?.status).toBe(install ? "active" : status),
  );
  expect(api.request).toHaveBeenCalledTimes(install ? 2 : 1);
  if (install)
    expect(api.request).toHaveBeenLastCalledWith(
      "/mcp-plugin/install",
      expect.objectContaining({ method: "POST" }),
    );
});
