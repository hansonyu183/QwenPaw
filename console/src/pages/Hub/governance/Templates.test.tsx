import { it, expect, vi } from "vitest";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import { App } from "antd";
import { OsWindowSizeContext } from "@/os/osWindowSizeContext";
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
const erp = {
  id: "r1",
  key: "mcp/erp",
  enabled: true,
  revision: "r2",
  definition: { tools: ["query", "write"] },
};
it("edits grants locally and copies only saved grants with their baseline", async () => {
  const grants = {
    r1: { revision: "r2", enabled: true, allowed_tools: ["query"] },
  };
  request.mockImplementation(async (path) =>
    path === "admin/resources" ? [erp] : [{ ...original, grants }],
  );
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
  fireEvent.click(edit.getByText("nav.mcp"));
  expect(await edit.findByRole("checkbox", { name: "query" })).toBeChecked();
  const write = edit.getByRole("checkbox", { name: "write" });
  expect(write).not.toBeChecked();
  fireEvent.click(write);
  fireEvent.click(edit.getByText("nav.skills"));
  fireEvent.click(edit.getByText("nav.mcp"));
  expect(edit.getByRole("checkbox", { name: "write" })).toBeChecked();
  fireEvent.click(edit.getByText("Cancel"));
  expect(request.mock.calls.every(([, method]) => !method)).toBe(true);
  fireEvent.click(screen.getByText("hub.templates.copy"));
  const modal = within(await screen.findByRole("dialog"));
  fireEvent.click(modal.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates",
      "POST",
      expect.objectContaining({
        source: "office",
        baseline: "initial",
        grants,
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

it("keeps shared channel behavior and job parameters while switching sections", async () => {
  const resources = [
    { ...erp, id: "c", key: "channel/feishu", definition: {} },
    { ...erp, id: "s", key: "skill/manual", definition: {} },
    {
      ...erp,
      id: "t",
      key: "tool/web_search",
      definition: { parameters: ["provider"] },
    },
  ];
  request
    .mockReset()
    .mockImplementation(async (p) =>
      p === "admin/resources" ? resources : [original],
    );
  render(
    <App>
      <TemplateList />
    </App>,
  );
  fireEvent.click(await screen.findByText("hub.templates.edit"));
  const edit = within(await screen.findByRole("dialog"));
  fireEvent.click(edit.getByText("nav.channels"));
  fireEvent.click(await edit.findByText("channel/feishu"));
  fireEvent.change(edit.getByPlaceholderText("@bot"), {
    target: { value: "Office:" },
  });
  fireEvent.click(
    edit.getByRole("switch", { name: /channels.streamingEnabled/ }),
  );
  expect(edit.queryByText("channels.fieldAppSecret")).toBeNull();
  fireEvent.click(edit.getByText("nav.skills"));
  fireEvent.click(edit.getByText("skill/manual"));
  fireEvent.click(edit.getByText("skills.preload"));
  fireEvent.click(edit.getByText("nav.tools"));
  fireEvent.click(edit.getByText("tool/web_search"));
  fireEvent.click(edit.getByText("tools.asyncExecution"));
  fireEvent.change(edit.getByLabelText("provider"), {
    target: { value: "tavily" },
  });
  fireEvent.click(edit.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates/office",
      "PUT",
      expect.objectContaining({
        grants: {
          c: {
            enabled: true,
            revision: "r2",
            bot_prefix: "Office:",
            streaming_enabled: true,
          },
          s: { enabled: true, revision: "r2", preload: true },
          t: {
            enabled: true,
            revision: "r2",
            async_execution: true,
            config: { provider: "tavily" },
          },
        },
      }),
    ),
  );
});

it("restores channel inheritance without copying platform settings into a grant", async () => {
  const channel = {
    ...erp,
    key: "channel/feishu",
    definition: { config: { bot_prefix: "Shared", streaming_enabled: true } },
  };
  const grants = {
    r1: {
      revision: "r2",
      enabled: true,
      bot_prefix: "Local",
      streaming_enabled: false,
    },
  };
  request
    .mockReset()
    .mockImplementation(async (path) =>
      path === "admin/resources" ? [channel] : [{ ...original, grants }],
    );
  render(
    <App>
      <TemplateList />
    </App>,
  );
  fireEvent.click(await screen.findByText("hub.templates.edit"));
  const edit = within(await screen.findByRole("dialog"));
  fireEvent.click(edit.getByText("nav.channels"));
  await edit.findByDisplayValue("Local");
  const stream = () =>
    edit.getByRole("switch", { name: /channels.streamingEnabled/ });
  expect(stream()).not.toBeChecked();
  fireEvent.click(edit.getByText("hub.environment.inherit"));
  expect(edit.getByDisplayValue("Shared")).toBeInTheDocument();
  expect(stream()).toBeChecked();
  fireEvent.change(edit.getByDisplayValue("Shared"), { target: { value: "" } });
  fireEvent.click(edit.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates/office",
      "PUT",
      expect.objectContaining({
        grants: { r1: { enabled: true, revision: "r2", bot_prefix: "" } },
      }),
    ),
  );
});

it("switches sections in the narrow template editor without losing edits", async () => {
  request.mockImplementation(async (path) =>
    path === "admin/resources" ? [erp] : [original],
  );
  render(
    <App>
      <OsWindowSizeContext.Provider value={360}>
        <TemplateList />
      </OsWindowSizeContext.Provider>
    </App>,
  );
  fireEvent.click(await screen.findByText("hub.templates.edit"));
  const edit = within(await screen.findByRole("dialog"));
  const name = edit.getByDisplayValue("Office");
  fireEvent.change(name, { target: { value: "Updated" } });
  const section = edit.getByRole("combobox", {
    name: "hub.templates.template",
  });
  fireEvent.mouseDown(section);
  fireEvent.click(await screen.findByText("nav.mcp"));
  fireEvent.click(await edit.findByRole("checkbox", { name: "mcp/erp" }));
  expect(
    await edit.findByRole("checkbox", { name: "query" }),
  ).not.toBeChecked();
  fireEvent.mouseDown(section);
  fireEvent.click(await screen.findByText("hub.templates.basic"));
  expect(edit.getByRole("textbox", { name: "hub.templates.name" })).toHaveValue(
    "Updated",
  );
});
