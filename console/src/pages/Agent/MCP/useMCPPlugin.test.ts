import { renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useMCPPlugin } from "./useMCPPlugin";

const api = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("@/api/request", () => api);
vi.mock("@/stores/agentStore", () => ({
  useAgentStore: () => ({ selectedAgent: "default" }),
}));
vi.mock("@/plugins/usePluginLoader", () => ({}));
vi.mock("@/hooks/useAppMessage", () => ({ useAppMessage: () => ({}) }));
vi.mock("@/api/modules/plugin", () => ({}));
vi.mock("../../Settings/PluginManager/dependencyUpgrade", () => ({}));

it("requires explicit activation in a standalone workspace", async () => {
  api.request.mockResolvedValueOnce({ status: "not_installed" });
  const { result } = renderHook(() => useMCPPlugin(true));
  await waitFor(() =>
    expect(result.current.state?.status).toBe("not_installed"),
  );
  expect(api.request).toHaveBeenCalledTimes(1);
});
