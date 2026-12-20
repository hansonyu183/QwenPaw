import { useState, useEffect, useCallback, useRef } from "react";
import {
  App,
  Button,
  Flex,
  Input,
  Table,
  Tag,
  Form,
  Modal,
  Popconfirm,
  Select,
  Switch,
  Alert,
} from "antd";
import { governanceRequest as request } from "@/api/modules/hubGovernance";
import { subscribeToPluginChanges } from "@/utils/pluginChangeEvents";
import { endpoint } from "./useTemplates";
import { useTranslation } from "react-i18next";
import {
  kinds,
  matches,
  useResources,
  resourcesPath,
  type Definition,
  type ResourceSection,
  type Resource,
} from "./resources";
import { MCPConnectionFields } from "../../Agent/MCP/components/MCPConnectionEditor";
import { readConnection } from "../../Agent/MCP/components/connectionValue";
import { useGovernanceSave } from "./useGovernanceSave";
import { PluginAdmin } from "./PluginAdmin";
import { ChannelSettings } from "./ChannelSettings";
import { CredentialEditor } from "./ResourceCredentials";
import styles from "./governance.module.less";
import dialogs from "../dialogs.module.less";

function Impact({ item }: { item: Resource }) {
  const { t } = useTranslation();
  return (
    <Flex vertical gap={4}>
      <div>
        {item.templates.map((template) => (
          <Tag key={template.id}>{template.name}</Tag>
        ))}
      </div>
      <div>
        {t("hub.templates.members")} {item.user_count} ·{" "}
        {t("hub.templates.agents")} {item.agent_count}
      </div>
      {!!item.restarts.length && (
        <small>
          {t("hub.templates.restart")} {item.restarts.join(", ")}
        </small>
      )}
    </Flex>
  );
}

function ResourceEditor({
  item,
  section,
  resources,
  busy,
  close,
  save,
}: {
  item?: Resource;
  section: ResourceSection;
  resources: Resource[];
  busy: boolean;
  close: () => void;
  save: ReturnType<typeof useGovernanceSave>["submit"];
}) {
  const { t } = useTranslation();
  const [form] = Form.useForm();
  const [service, setService] = useState(
    item?.definition.service ?? { transport: "streamable_http" },
  );
  const kind = item?.key.split("/")[0] ?? kinds[section];
  const configurable = kind === "tool" || kind === "skill";
  const submit = ({
    name,
    enabled,
    config,
    ...fields
  }: Omit<Definition, "config"> & {
    name: string;
    enabled: boolean;
    config: string | Record<string, unknown>;
  }) => {
    const definition: Definition = { ...item?.definition, ...fields };
    if (kind === "mcp") definition.service = service;
    if (configurable || kind === "channel")
      definition.config =
        typeof config === "string" ? readConnection(config)! : config;
    if (item)
      return save(resourcesPath + "/" + item.id, "PUT", {
        revision: item.revision,
        definition,
        enabled,
      });
    return save(resourcesPath, "POST", {
      key: kind + "/" + name.trim(),
      definition,
    });
  };
  return (
    <Modal
      className={dialogs.editor}
      open
      width="min(860px, 92vw)"
      centered
      title={item?.key ?? t("common.create")}
      onCancel={close}
      onOk={() => form.submit()}
      okText={t("common.save")}
      confirmLoading={busy}
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={submit}
        initialValues={{
          auth: "none",
          ...item?.definition,
          enabled: item?.enabled,
          config:
            kind === "channel"
              ? item?.definition.config ?? {}
              : JSON.stringify(item?.definition.config ?? {}, null, 2),
        }}
      >
        {item ? (
          <>
            <Impact item={item} />
            <Form.Item
              name="enabled"
              valuePropName="checked"
              label={t("common.enable")}
            >
              <Switch disabled={item.key === "channel/console"} />
            </Form.Item>
          </>
        ) : (
          <Form.Item
            name="name"
            label={t("mcp.form.key")}
            rules={[{ required: true, whitespace: true }]}
          >
            <Input />
          </Form.Item>
        )}
        <Form.Item name="description" label={t("hub.templates.description")}>
          <Input.TextArea rows={2} />
        </Form.Item>
        {kind === "channel" && item && (
          <Form.Item name="config" label={t("hub.resources.publicConfig")}>
            <ChannelSettings item={item} />
          </Form.Item>
        )}
        {kind === "mcp" && (
          <>
            <MCPConnectionFields
              config={service}
              set={(key, value) =>
                setService(
                  key === "transport"
                    ? { transport: String(value) }
                    : { ...service, [key]: value },
                )
              }
            />
            <Form.Item name="tools" label={t("mcp.tools")}>
              <Select mode="tags" tokenSeparators={[","]} />
            </Form.Item>
          </>
        )}
        {configurable && (
          <>
            <Form.Item
              name="config"
              label={t("hub.resources.publicConfig")}
              rules={[
                {
                  validator: (_, value) =>
                    readConnection(value)
                      ? Promise.resolve()
                      : Promise.reject(
                          new Error(t("skills.configInvalidJson")),
                        ),
                },
              ]}
            >
              <Input.TextArea rows={4} />
            </Form.Item>
            <Form.Item name="parameters" label={t("hub.resources.parameters")}>
              <Select mode="tags" tokenSeparators={[","]} />
            </Form.Item>
          </>
        )}
        {(configurable || kind === "mcp") && (
          <>
            <Alert type="info" message={t("hub.resources.noSecrets")} />
            <Form.Item name="auth" label={t("channels.fieldAuthMethod")}>
              <Select
                options={[
                  "none",
                  "user",
                  ...(kind === "mcp" ? ["platform"] : []),
                ].map((value) => ({
                  value,
                  label: t("hub.resources." + value),
                }))}
              />
            </Form.Item>
          </>
        )}
        {!!item?.definition.dependencies?.length && (
          <div>
            {t("hub.resources.dependencies")}{" "}
            {item.definition.dependencies
              .map((id) => resources.find((r) => r.id === id)?.key ?? id)
              .join(", ")}
          </div>
        )}
      </Form>
    </Modal>
  );
}

function PackageImport({
  item,
  section,
  reload,
  close,
}: {
  item?: Resource;
  section: ResourceSection;
  reload: () => Promise<unknown>;
  close: () => void;
}) {
  const { t } = useTranslation();
  const { message, modal } = App.useApp();
  const [dirty, setDirty] = useState(false);
  const [draft, setDraft] = useState<string>();
  const imported = useRef(false);
  const { busy, submit } = useGovernanceSave(() => {
    imported.current = true;
    close();
  }, reload);
  const plugins = section === "plugins";
  useEffect(() => {
    const path = endpoint + "/drafts";
    const creating = request<{ id: string }>(
      path,
      "POST",
      plugins ? { plugins: true } : {},
    );
    creating
      .then(({ id }) => setDraft(id))
      .catch((e) => {
        message.error(e.message);
        close();
      });
    return () => {
      if (!imported.current)
        void creating.then(
          ({ id }) =>
            request(path + "/" + id, "DELETE").catch((e) =>
              message.error(e.message),
            ),
          () => {},
        );
    };
  }, [message, close, plugins]);
  const save = () =>
    submit(resourcesPath + "/import", "POST", {
      draft_id: draft,
      id: item?.id,
      revision: item?.revision,
    });
  const cancel = () => {
    if (busy) return;
    if (!dirty) return close();
    modal.confirm({
      centered: true,
      title: t("common.discardChangesTitle"),
      content: t("common.discardChangesContent"),
      okText: t("common.discardAndClose"),
      okButtonProps: { danger: true },
      cancelText: t("common.keepEditing"),
      autoFocusButton: "cancel",
      onOk: close,
    });
  };
  return (
    <Modal
      className={dialogs.editor}
      open
      centered
      width="94vw"
      title={
        plugins ? (
          <Flex align="center" gap={12}>
            {t("nav.pluginManager")}
            <Button
              type="primary"
              disabled={!draft}
              loading={busy}
              onClick={save}
            >
              {t("common.save")}
            </Button>
            {dirty && <Tag color="warning">{t("workspace.unsaved")}</Tag>}
          </Flex>
        ) : (
          item?.key ?? t("nav.import")
        )
      }
      footer={plugins ? null : undefined}
      onCancel={cancel}
      maskClosable={false}
      okText={t("common.save")}
      okButtonProps={{ disabled: !draft }}
      confirmLoading={busy}
      onOk={save}
    >
      {item && <Impact item={item} />}
      {plugins && (
        <Alert type="info" showIcon message={t("hub.resources.pluginDraft")} />
      )}
      {draft && (
        <iframe
          title={t("nav." + section)}
          onLoad={(event) => {
            const frame = event.currentTarget.contentWindow;
            if (plugins && frame)
              subscribeToPluginChanges(() => setDirty(true), frame);
          }}
          style={{ border: 0, width: "100%", height: "65dvh" }}
          src={
            window.location.pathname +
            "?templateDraft=" +
            draft +
            "&pane=" +
            section
          }
        />
      )}
    </Modal>
  );
}

export default function ResourceManagement({
  section,
}: {
  section: ResourceSection;
}) {
  const { t } = useTranslation();
  const { resources, load } = useResources();
  const [query, setQuery] = useState("");
  const kind = kinds[section];
  const supportsGlobal = kind === "skill" || kind === "tool" || kind === "mcp";
  const [editing, setEditing] = useState<Resource | "new">();
  const [importing, setImporting] = useState<Resource | "new">();
  const stopImport = useCallback(() => setImporting(undefined), []);
  const [admin, setAdmin] = useState<Resource>();
  const [credential, setCredential] = useState<Resource>();
  const close = () => setEditing(undefined);
  const { busy, submit } = useGovernanceSave(close, load);
  return (
    <section className={styles.panel}>
      <div className={styles.heading}>
        <h1>
          {t(
            section === "plugins"
              ? "nav.pluginManager"
              : "hub.resources." + section,
          )}
        </h1>
        <Flex wrap gap={8}>
          <Input
            style={{ width: 220 }}
            type="search"
            allowClear
            placeholder={t("common.search")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {section === "mcp" && (
            <Button
              type="primary"
              disabled={busy}
              onClick={() => setEditing("new")}
            >
              {t("common.create")}
            </Button>
          )}
          {(section === "plugins" || section === "skills") && (
            <Button type="primary" onClick={() => setImporting("new")}>
              {t(section === "plugins" ? "nav.pluginManager" : "nav.import")}
            </Button>
          )}
          <Button onClick={load}>{t("common.refresh")}</Button>
        </Flex>
      </div>
      {supportsGlobal && (
        <Alert
          type="info"
          showIcon
          message={
            t("hub.resources.globalHint") + " " + t("hub.templates.restart")
          }
        />
      )}
      <Table<Resource>
        rowKey="id"
        scroll={{ x: 650 }}
        dataSource={resources.filter(
          (item) => item.key.startsWith(kind + "/") && matches(item, query),
        )}
        columns={[
          {
            title: t("hub.table.resource"),
            render: (_, item) => (
              <Flex vertical gap={4}>
                <Flex align="center" gap={12}>
                  <strong>{item.key}</strong>
                  {item.admin_page && (
                    <Button size="small" onClick={() => setAdmin(item)}>
                      {t("common.configure")}
                    </Button>
                  )}
                </Flex>
                <small>{item.id}</small>
                {item.definition.description}
              </Flex>
            ),
          },
          {
            title: t("hub.table.status"),
            render: (_, item) => (
              <Tag color={item.enabled ? "success" : "default"}>
                {t(item.enabled ? "common.enabled" : "common.disabled")}
              </Tag>
            ),
          },
          {
            title: t("hub.resources.global"),
            hidden: !supportsGlobal,
            render: (_, item) => (
              <Switch
                aria-label={t("hub.resources.global") + " · " + item.key}
                checked={item.global_enabled}
                disabled={
                  busy ||
                  (kind === "mcp" &&
                    !item.global_enabled &&
                    !item.definition.tools?.length)
                }
                onChange={(global_enabled) =>
                  submit(resourcesPath + "/" + item.id + "/global", "PUT", {
                    revision: item.revision,
                    global_enabled,
                  })
                }
              />
            ),
          },
          {
            title: t(
              supportsGlobal ? "hub.resources.usage" : "hub.resources.impact",
            ),
            render: (_, item) => (
              <>
                {supportsGlobal && item.enabled && (
                  <strong>
                    {t(
                      item.global_enabled
                        ? "hub.resources.allAgents"
                        : "hub.resources.byTemplate",
                    )}
                  </strong>
                )}
                {kind === "mcp" && !item.definition.tools?.length && (
                  <div>{t("mcp.noTools")}</div>
                )}
                <Impact item={item} />
              </>
            ),
          },
          {
            title: t("common.actions"),
            hidden: section === "plugins",
            render: (_, item) => (
              <Flex gap={6} wrap>
                <Button disabled={busy} onClick={() => setEditing(item)}>
                  {t("common.edit")}
                </Button>
                {section === "skills" && (
                  <Button onClick={() => setImporting(item)}>
                    {t("hub.resources.upgrade")}
                  </Button>
                )}
                {item.definition.auth === "platform" && (
                  <Button onClick={() => setCredential(item)}>
                    {t("hub.resources.platform")} ·{" "}
                    {t(
                      item.configured
                        ? "tools.configured"
                        : "tools.requiresConfig",
                    )}
                  </Button>
                )}
                {!(
                  ["channels", "tools"].includes(section) &&
                  item.definition.dependencies?.length
                ) && (
                  <Popconfirm
                    title={t("common.delete") + " · " + item.key + "?"}
                    onConfirm={() =>
                      submit(
                        resourcesPath +
                          "/" +
                          item.id +
                          "?revision=" +
                          encodeURIComponent(item.revision),
                        "DELETE",
                      )
                    }
                  >
                    <Button
                      danger
                      disabled={
                        busy ||
                        item.global_enabled ||
                        !!item.templates.length ||
                        item.key === "channel/console" ||
                        resources.some(
                          (r) => r.definition.dependencies?.includes(item.id),
                        )
                      }
                    >
                      {t("common.delete")}
                    </Button>
                  </Popconfirm>
                )}
              </Flex>
            ),
          },
        ]}
      />
      {importing && (
        <PackageImport
          item={importing === "new" ? undefined : importing}
          section={section}
          reload={load}
          close={stopImport}
        />
      )}
      {admin && <PluginAdmin item={admin} close={() => setAdmin(undefined)} />}
      {credential && (
        <CredentialEditor
          item={credential}
          uid="platform"
          close={() => setCredential(undefined)}
          reload={load}
        />
      )}
      {editing && (
        <ResourceEditor
          item={editing === "new" ? undefined : editing}
          section={section}
          resources={resources}
          busy={busy}
          close={() => !busy && close()}
          save={submit}
        />
      )}
    </section>
  );
}
