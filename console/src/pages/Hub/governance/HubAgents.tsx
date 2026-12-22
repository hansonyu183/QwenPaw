import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  App,
  Button,
  Checkbox,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
} from "antd";
import { useTranslation } from "react-i18next";
import type { HubAgent, HubDirectory } from "@/api/modules/hub";
import { governanceRequest as request } from "@/api/modules/hubGovernance";
import { clearAuthToken } from "@/api/config";
import { addRouterBasename, switchHubAgent } from "@/utils/navigationMode";
import { useGovernanceSave } from "./useGovernanceSave";
import styles from "./governance.module.less";
import dialogs from "../dialogs.module.less";

type Owner = {
  user_id: string;
  username: string;
  templates: HubDirectory["templates"];
};
type Editor = { agent?: HubAgent; copy?: boolean };
type Save = (path: string, method: string, body?: unknown) => Promise<void>;

function AgentEditor({
  editor,
  directory,
  owner,
  close,
  busy,
  save,
}: {
  editor: Editor;
  directory: HubDirectory;
  owner?: Owner;
  close: () => void;
  busy: boolean;
  save: Save;
}) {
  const { t } = useTranslation();
  const { agent, copy } = editor;
  const [form] = Form.useForm();
  const selected = Form.useWatch("template_id", form);
  const grant =
    !!owner &&
    !!selected &&
    !directory.templates.some((item) => item.id === selected);
  const editing = agent && !copy;
  const title = t(
    copy
      ? "agent.copyTitle"
      : editing
      ? "agent.editTitle"
      : "agent.createTitle",
  );
  return (
    <Modal
      centered
      className={dialogs.editor}
      open
      title={owner ? title + " · " + owner.username : title}
      onCancel={close}
      okText={t("common.save")}
      confirmLoading={busy}
      onOk={() => form.submit()}
    >
      <Form
        form={form}
        layout="vertical"
        initialValues={{
          name: copy
            ? agent?.name + " " + t("hub.templates.copy")
            : agent?.name,
          template_id:
            agent && (owner || agent.authorized)
              ? agent.template_id
              : directory.primary_template_id,
          avatar: agent?.avatar,
          description: agent?.description,
          enabled: true,
        }}
        onFinish={(values) =>
          save(
            editing ? "agents/" + agent.agent_id : "agents",
            editing ? "PATCH" : "POST",
            {
              ...values,
              name: values.name.trim(),
              ...(grant && { grant: true }),
              ...(copy && { copy_from: agent?.agent_id }),
            },
          )
        }
      >
        <Form.Item
          name="name"
          label={t("agent.name")}
          rules={[
            {
              required: true,
              whitespace: true,
              message: t("agent.nameRequired"),
            },
          ]}
        >
          <Input maxLength={128} />
        </Form.Item>
        <Form.Item
          name="template_id"
          label={t("hub.templates.template")}
          rules={[{ required: true }]}
        >
          <Select
            options={(owner?.templates ?? directory.templates).map((item) => ({
              label: item.name,
              value: item.id,
            }))}
          />
        </Form.Item>
        {grant && (
          <Alert
            type="warning"
            showIcon
            message={t("hub.templates.grantOnSave")}
          />
        )}
        <Form.Item name="avatar" label={t("hub.templates.avatar")}>
          <Input />
        </Form.Item>
        <Form.Item name="description" label={t("agent.description")}>
          <Input.TextArea rows={2} maxLength={4096} />
        </Form.Item>
        {!editing && (
          <Form.Item name="enabled" valuePropName="checked">
            <Checkbox>{t("hub.templates.startAfterCreate")}</Checkbox>
          </Form.Item>
        )}
      </Form>
    </Modal>
  );
}

function Grants({
  owner,
  directory,
  busy,
  save,
}: {
  owner: Owner;
  directory: HubDirectory;
  busy: boolean;
  save: Save;
}) {
  const { t } = useTranslation();
  const [ids, setIds] = useState(directory.templates.map((item) => item.id));
  const [primary, setPrimary] = useState(directory.primary_template_id);
  const options = owner.templates.map((item) => ({
    value: item.id,
    label: item.name,
  }));
  const removed = directory.templates.some((item) => !ids.includes(item.id));
  const count = directory.agents.filter(
    (a) => a.authorized && !ids.includes(a.template_id),
  ).length;
  const submit = () =>
    save("admin/users/" + owner.user_id + "/grants", "PUT", {
      template_ids: ids,
      primary_template_id: primary,
      confirm_count: count,
    });
  const disabled = busy || (ids.length > 0 && !primary);
  return (
    <Space wrap align="end">
      <div>
        <div>{t("hub.templates.grants")}</div>
        <Select
          aria-label={t("hub.templates.grants")}
          mode="multiple"
          optionFilterProp="label"
          style={{ width: 270 }}
          options={options}
          value={ids}
          onChange={(next) => {
            setIds(next);
            if (!primary || !next.includes(primary))
              setPrimary(
                !directory.primary_template_id ? next[0] ?? null : null,
              );
          }}
        />
      </div>
      <div>
        <div>{t("hub.templates.primary")}</div>
        <Select
          aria-label={t("hub.templates.primary")}
          style={{ width: 160 }}
          options={options.filter((item) => ids.includes(item.value))}
          value={primary}
          onChange={setPrimary}
        />
      </div>
      {removed ? (
        <Popconfirm
          title={t("hub.templates.revoke", { count })}
          onConfirm={submit}
          disabled={disabled}
        >
          <Button disabled={disabled} danger>
            {t("common.save")}
          </Button>
        </Popconfirm>
      ) : (
        <Button disabled={disabled} onClick={submit}>
          {t("common.save")}
        </Button>
      )}
    </Space>
  );
}

export default function HubAgents({
  owner,
  onChange,
  withoutRuntime,
}: {
  owner?: Owner;
  onChange?: () => void;
  withoutRuntime?: boolean;
}) {
  const { t } = useTranslation();
  const [editor, setEditor] = useState<Editor>();
  const { directory, scope, load } = useAgentDirectory(owner?.user_id);
  const { busy, submit } = useGovernanceSave(() => {
    setEditor(undefined);
    onChange?.();
  }, load);
  const save: Save = (path, method, body) =>
    submit(path + (path.startsWith("agents") ? scope : ""), method, body);
  const canCreate = !!(owner?.templates ?? directory?.templates)?.length;
  return (
    <section
      className={styles.panel}
      style={owner ? undefined : { padding: 24, overflow: "auto" }}
    >
      <div className={styles.heading}>
        {!owner && <h2>{t("agent.management")}</h2>}
        <Space>
          {withoutRuntime && (
            <Button
              onClick={() => {
                clearAuthToken();
                window.location.assign(
                  addRouterBasename(window.location.pathname, "/login"),
                );
              }}
            >
              {t("login.logout")}
            </Button>
          )}
          <Button disabled={busy} onClick={load}>
            {t("common.refresh")}
          </Button>
          <Button
            type="primary"
            disabled={busy || !directory || !canCreate}
            onClick={() => setEditor({})}
          >
            {t("agent.create")}
          </Button>
        </Space>
      </div>
      {directory && owner && (
        <Grants
          key={JSON.stringify([
            directory.templates,
            directory.primary_template_id,
          ])}
          owner={owner}
          directory={directory}
          busy={busy}
          save={save}
        />
      )}
      {directory && !canCreate && (
        <Alert type="info" message={t("hub.templates.noGrants")} />
      )}
      <Table<HubAgent>
        loading={busy}
        size="small"
        rowKey="agent_id"
        dataSource={directory?.agents ?? []}
        scroll={{ x: 650 }}
        columns={[
          {
            title: t("agent.name"),
            render: (_, a) => (
              <>
                <strong>
                  {a.avatar && (
                    <span
                      style={{
                        display: "inline-block",
                        maxWidth: 42,
                        overflow: "hidden",
                        verticalAlign: "middle",
                      }}
                    >
                      {a.avatar}
                    </span>
                  )}{" "}
                  {a.name}
                </strong>
                <div>{a.description}</div>
              </>
            ),
          },
          { title: t("hub.templates.template"), dataIndex: "template_name" },
          {
            title: t("nav.channels"),
            render: (_, a) => (
              <Space direction="vertical">
                {a.channels.join(", ") || "—"}
                {owner && (
                  <ChannelButton
                    uid={owner.user_id}
                    username={owner.username}
                    agent={a}
                    reload={load}
                  />
                )}
              </Space>
            ),
          },
          {
            title: t("agent.status"),
            render: (_, a) => (
              <Space direction="vertical" size={2}>
                <Tag>
                  {t(
                    !a.authorized
                      ? "hub.templates.revoked"
                      : !a.enabled
                      ? "agent.disabled"
                      : "hub.runtimeStates." + a.runtime,
                  )}
                </Tag>
                {owner && (
                  <>
                    <Tag color={a.sync === "failed" ? "error" : "default"}>
                      {t("hub.templates." + a.sync)}
                    </Tag>
                    {!!a.missing_resources?.length && (
                      <small role="alert">
                        {t("hub.resources.missing")}{" "}
                        {a.missing_resources.join(", ")}
                      </small>
                    )}
                    {a.reason && <small role="alert">{a.reason}</small>}
                    {(a.authorized || a.reason?.startsWith("stop:")) &&
                      a.sync === "failed" && (
                        <Button
                          size="small"
                          onClick={() =>
                            save(
                              "admin/templates/agents/" + a.agent_id + "/retry",
                              "POST",
                            )
                          }
                        >
                          {t("common.retry")}
                        </Button>
                      )}
                  </>
                )}
              </Space>
            ),
          },
          {
            title: t("hub.templates.actions"),
            width: 220,
            render: (_, a) => (
              <Space size={4} wrap>
                {!owner && a.enabled && a.authorized && (
                  <Button
                    size="small"
                    type="primary"
                    onClick={() => switchHubAgent(a.agent_id)}
                  >
                    {t("agent.selectAgent")}
                  </Button>
                )}
                <Button
                  size="small"
                  disabled={!canCreate}
                  onClick={() => setEditor({ agent: a })}
                >
                  {t("agent.edit")}
                </Button>
                <Button
                  size="small"
                  disabled={!a.authorized}
                  onClick={() => setEditor({ agent: a, copy: true })}
                >
                  {t("hub.templates.copy")}
                </Button>
                <Button
                  size="small"
                  disabled={!a.authorized}
                  onClick={() =>
                    save("agents/" + a.agent_id, "PATCH", {
                      enabled: !a.enabled,
                    })
                  }
                >
                  {t(a.enabled ? "agent.disable" : "agent.enable")}
                </Button>
                <Popconfirm
                  title={t("agent.deleteConfirm") + " · " + a.name}
                  onConfirm={() => save("agents/" + a.agent_id, "DELETE")}
                >
                  <Button danger size="small">
                    {t("agent.delete")}
                  </Button>
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      {editor && directory && (
        <AgentEditor
          editor={editor}
          owner={owner}
          directory={directory}
          close={() => setEditor(undefined)}
          busy={busy}
          save={save}
        />
      )}
    </section>
  );
}

export function ChannelButton({
  uid,
  username,
  agent: a,
  reload,
  children,
}: {
  uid: string;
  username: string;
  agent: HubAgent;
  reload: () => Promise<void>;
  children?: React.ReactNode;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        size="small"
        disabled={!a.authorized || !a.enabled || a.runtime !== "running"}
        onClick={() => setOpen(true)}
      >
        {children ?? t("nav.channels")}
      </Button>
      {open && (
        <Modal
          centered
          className={dialogs.editor}
          open
          width="94vw"
          title={t("nav.channels")}
          footer={null}
          onCancel={() => {
            setOpen(false);
            void reload();
          }}
        >
          <iframe
            title={username + " · " + a.name}
            style={{ border: 0, width: "100%", height: "75vh" }}
            src={
              window.location.pathname +
              "?" +
              new URLSearchParams({
                channelOwner: uid,
                channelAgent: a.agent_id,
                pane: "channels",
              })
            }
          />
        </Modal>
      )}
    </>
  );
}

export function useAgentDirectory(uid?: string) {
  const { message } = App.useApp();
  const [directory, setDirectory] = useState<HubDirectory>();
  const scope = uid ? "?user_id=" + encodeURIComponent(uid) : "";
  const load = useCallback(async () => {
    try {
      setDirectory(await request<HubDirectory>("agents" + scope));
    } catch (e) {
      message.error((e as Error).message);
    }
  }, [scope, message]);
  useEffect(() => {
    void load();
  }, [load]);
  return { directory, scope, load };
}
