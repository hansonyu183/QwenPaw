import { LANGUAGE_OPTIONS } from "@/constants/agentLanguages";
import { useEffect, useState } from "react";
import {
  Button,
  App,
  Menu,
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
import {
  governanceRequest as request,
  type UsageReport,
} from "../../../api/modules/hubGovernance";

import { useGovernanceSave } from "./useGovernanceSave";
import { ModelFields } from "./ModelFields";
import {
  endpoint,
  useTemplates,
  type Fields,
  type Template,
} from "./useTemplates";

export function TemplateField() {
  const { templates } = useTemplates();
  const { t } = useTranslation();
  return (
    <Form.Item label={t("hub.templates.template")} name="template_id">
      <Select
        allowClear
        placeholder={templates.find((item) => item.is_default)?.name}
        options={templates.map((item) => ({
          value: item.id,
          label: item.name,
        }))}
      />
    </Form.Item>
  );
}

export function TemplateManagement() {
  const catalog = useTemplates();
  const [members, setMembers] = useState<UsageReport["members"]>([]);
  const { message } = App.useApp();
  useEffect(() => {
    void request<UsageReport>("admin/usage")
      .then((r) => setMembers(r.members))
      .catch((e) => message.error(e.message));
  }, [message]);
  return <Templates catalog={catalog} members={members} />;
}

export default function Templates({
  members,

  catalog,
}: {
  catalog: ReturnType<typeof useTemplates>;

  members: Pick<UsageReport["members"][number], "user_id" | "username">[];
}) {
  const { t } = useTranslation();
  const { templates, load } = catalog;
  const [editing, setEditing] = useState<Partial<Template>>();
  const [draft, setDraft] = useState<string>();
  const [section, setSection] = useState("basic");
  const [query, setQuery] = useState("");
  const { message } = App.useApp();
  const [opening, setOpening] = useState(false);
  const open = async (item?: Template, copy = false) => {
    setOpening(true);
    try {
      const result = await request<{ id: string; baseline?: string }>(
        endpoint + "/drafts",
        "POST",
        { source: item?.id },
      );
      if (item && result.baseline !== item.baseline) {
        await request(endpoint + "/drafts/" + result.id, "DELETE");
        await load();
        message.warning(t("hub.templates.changed"));
        return;
      }
      form.resetFields();
      setDraft(result.id);
      setSection("basic");
      setEditing(
        copy && item
          ? {
              ...item,
              id: undefined,
              baseline: undefined,
              is_default: false,
              name: item.name + " " + t("hub.templates.copy"),
            }
          : item ?? { language: "zh" },
      );
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      setOpening(false);
    }
  };
  const cancel = async () => {
    if (busy) return;
    try {
      if (draft) await request(endpoint + "/drafts/" + draft, "DELETE");
      setDraft(undefined);
      setEditing(undefined);
    } catch (e) {
      message.error((e as Error).message);
    }
  };
  const tabs = ["basic", "prompt", "channels", "skills", "tools", "mcp"];
  const label = (key: string) =>
    t((key === "basic" || key === "prompt" ? "hub.templates." : "nav.") + key);

  const [target, setTarget] = useState<Template>();
  const [users, setUsers] = useState<string[]>([]);
  const [form] = Form.useForm<Partial<Fields>>();
  const { busy, submit } = useGovernanceSave(() => {
    setDraft(undefined);
    setEditing(undefined);
    setTarget(undefined);
  }, load);

  return (
    <>
      <Space>
        <Input
          type="search"
          allowClear
          placeholder={t("common.search")}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <Button type="primary" disabled={opening} onClick={() => open()}>
          {t("hub.templates.create")}
        </Button>
      </Space>
      <Table<Template>
        rowKey="id"
        dataSource={templates.filter((item) =>
          (item.name + " " + (item.description ?? ""))
            .toLowerCase()
            .includes(query.trim().toLowerCase()),
        )}
        columns={[
          {
            title: t("hub.templates.name"),
            render: (_, item) => (
              <>
                <strong>{item.name}</strong>{" "}
                {item.is_default && (
                  <Tag color="blue">{t("hub.templates.default")}</Tag>
                )}
                <div>{item.description}</div>
              </>
            ),
          },
          { title: t("hub.templates.language"), dataIndex: "language" },
          {
            title: t("hub.templates.members"),
            render: (_, item) => item.user_ids.length,
          },
          { title: t("hub.templates.agents"), dataIndex: "agent_count" },
          {
            title: t("hub.templates.actions"),
            render: (_, item) => (
              <Space wrap>
                <Button
                  onClick={() => {
                    setTarget(item);
                    setUsers([]);
                  }}
                >
                  {t("hub.templates.assign")}
                </Button>
                <Button disabled={opening} onClick={() => open(item)}>
                  {t("hub.templates.edit")}
                </Button>
                <Button
                  onClick={() => {
                    form.resetFields();
                    setEditing(item);
                  }}
                >
                  {t("hub.templates.models")}
                </Button>
                <Button disabled={opening} onClick={() => open(item, true)}>
                  {t("hub.templates.copy")}
                </Button>
                <Button
                  disabled={busy || item.is_default}
                  onClick={() =>
                    submit(endpoint + "/" + item.id, "PUT", {
                      ...item,
                      is_default: true,
                    })
                  }
                >
                  {t("hub.templates.makeDefault")}
                </Button>
                <Popconfirm
                  title={t("hub.templates.confirmDelete", { name: item.name })}
                  onConfirm={() => submit(endpoint + "/" + item.id, "DELETE")}
                >
                  <Button danger disabled={busy}>
                    {t("hub.templates.delete")}
                  </Button>
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      <Modal
        destroyOnHidden
        open={!!editing}
        centered
        width={draft ? "90vw" : 560}
        onCancel={cancel}
        title={t(
          !draft
            ? "hub.templates.models"
            : editing?.id
            ? "hub.templates.edit"
            : "hub.templates.create",
        )}
        onOk={() => form.submit()}
        confirmLoading={busy}
      >
        <Form
          form={form}
          preserve={false}
          layout="vertical"
          key={editing?.name}
          initialValues={editing}
          onFinish={(values) =>
            submit(
              editing?.id ? endpoint + "/" + editing.id : endpoint,
              editing?.id ? "PUT" : "POST",
              {
                name: editing?.name,
                description: editing?.description,
                language: editing?.language,
                prompt: editing?.prompt,
                is_default: editing?.is_default ?? false,
                baseline: editing?.baseline,
                policy: editing?.policy,
                ...values,
                draft_id: draft,
              },
            )
          }
          onFinishFailed={({ errorFields }) =>
            setSection(
              errorFields[0]?.name[0] === "prompt" ? "prompt" : "basic",
            )
          }
        >
          {!draft ? (
            <ModelFields />
          ) : (
            <div
              style={{
                display: "flex",
                gap: 16,
                height: "clamp(200px, 100dvh - 220px, 72dvh)",
              }}
            >
              <Menu
                mode="inline"
                style={{ width: "min(200px, 30%)", overflowY: "auto" }}
                selectedKeys={[section]}
                onClick={({ key }) => setSection(key)}
                items={tabs.map((key) => ({ key, label: label(key) }))}
              />
              <div style={{ flex: 1, minWidth: 0, overflow: "auto" }}>
                <div hidden={section !== "basic"}>
                  <Form.Item
                    name="name"
                    label={t("hub.templates.name")}
                    rules={[{ required: true, whitespace: true }]}
                  >
                    <Input maxLength={128} />
                  </Form.Item>
                  <Form.Item
                    name="description"
                    label={t("hub.templates.description")}
                  >
                    <Input.TextArea maxLength={1024} />
                  </Form.Item>
                  <Form.Item
                    name="language"
                    label={t("hub.templates.language")}
                    rules={[{ required: true }]}
                  >
                    <Select options={LANGUAGE_OPTIONS} />
                  </Form.Item>
                </div>
                <div hidden={section !== "prompt"}>
                  <Form.Item
                    name="prompt"
                    label={t("hub.templates.prompt")}
                    rules={[{ required: true, whitespace: true }]}
                  >
                    <Input.TextArea rows={6} maxLength={16000} />
                  </Form.Item>
                </div>
                <iframe
                  data-pane={section}
                  hidden={!tabs.slice(2).includes(section)}
                  title={label(section)}
                  style={{
                    border: 0,
                    width: "100%",
                    height: "100%",
                    verticalAlign: "top",
                  }}
                  src={window.location.pathname + "?templateDraft=" + draft}
                />
              </div>
            </div>
          )}
          {editing?.id && <p>{t("hub.templates.restart")}</p>}
        </Form>
      </Modal>
      <Modal
        open={!!target}
        title={t("hub.templates.assign") + " · " + target?.name}
        onCancel={() => setTarget(undefined)}
        confirmLoading={busy}
        okButtonProps={{ disabled: !users.length }}
        onOk={() =>
          submit("admin/grants", "PUT", {
            template_ids: [target?.id],
            user_ids: users,
          })
        }
      >
        <p>{t("hub.templates.warning")}</p>
        <Select
          style={{ width: "100%" }}
          mode="multiple"
          maxCount={500}
          optionFilterProp="label"
          value={users}
          onChange={setUsers}
          options={members.map((m) => ({
            value: m.user_id,
            label: m.username,
            disabled: target?.user_ids.includes(m.user_id),
          }))}
        />
      </Modal>
    </>
  );
}
