import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "antd";
import ResourceManagement from "./ResourceManagement";
import TemplateGrants from "./TemplateGrants";
import { kinds, type ResourceSection } from "./resources";

const request = vi.hoisted(() => vi.fn());
vi.mock("@/api/modules/hubGovernance", () => ({ governanceRequest: request }));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const resource = {
  id: "r",
  key: "mcp/ledger",
  revision: "v1",
  enabled: true,
  global_enabled: false,
  definition: { tools: ["read", "write"] },
  templates: [],
  restarts: [],
  user_count: 0,
  agent_count: 0,
};

function list(section: ResourceSection) {
  render(
    <App>
      <ResourceManagement section={section} />
    </App>,
  );
}

it.each(["skills", "tools", "mcp"] as const)(
  "changes %s scope independently of the resource definition and reads back new revisions",
  async (section) => {
    const key = kinds[section] + "/ledger";
    const original = { ...resource, key, enabled: false };
    const global = {
      ...original,
      revision: "v2",
      enabled: true,
      global_enabled: true,
    };
    const restored = { ...original, revision: "v3", enabled: true };
    request
      .mockReset()
      .mockResolvedValueOnce([original])
      .mockResolvedValueOnce(global)
      .mockResolvedValueOnce([global])
      .mockResolvedValueOnce(restored)
      .mockResolvedValueOnce([restored]);
    list(section);
    const toggle = await screen.findByRole("switch", { name: new RegExp(key) });
    expect(toggle).not.toBeChecked();
    const headings = screen
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    const status = headings.indexOf("hub.table.status");
    expect(headings.slice(status + 1, status + 3)).toEqual([
      "hub.resources.global",
      "hub.resources.usage",
    ]);
    expect(screen.getByText("common.disabled")).toBeInTheDocument();
    expect(screen.getByText(/hub.resources.globalHint/)).toBeInTheDocument();
    fireEvent.click(toggle);
    await screen.findByText("hub.resources.allAgents");
    expect(screen.getByText("common.enabled")).toBeInTheDocument();
    expect(request).toHaveBeenCalledWith("admin/resources/r/global", "PUT", {
      revision: "v1",
      global_enabled: true,
    });
    expect(toggle).toBeChecked();
    expect(
      screen.getByRole("button", { name: "common.delete" }),
    ).toBeDisabled();
    fireEvent.click(toggle);
    await screen.findByText("hub.resources.byTemplate");
    expect(request).toHaveBeenCalledWith("admin/resources/r/global", "PUT", {
      revision: "v2",
      global_enabled: false,
    });
    expect(toggle).not.toBeChecked();
  },
);

it.each(["channels", "plugins"] as const)(
  "keeps %s out of global assignment",
  async (section) => {
    const key = kinds[section] + "/mail";
    request.mockReset().mockResolvedValue([{ ...resource, key }]);
    list(section);
    await screen.findByText(key);
    expect(screen.queryByText("hub.resources.global")).toBeNull();
    expect(screen.queryByRole("switch")).toBeNull();
  },
);

it("prevents a global MCP grant without an explicit tool list", async () => {
  request
    .mockReset()
    .mockResolvedValue([{ ...resource, definition: { tools: [] } }]);
  list("mcp");
  expect(await screen.findByRole("switch")).toBeDisabled();
  expect(screen.getByText("mcp.noTools")).toBeInTheDocument();
});

it("keeps a disabled resource unavailable and reloads its global setting on conflict", async () => {
  const disabled = { ...resource, enabled: false, global_enabled: true };
  request
    .mockReset()
    .mockResolvedValueOnce([disabled])
    .mockRejectedValueOnce(new Error("revision conflict"))
    .mockResolvedValueOnce([{ ...disabled, revision: "v3" }]);
  list("mcp");
  const toggle = await screen.findByRole("switch");
  expect(toggle).toBeChecked();
  expect(screen.queryByText("hub.resources.allAgents")).toBeNull();
  fireEvent.click(toggle);
  await screen.findByText("revision conflict");
  await waitFor(() => expect(toggle).toBeEnabled());
  expect(toggle).toBeChecked();
  expect(request).toHaveBeenLastCalledWith("admin/resources");
});

it.each(["skills", "tools", "mcp"] as const)(
  "keeps global %s read-only and preserves previous template grants on other edits",
  async (section) => {
    const key = kinds[section] + "/ledger";
    const global = { ...resource, key, global_enabled: true };
    const inherited = { ...global, key: key + "2", id: "inherited" };
    const other = { ...resource, key: kinds[section] + "/other", id: "other" };
    const shadowed = { ...resource, key, id: "same-key" };
    request.mockReset().mockResolvedValue([global, inherited, shadowed, other]);
    const onChange = vi.fn();
    const original = {
      enabled: true,
      revision: "v1",
      ...(section === "mcp"
        ? { allowed_tools: ["read"] }
        : { config: { size: 5 } }),
    };
    render(
      <App>
        <TemplateGrants
          section={section}
          value={{ r: original }}
          onChange={onChange}
        />
      </App>,
    );
    expect(await screen.findAllByText("hub.resources.global")).toHaveLength(2);
    expect(screen.getByText(key)).toBeInTheDocument();
    expect(screen.getByText(inherited.key)).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);
    fireEvent.click(screen.getByRole("checkbox", { name: other.key }));
    expect(onChange).toHaveBeenCalledWith({
      r: original,
      other: expect.objectContaining({ revision: "v1", enabled: true }),
    });
  },
);
