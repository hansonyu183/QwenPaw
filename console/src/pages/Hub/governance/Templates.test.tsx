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

it("copies current values without the default flag or user bindings", async () => {
  const original = {
    id: "office",
    name: "Office",
    language: "en",
    prompt: "Assist staff",
    description: "Team",
    user_ids: ["alice"],
    is_default: true,
  };
  request.mockResolvedValue([original]);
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
  expect(payload.id).toBeUndefined();
  expect(payload.user_ids).toBeUndefined();
  expect(payload.is_default).toBeFalsy();
});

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
