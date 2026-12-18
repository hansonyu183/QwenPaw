import { it, expect, vi } from "vitest";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import { App } from "antd";
import Templates from "./Templates";
import { HubModeContext } from "@/contexts/HubModeContext";
import {
  buildMenuNamespace,
  buildRouteNamespace,
} from "@/plugins/registry/sdk";
import { useMenuItems, useRoutes } from "@/plugins/registry/hooks";

const request = vi.hoisted(() => vi.fn());
vi.mock("../../../api/modules/hubGovernance", () => ({
  governanceRequest: request,
}));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

it.each([true, false])(
  "copies policy without default or bindings (catalog loaded %s)",
  async (loaded) => {
    request.mockClear();
    const original = {
      id: "office",
      name: "Office",
      language: "en",
      prompt: "Assist staff",
      policy: {
        model_ids: ["pro"],
        default_model_id: "pro",
        token_limit: 3000000,
        capabilities: { "skill/handbook": "required" },
      },
      description: "Team",
      user_ids: ["alice"],
      is_default: true,
    };
    request.mockImplementation(async (path) => {
      if (path === "admin/models")
        return [{ name: "Pro", id: "pro", enabled: true }];
      if (path === "admin/capabilities")
        return loaded ? { items: { "skill/handbook": {} } } : undefined;
      return [original];
    });
    render(
      <App>
        <Templates members={[]} />
      </App>,
    );
    expect(
      (
        (await screen.findByRole("button", {
          name: "hub.templates.delete",
        })) as HTMLButtonElement
      ).disabled,
    ).toBe(true);
    fireEvent.click(screen.getByText("hub.templates.copy"));
    const modal = within(await screen.findByRole("dialog"));
    expect(modal.getByDisplayValue("Assist staff")).toBeTruthy();
    if (loaded) await modal.findByText("skill/handbook");
    fireEvent.click(modal.getByRole("button", { name: "OK" }));
    await waitFor(() =>
      expect(request).toHaveBeenCalledWith(
        "admin/templates",
        "POST",
        expect.objectContaining({
          name: "Office hub.templates.copy",
          prompt: "Assist staff",
        }),
      ),
    );
    const payload = request.mock.calls.find(
      ([, method]) => method === "POST",
    )![2];
    expect(payload.policy).toEqual(original.policy);
    expect(payload.id).toBeUndefined();
    expect(payload.user_ids).toBeUndefined();
    expect(payload.is_default).toBeFalsy();
  },
);

it("removes management menus and routes only in Hub workspaces", () => {
  const ids = [
    "core.agents",
    "core.models",
    "core.marketplace",
    "core.skill-pool",
    "core.files",
  ];
  const menus = buildMenuNamespace().add(
    "core",
    ids.map((id) => ({ id, label: id, route: id })),
  );
  const routes = buildRouteNamespace().add(
    "core",
    ids.map((id) => ({ id, path: "/" + id, component: () => null })),
  );
  function Navigation() {
    const items = useMenuItems("primary.settings");
    const paths = useRoutes();
    return <>{[...items, ...paths].map((item) => item.id).join(" ")}</>;
  }
  try {
    const ui = render(
      <HubModeContext.Provider value>
        <Navigation />
      </HubModeContext.Provider>,
    );
    expect(ui.container.textContent).toBe("core.files core.files");
    ui.rerender(<Navigation />);
    expect(ui.container.textContent).toContain("core.agents");
    ui.unmount();
  } finally {
    menus.dispose();
    routes.dispose();
  }
});

it("shows applied status separately from policy and retries only the failed member", async () => {
  request.mockReset();
  const path = "admin/templates/members/alice";
  let failed = true;
  request.mockImplementation(async (url, method) => {
    if (url === "admin/models")
      return [{ id: "pro", name: "Pro", enabled: true }];
    if (url === "admin/capabilities") return { items: { "skill/manual": {} } };
    if (url === path + "/retry" && method === "POST") {
      failed = false;
      return;
    }
    if (url === path)
      return {
        template_id: "office",
        exceptions: { models: { pro: false } },
        effective: { model_ids: [], capabilities: {}, token_limit: 0 },
        usage: { actual: 123 },
        runtime: "running",
        sync: failed ? "failed" : "verified",
        reason: failed ? "readback: ConnectError" : null,
      };
    return [{ id: "office", name: "Office", user_ids: ["alice"] }];
  });
  render(
    <App>
      <Templates members={[]} />
    </App>,
  );
  fireEvent.click(await screen.findByText("alice"));
  const modal = within(await screen.findByRole("dialog"));
  expect(await modal.findByText(/ConnectError/)).toBeTruthy();
  fireEvent.click(modal.getByText("common.retry"));
  expect(await modal.findByText(/hub.templates.verified/)).toBeTruthy();
  expect(request).toHaveBeenCalledWith(path + "/retry", "POST");
  fireEvent.click(modal.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      path,
      "PUT",
      expect.objectContaining({
        template_id: "office",
        models: { pro: false },
      }),
    ),
  );
});
