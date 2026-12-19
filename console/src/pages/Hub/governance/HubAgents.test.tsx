import { beforeEach, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { App } from "antd";
import HubAgents from "./HubAgents";

const request = vi.hoisted(() => vi.fn());
vi.mock("@/api/modules/hubGovernance", () => ({ governanceRequest: request }));
vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, values?: { count?: number }) =>
      values?.count === undefined ? key : key + " " + values.count,
  }),
}));

const office = { id: "office", name: "Office" };
const support = { id: "support", name: "Support" };
const sales = { id: "sales", name: "Sales" };
const agent = {
  agent_id: "bot1",
  name: "Alice helper",
  template_id: "office",
  template_name: "Office",
  enabled: true,
  authorized: true,
  runtime: "running",
  sync: "failed",
  reason: "readback failed",
  channels: ["Mail"],
  missing_resources: ["mcp/erp"],
};
const directory = {
  templates: [office, support],
  primary_template_id: "office",
  agents: [
    agent,
    {
      ...agent,
      name: "Second",
      missing_resources: [],
      agent_id: "bot2",
      sync: "verified",
      reason: null,
    },
  ],
};

beforeEach(() => {
  request.mockReset().mockResolvedValue(directory);
});

it("copies only from an authorized agent and lets the member choose another granted template", async () => {
  render(
    <App>
      <HubAgents />
    </App>,
  );
  fireEvent.click((await screen.findAllByText("hub.templates.copy"))[0]);
  const modal = within(await screen.findByRole("dialog"));
  fireEvent.mouseDown(modal.getByRole("combobox"));
  expect(screen.queryByText("Sales")).toBeNull();
  fireEvent.click(await screen.findByText("Support"));
  fireEvent.click(modal.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "agents",
      "POST",
      expect.objectContaining({
        template_id: "support",
        copy_from: "bot1",
        enabled: true,
      }),
    ),
  );
});

it("locks the target user, warns about a new grant, and retries only the failed instance", async () => {
  render(
    <App>
      <HubAgents
        owner={{
          user_id: "alice",
          username: "Alice",
          templates: [office, support, sales],
        }}
      />
    </App>,
  );
  expect(await screen.findByText(/mcp\/erp/)).toBeInTheDocument();
  fireEvent.click(await screen.findByText("common.retry"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "admin/templates/agents/bot1/retry",
      "POST",
      undefined,
    ),
  );
  fireEvent.click(screen.getByText("agent.create"));
  const modal = within(await screen.findByRole("dialog"));
  expect(modal.getByText(/Alice/)).toBeTruthy();
  fireEvent.change(modal.getByLabelText("agent.name"), {
    target: { value: "New bot" },
  });
  fireEvent.mouseDown(modal.getByRole("combobox"));
  fireEvent.click((await screen.findAllByText("Sales")).pop()!);
  expect(await modal.findByText("hub.templates.grantOnSave")).toBeTruthy();
  fireEvent.click(modal.getByText("common.save"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      "agents?user_id=alice",
      "POST",
      expect.objectContaining({
        template_id: "sales",
        name: "New bot",
        grant: true,
        enabled: true,
      }),
    ),
  );
});

it("requires a new primary and confirms the number of affected agents before revoking", async () => {
  render(
    <App>
      <HubAgents
        owner={{
          user_id: "alice",
          username: "Alice",
          templates: [office, support, sales],
        }}
      />
    </App>,
  );
  await screen.findByText("Second");
  const grant = screen.getByRole("combobox", { name: "hub.templates.grants" });
  fireEvent.click(
    grant
      .closest(".ant-select")!
      .querySelector(".ant-select-selection-item-remove")!,
  );
  expect(screen.getByText("common.save").closest("button")).toBeDisabled();
  fireEvent.mouseDown(
    screen.getByRole("combobox", { name: "hub.templates.primary" }),
  );
  fireEvent.click((await screen.findAllByText("Support")).pop()!);
  fireEvent.click(screen.getByText("common.save"));
  expect(await screen.findByText("hub.templates.revoke 2")).toBeTruthy();
  expect(request).not.toHaveBeenCalledWith(
    "admin/users/alice/grants",
    "PUT",
    expect.anything(),
  );
  fireEvent.click(screen.getByText("OK"));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith("admin/users/alice/grants", "PUT", {
      template_ids: ["support"],
      primary_template_id: "support",
      confirm_count: 2,
    }),
  );
});

it("keeps revoked agents visible without offering creation or access", async () => {
  request.mockResolvedValue({
    templates: [],
    primary_template_id: null,
    agents: [{ ...agent, authorized: false }],
  });
  render(
    <App>
      <HubAgents />
    </App>,
  );
  await screen.findByText("Alice helper");
  expect(screen.getByText("agent.create").closest("button")).toBeDisabled();
  expect(
    screen.getByText("hub.templates.copy").closest("button"),
  ).toBeDisabled();
  expect(screen.queryByText("agent.selectAgent")).toBeNull();
});

it("closes the form and reads back a saved Agent when its startup fails", async () => {
  render(
    <App>
      <HubAgents />
    </App>,
  );
  await screen.findByText("Second");
  fireEvent.click(screen.getByText("agent.create"));
  const modal = within(await screen.findByRole("dialog"));
  fireEvent.change(modal.getByLabelText("agent.name"), {
    target: { value: "New bot" },
  });
  request
    .mockRejectedValueOnce(
      Object.assign(new Error("Created but startup failed"), { saved: true }),
    )
    .mockResolvedValueOnce({
      ...directory,
      agents: [{ ...agent, name: "New bot", runtime: "failed" }],
    });
  fireEvent.click(modal.getByText("common.save"));
  expect(await screen.findByText("Created but startup failed")).toBeTruthy();
  expect(await screen.findByText("New bot")).toBeTruthy();
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("allows an administrator to retry a failed stop after access is revoked", async () => {
  request.mockResolvedValue({
    ...directory,
    templates: [support],
    primary_template_id: "support",
    agents: [{ ...agent, authorized: false, reason: "stop: TimeoutError" }],
  });
  render(
    <App>
      <HubAgents
        owner={{
          user_id: "alice",
          username: "Alice",
          templates: [office, support, sales],
        }}
      />
    </App>,
  );
  fireEvent.click(await screen.findByText("common.retry"));
  expect(request).toHaveBeenCalledWith(
    "admin/templates/agents/bot1/retry",
    "POST",
    undefined,
  );
});

it("opens native channels for the selected owner's second Agent", async () => {
  render(
    <App>
      <HubAgents
        owner={{
          user_id: "alice",
          username: "Alice",
          templates: [office, support],
        }}
      />
    </App>,
  );
  fireEvent.click(
    within((await screen.findByText("Second")).closest("tr")!).getByRole(
      "button",
      { name: "nav.channels" },
    ),
  );
  expect(
    (await screen.findByTitle("Alice · Second")).getAttribute("src"),
  ).toContain("channelOwner=alice&channelAgent=bot2&pane=channels");
});
