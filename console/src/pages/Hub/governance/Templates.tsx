import MemberPolicy from "./MemberPolicy";
import { LANGUAGE_OPTIONS } from "@/constants/agentLanguages";
import { useCallback, useEffect, useState } from "react";
import {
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
import {
  governanceRequest as request,
  type UsageReport,
} from "../../../api/modules/hubGovernance";

import { PolicyFields, type Policy } from "./Capabilities";
const endpoint = "admin/templates";
type Fields = {
  name: string;
  description: string;
  language: string;
  prompt: string;
  is_default: boolean;
  policy?: Policy;
};
type Template = Fields & {
  id: string;
  user_ids: string[];
  sync?: Record<string, string>;
};

function useTemplates() {
  const [templates, setTemplates] = useState<Template[]>([]);
  const { message } = App.useApp();
  const load = useCallback(
    () =>
      request<Template[]>(endpoint)
        .then(setTemplates)
        .catch((e) => message.error(e.message)),
    [message],
  );
  useEffect(() => {
    void load();
  }, [load]);
  return { templates, load };
}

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

export default function Templates({
  members,
}: {
  members: UsageReport["members"];
}) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { templates, load } = useTemplates();
  const [editing, setEditing] = useState<Partial<Template>>();
  const [target, setTarget] = useState<Template>();
  const [users, setUsers] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [form] = Form.useForm<Fields>();
  const submit = async (path: string, method: string, body?: unknown) => {
    setBusy(true);
    try {
      await request(path, method, body);
      setEditing(undefined);
      setTarget(undefined);
      message.success(t("hub.templates.saved"));
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      await load();
      setBusy(false);
    }
  };
  const names = new Map(members.map((m) => [m.user_id, m.username]));
  return (
    <>
      <Button type="primary" onClick={() => setEditing({ language: "zh" })}>
        {t("hub.templates.create")}
      </Button>
      <Table<Template>
        rowKey="id"
        dataSource={templates}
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
            render: (_, item) =>
              item.user_ids.map((id) => (
                <Space key={id}>
                  <MemberPolicy
                    uid={id}
                    name={names.get(id) ?? id}
                    onChange={load}
                  />
                  {item.sync?.[id] && (
                    <Tag
                      color={item.sync[id] === "failed" ? "error" : "default"}
                    >
                      {t("hub.templates." + item.sync[id])}
                    </Tag>
                  )}
                </Space>
              )),
          },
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
                <Button onClick={() => setEditing(item)}>
                  {t("hub.templates.edit")}
                </Button>
                <Button
                  onClick={() =>
                    setEditing({
                      description: item.description,
                      language: item.language,
                      prompt: item.prompt,
                      policy: item.policy,
                      name: item.name + " " + t("hub.templates.copy"),
                    })
                  }
                >
                  {t("hub.templates.copy")}
                </Button>
                <Popconfirm
                  title={t("hub.templates.confirmDelete", { name: item.name })}
                  onConfirm={() => submit(endpoint + "/" + item.id, "DELETE")}
                >
                  <Button
                    danger
                    disabled={busy || item.is_default || !!item.user_ids.length}
                  >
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
        onCancel={() => setEditing(undefined)}
        title={t(editing?.id ? "hub.templates.edit" : "hub.templates.create")}
        onOk={() => form.submit()}
        confirmLoading={busy}
      >
        <Form
          form={form}
          preserve={false}
          layout="vertical"
          initialValues={editing}
          onFinish={(values) =>
            submit(
              editing?.id ? endpoint + "/" + editing.id : endpoint,
              editing?.id ? "PUT" : "POST",
              {
                ...values,
                policy: {
                  ...values.policy,
                  capabilities:
                    values.policy?.capabilities ??
                    editing?.policy?.capabilities,
                },
              },
            )
          }
        >
          <Form.Item
            name="name"
            label={t("hub.templates.name")}
            rules={[{ required: true, whitespace: true }]}
          >
            <Input maxLength={128} />
          </Form.Item>
          <Form.Item name="description" label={t("hub.templates.description")}>
            <Input.TextArea maxLength={1024} />
          </Form.Item>
          <Form.Item
            name="language"
            label={t("hub.templates.language")}
            rules={[{ required: true }]}
          >
            <Select options={LANGUAGE_OPTIONS} />
          </Form.Item>
          <Form.Item
            name="prompt"
            label={t("hub.templates.prompt")}
            rules={[{ required: true, whitespace: true }]}
          >
            <Input.TextArea rows={6} maxLength={16000} />
          </Form.Item>
          <PolicyFields />
          {editing?.id && <p>{t("hub.templates.restart")}</p>}
          <Form.Item name="is_default" valuePropName="checked">
            <Checkbox disabled={editing?.is_default}>
              {t("hub.templates.default")}
            </Checkbox>
          </Form.Item>
        </Form>
      </Modal>
      <Modal
        open={!!target}
        title={t("hub.templates.assign") + " · " + target?.name}
        onCancel={() => setTarget(undefined)}
        confirmLoading={busy}
        okButtonProps={{ disabled: !users.length }}
        onOk={() =>
          submit(endpoint + "/assign", "PUT", {
            template_id: target?.id,
            user_ids: users,
          })
        }
      >
        <p>
          {t("hub.templates.warning")} {t("hub.templates.restart")}
        </p>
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
