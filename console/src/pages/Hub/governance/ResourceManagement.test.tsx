import { expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  within,
  waitFor,
} from "@testing-library/react";
import { App } from "antd";
import ResourceManagement from "./ResourceManagement";

const request = vi.hoisted(() => vi.fn());
vi.mock("@/api/modules/hubGovernance", () => ({ governanceRequest: request }));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const erp = {
  id: "r1",
  key: "mcp/erp",
  enabled: true,
  revision: "v1",
  definition: {
    service: { transport: "streamable_http", url: "https://erp.test/mcp" },
    tools: ["read"],
    auth: "user",
  },
  templates: [{ id: "t", name: "Finance" }],
  user_count: 2,
  agent_count: 3,
  restarts: ["alice-rt"],
};

it("shows affected templates and runtimes, blocks deletion and submits the original revision", async () => {
  request.mockResolvedValue([erp]);
  render(
    <App>
      <ResourceManagement section="mcp" />
    </App>,
  );
  await screen.findByText("Finance");
  expect(screen.getByText(/alice-rt/)).toBeInTheDocument();
  expect(screen.getByText("common.delete").closest("button")).toBeDisabled();
  fireEvent.click(screen.getByText("common.edit"));
  const modal = within(await screen.findByRole("dialog"));
  fireEvent.change(modal.getByDisplayValue("https://erp.test/mcp"), {
    target: { value: "https://v2.test/mcp" },
  });
  fireEvent.click(modal.getByRole("switch"));
  fireEvent.click(modal.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith("admin/resources/r1", "PUT", {
      revision: "v1",
      enabled: false,
      definition: {
        ...erp.definition,
        service: { transport: "streamable_http", url: "https://v2.test/mcp" },
      },
    }),
  );
});

it("masks credentials and rotates only the selected user's binding", async () => {
  const { PersonalCredentials } = await import("./ResourceCredentials");
  const path = "admin/resources/r1/credentials/alice";
  request
    .mockReset()
    .mockImplementation(async (p) =>
      p.startsWith("agents?")
        ? { agents: [] }
        : p === path
        ? { revision: "c1", configured: true }
        : [erp],
    );
  render(
    <App>
      <PersonalCredentials uid="alice" username="Alice" />
    </App>,
  );
  fireEvent.click(await screen.findByText("mcp/erp"));
  const modal = within(await screen.findByRole("dialog"));
  await modal.findByText("tools.configured");
  const value = modal.getByPlaceholderText("environments.value");
  expect(value).toHaveAttribute("type", "password");
  expect(value).toHaveValue("");
  fireEvent.change(modal.getByPlaceholderText("environments.key"), {
    target: { value: "Authorization" },
  });
  fireEvent.change(value, { target: { value: "test-only" } });
  fireEvent.click(modal.getByText("environments.insertRowBelow"));
  const extra = modal.getAllByPlaceholderText("environments.value")[1];
  expect(extra).toHaveAttribute("type", "password");
  fireEvent.change(extra, { target: { value: "discarded" } });
  fireEvent.click(modal.getAllByText("environments.deleteRow")[1]);
  expect(modal.getByPlaceholderText("environments.value")).toHaveValue(
    "test-only",
  );
  fireEvent.click(modal.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(path, "PUT", {
      revision: "c1",
      values: { Authorization: "test-only" },
    }),
  );
});

it("discards an isolated import on cancel and pins upgrades to one resource", async () => {
  const draft = "admin/templates/drafts";
  const skill = { ...erp, key: "skill/handbook", definition: {} };
  request
    .mockReset()
    .mockImplementation(async (p) => (p === draft ? { id: "one" } : [skill]));
  render(
    <App>
      <ResourceManagement section="skills" />
    </App>,
  );
  fireEvent.click(screen.getByText("nav.import"));
  const modal = within(await screen.findByRole("dialog"));
  expect(await modal.findByTitle("nav.skills")).toHaveAttribute(
    "src",
    expect.stringContaining("templateDraft=one"),
  );
  fireEvent.click(modal.getByText("Cancel"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(draft + "/one", "DELETE"),
  );
  fireEvent.click(screen.getByText("hub.resources.upgrade"));
  const update = within(await screen.findByRole("dialog"));
  await update.findByTitle("nav.skills");
  fireEvent.click(update.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith("admin/resources/import", "POST", {
      draft_id: "one",
      id: "r1",
      revision: "v1",
    }),
  );
});

const provider = {
  ...erp,
  id: "p1",
  key: "plugin/mail",
  definition: { plugin_type: "channel" },
};
it.each([
  ["channels", "channel/mail", "channel"],
  ["tools", "tool/search", "tool"],
  ["mcp", "mcp/erp", "protocol"],
] as const)(
  "keeps plugin operations out of %s",
  async (section, key, plugin_type) => {
    request.mockReset().mockResolvedValue([
      { ...provider, definition: { plugin_type } },
      { ...erp, key, definition: { dependencies: ["p1"] } },
    ]);
    render(
      <App>
        <ResourceManagement section={section} />
      </App>,
    );
    await screen.findByText(key);
    expect(screen.queryByText(provider.key)).toBeNull();
    expect(screen.queryByText("nav.import")).toBeNull();
    expect(screen.queryByText("hub.resources.upgrade")).toBeNull();
    expect(!!screen.queryByText("common.delete")).toBe(section === "mcp");
  },
);

it("opens the shared plugin inventory as a native draft and publishes its changes together", async () => {
  request
    .mockReset()
    .mockImplementation(async (p) =>
      p === "admin/templates/drafts" ? { id: "pDraft" } : [provider],
    );
  render(
    <App>
      <ResourceManagement section="plugins" />
    </App>,
  );
  await screen.findByText("plugin/mail");
  expect(screen.queryByText("common.delete")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "nav.pluginManager" }));
  const modal = within(await screen.findByRole("dialog"));
  expect(await modal.findByTitle("nav.plugins")).toHaveAttribute(
    "src",
    expect.stringContaining("templateDraft=pDraft&pane=plugins"),
  );
  expect(request).toHaveBeenCalledWith("admin/templates/drafts", "POST", {
    plugins: true,
  });
  expect(modal.getByText("hub.resources.pluginDraft")).toBeInTheDocument();
  const frame = modal.getByTitle("nav.plugins") as HTMLIFrameElement;
  fireEvent.load(frame);
  fireEvent(frame.contentWindow!, new Event("qwenpaw:plugins-changed"));
  fireEvent.click(modal.getByRole("button", { name: "Close" }));
  expect(
    await screen.findByText("common.discardChangesContent"),
  ).toBeInTheDocument();
  expect(request).not.toHaveBeenCalledWith(
    "admin/templates/drafts/pDraft",
    "DELETE",
  );
  fireEvent.click(screen.getByText("common.keepEditing"));
  fireEvent.click(modal.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith("admin/resources/import", "POST", {
      draft_id: "pDraft",
    }),
  );
});

it("edits only public channel defaults and keeps channel availability separate", async () => {
  const channel = {
    ...erp,
    key: "channel/feishu",
    definition: {
      dependencies: ["p1"],
      config: { bot_prefix: "Shared", streaming_enabled: true },
    },
  };
  request.mockReset().mockResolvedValue([channel]);
  render(
    <App>
      <ResourceManagement section="channels" />
    </App>,
  );
  fireEvent.click(await screen.findByText("common.edit"));
  const edit = within(await screen.findByRole("dialog"));
  expect(edit.queryByText("channels.fieldAppSecret")).toBeNull();
  expect(edit.queryByText("channels.fieldAuthMethod")).toBeNull();
  expect(edit.getByDisplayValue("Shared")).toBeInTheDocument();
  const stream = edit.getByRole("switch", {
    name: /channels.streamingEnabled/,
  });
  expect(stream).toBeChecked();
  fireEvent.click(stream);
  fireEvent.click(edit.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith("admin/resources/r1", "PUT", {
      revision: "v1",
      enabled: true,
      definition: {
        dependencies: ["p1"],
        config: { bot_prefix: "Shared", streaming_enabled: false },
      },
    }),
  );
});

it("opens scoped plugin and Agent channel credentials for the selected user", async () => {
  const { PersonalCredentials } = await import("./ResourceCredentials");
  const page = "admin/resources/r2/admin/page?revision=v2&user_id=alice";
  request.mockReset().mockImplementation(async (p) => {
    if (p === page) return { html: "<p>test</p>" };
    if (p === "agents?user_id=alice")
      return {
        agents: [
          {
            name: "Chat",
            agent_id: "bot",
            enabled: true,
            authorized: true,
            runtime: "running",
            channels: [],
            allowed_channels: ["mattermost"],
          },
        ],
      };
    return [
      {
        id: "r2",
        key: "plugin/oit",
        revision: "v2",
        credential_page: true,
        definition: {},
      },
    ];
  });
  render(
    <App>
      <PersonalCredentials uid="alice" username="Alice" />
    </App>,
  );
  fireEvent.click(await screen.findByText("mattermost · Chat"));
  expect(await screen.findByTitle("Alice · Chat")).toHaveAttribute(
    "src",
    expect.stringContaining(
      "channelOwner=alice&channelAgent=bot&pane=channels",
    ),
  );
  fireEvent.click(screen.getByText("plugin/oit"));
  expect(await screen.findByTitle("plugin/oit")).toHaveAttribute(
    "sandbox",
    "allow-scripts",
  );
  expect(request).toHaveBeenCalledWith(page);
});
