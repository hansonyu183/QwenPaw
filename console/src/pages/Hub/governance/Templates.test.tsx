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
import { useTemplates } from "./useTemplates";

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

function TemplateList() {
  return (
    <Templates
      members={["alice", "bob"].map((username) => ({
        username,
        user_id: username,
      }))}
      catalog={useTemplates()}
    />
  );
}

const original = {
  id: "office",
  name: "Office",
  language: "en",
  prompt: "Assist staff",
  policy: { model_ids: ["pro"], default_model_id: "pro", token_limit: 3000000 },
  description: "Team",
  user_ids: ["alice"],
  agent_count: 3,
  is_default: true,
  baseline: "initial",
};
it("searches by description, cancels native edits and copies only reusable settings", async () => {
  request.mockImplementation(async (path, method) => {
    if (path === "admin/templates/drafts")
      return { id: "draft1", baseline: "initial" };
    if (method === "DELETE") return;
    return [original];
  });
  render(
    <App>
      <TemplateList />
    </App>,
  );
  await screen.findByText("Office");
  const search = screen.getByRole("searchbox");
  fireEvent.change(search, { target: { value: "missing" } });
  expect(screen.queryByText("Office")).toBeNull();
  fireEvent.change(search, { target: { value: "team" } });
  fireEvent.click(screen.getByText("hub.templates.edit"));
  const edit = within(await screen.findByRole("dialog"));
  fireEvent.click(edit.getByText("nav.tools"));
  const frame = edit.getByTitle("nav.tools");
  const src = frame.getAttribute("src");
  expect(src).toContain("draft1");
  for (const tab of [
    "nav.skills",
    "hub.templates.prompt",
    "nav.mcp",
    "nav.channels",
  ]) {
    fireEvent.click(edit.getByRole("menuitem", { name: tab }));
    expect(frame).toBeInTheDocument();
    expect(frame).toHaveAttribute("title", tab);
    expect(frame.getAttribute("src")).toBe(src);
    expect(frame.getAttribute("data-pane")).toBe(tab.split(".").pop());
  }
  fireEvent.click(edit.getByText("Cancel"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates/drafts/draft1",
      "DELETE",
    ),
  );
  fireEvent.click(screen.getByText("hub.templates.copy"));
  const modal = within(await screen.findByRole("dialog"));
  fireEvent.click(modal.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates",
      "POST",
      expect.objectContaining({
        draft_id: "draft1",
        name: "Office hub.templates.copy",
        policy: original.policy,
        is_default: false,
      }),
    ),
  );
  const payload = request.mock.calls.find(
    ([path, m]) => path === "admin/templates" && m === "POST",
  )![2];
  expect(payload.user_ids).toBeUndefined();
  expect(payload.id).toBeUndefined();
});

it("keeps models separate from native settings", async () => {
  request
    .mockReset()
    .mockImplementation(async (path) =>
      path === "admin/models"
        ? [{ id: "pro", name: "Pro", enabled: true }]
        : [original],
    );
  render(
    <App>
      <TemplateList />
    </App>,
  );
  fireEvent.click(await screen.findByText("hub.templates.models"));
  const modal = within(await screen.findByRole("dialog"));
  expect(await modal.findByDisplayValue("3000000")).toBeTruthy();
  expect(modal.queryByDisplayValue("Office")).toBeNull();
  fireEvent.click(modal.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates/office",
      "PUT",
      expect.objectContaining({ baseline: "initial", policy: original.policy }),
    ),
  );
});

it("removes management menus and routes only in Hub workspaces", () => {
  const ids = [
    "core.agents",
    "core.models",
    "core.marketplace",
    "core.skill-pool",
    "core.skills",
    "core.channels",
    "core.mcp",
    "core.tools",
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
    expect(ui.container.textContent).toBe(
      "core.agents core.files core.agents core.files",
    );
    ui.rerender(<Navigation />);
    expect(ui.container.textContent).toContain("core.agents");
    expect(ui.container.textContent).toContain("core.channels");
    ui.unmount();
  } finally {
    menus.dispose();
    routes.dispose();
  }
});

it("grants a template to two users in one operation", async () => {
  request
    .mockReset()
    .mockResolvedValue([{ id: "sales", name: "Sales", user_ids: [] }]);
  render(
    <App>
      <TemplateList />
    </App>,
  );
  fireEvent.click(await screen.findByText("hub.templates.assign"));
  const modal = within(await screen.findByRole("dialog"));
  fireEvent.mouseDown(modal.getByRole("combobox"));
  fireEvent.click((await screen.findAllByText("alice")).pop()!);
  fireEvent.click((await screen.findAllByText("bob")).pop()!);
  fireEvent.click(modal.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith("admin/grants", "PUT", {
      template_ids: ["sales"],
      user_ids: ["alice", "bob"],
    }),
  );
});
