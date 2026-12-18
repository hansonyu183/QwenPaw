import { useCallback, useEffect, useState } from "react";
import {
  App,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Table,
  AutoComplete,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  governanceRequest as request,
  type ManagedModel,
} from "@/api/modules/hubGovernance";

type Mode = "required" | "allowed" | "forbidden";
export type Policy = {
  model_ids?: string[];
  default_model_id?: string;
  token_limit?: number;
  capabilities?: Record<string, Mode>;
};
type Definition = {
  parameters?: Record<string, unknown>;
  service?: Record<string, unknown>;
  content?: string;
};
type Catalog = {
  items: Record<string, Definition>;
  skills: string[];
  tools: string[];
};
const endpoint = "admin/capabilities";

function useCatalog() {
  const { message } = App.useApp();
  const [catalog, set] = useState<Catalog>();
  const load = useCallback(
    () =>
      request<Catalog>(endpoint)
        .then(set)
        .catch((e) => message.error(e.message)),
    [message],
  );
  useEffect(() => {
    void load();
  }, [load]);
  return { catalog, load };
}

export function PolicyFields() {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { catalog } = useCatalog();
  const [models, setModels] = useState<ManagedModel[]>([]);
  const form = Form.useFormInstance();
  const ids = Form.useWatch(["policy", "model_ids"], form) as
    | string[]
    | undefined;
  useEffect(() => {
    void request<ManagedModel[]>("admin/models")
      .then(setModels)
      .catch((e) => message.error(e.message));
  }, [message]);
  const options = models.map((m) => ({
    label: m.name,
    value: m.id,
    disabled: !m.enabled,
  }));
  return (
    <>
      <Form.Item
        name={["policy", "model_ids"]}
        label={t("hub.capabilities.models")}
      >
        <Select
          mode="multiple"
          options={options}
          allowClear
          onChange={(values: string[]) => {
            if (
              !values.includes(
                form.getFieldValue(["policy", "default_model_id"]),
              )
            )
              form.setFieldValue(["policy", "default_model_id"], null);
          }}
        />
      </Form.Item>
      <Form.Item
        name={["policy", "default_model_id"]}
        label={t("hub.capabilities.defaultModel")}
      >
        <Select
          allowClear
          options={options.filter((m) => ids?.includes(m.value))}
        />
      </Form.Item>
      <Form.Item
        name={["policy", "token_limit"]}
        label={t("hub.capabilities.limit")}
      >
        <InputNumber min={0} precision={0} style={{ width: "100%" }} />
      </Form.Item>
      {Object.keys(catalog?.items ?? {}).map((key) => (
        <Form.Item key={key} name={["policy", "capabilities", key]} label={key}>
          <Select
            placeholder={t("hub.capabilities.forbidden")}
            options={["required", "allowed", "forbidden"].map((value) => ({
              value,
              label: t("hub.capabilities." + value),
            }))}
          />
        </Form.Item>
      ))}
    </>
  );
}

type Editor = { kind: string; name: string; source?: string; archive?: string };
export default function Capabilities() {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const { catalog, load } = useCatalog();
  const [editing, setEditing] = useState<Editor>();
  const [busy, setBusy] = useState(false);
  const [form] = Form.useForm<Editor>();
  const kind = Form.useWatch("kind", form) ?? editing?.kind;
  const archive = Form.useWatch("archive", form);
  const keys = Object.keys(catalog?.items ?? {});
  async function save(values: Editor) {
    setBusy(true);
    try {
      const { kind, name, source, archive } = values;
      const body = archive
        ? { archive }
        : kind === "skill"
        ? { content: source || undefined }
        : kind === "tool"
        ? { parameters: JSON.parse(source || "{}") }
        : { service: JSON.parse(source || "{}") };
      await request(
        endpoint + "/" + kind + "/" + encodeURIComponent(name),
        "PUT",
        body,
      );
      setEditing(undefined);
      message.success(t("hub.templates.saved"));
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      await load();
      setBusy(false);
    }
  }
  return (
    <>
      <Button
        type="primary"
        onClick={() => setEditing({ kind: "skill", name: "" })}
      >
        {t("hub.capabilities.new")}
      </Button>
      <p>{t("hub.templates.restart")}</p>
      <Table
        dataSource={keys}
        rowKey={(key) => key}
        columns={[
          { title: t("hub.capabilities.title"), render: (_, key) => key },
          {
            title: t("hub.templates.actions"),
            render: (_, key) => (
              <Button
                onClick={() => {
                  const [kind, name] = key.split("/");
                  const item = catalog!.items[key];
                  setEditing({
                    kind,
                    name,
                    source:
                      item.content ??
                      JSON.stringify(item.service ?? item.parameters, null, 2),
                  });
                }}
              >
                {t("hub.templates.edit")}
              </Button>
            ),
          },
        ]}
      />
      <Modal
        destroyOnHidden
        open={!!editing}
        title={t("hub.capabilities.title")}
        onCancel={() => setEditing(undefined)}
        onOk={() => form.submit()}
        confirmLoading={busy}
        okButtonProps={{ disabled: busy }}
      >
        <Form
          form={form}
          preserve={false}
          initialValues={editing}
          layout="vertical"
          onFinish={save}
        >
          <Form.Item name="kind" label={t("hub.capabilities.kind")}>
            <Select
              disabled={!!editing?.name}
              options={["skill", "tool", "mcp", "plugin"].map((value) => ({
                value,
                label: t("hub.capabilities." + value),
              }))}
              onChange={() =>
                form.setFieldsValue({
                  name: "",
                  source: undefined,
                  archive: undefined,
                })
              }
            />
          </Form.Item>
          <Form.Item
            name="name"
            label={t("hub.templates.name")}
            rules={[
              { required: true, pattern: /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$/ },
            ]}
          >
            <AutoComplete
              disabled={!!editing?.name}
              options={(kind === "skill"
                ? catalog?.skills
                : kind === "tool"
                ? catalog?.tools
                : []
              )?.map((value) => ({ value }))}
              filterOption={(q, option) => !!option?.value.includes(q)}
            />
          </Form.Item>
          {kind !== "plugin" && (
            <Form.Item
              name="source"
              label={t("hub.capabilities." + kind + "Source")}
            >
              <Input.TextArea
                disabled={!!archive}
                rows={7}
                placeholder={
                  kind === "mcp"
                    ? '{"command":"example","args":[],"credentials":["API_TOKEN"]}'
                    : kind === "tool"
                    ? '{"file_path":"SOUL.md"}'
                    : "SKILL.md"
                }
              />
            </Form.Item>
          )}
          {(kind === "skill" || kind === "plugin") && (
            <Form.Item
              label={kind === "skill" ? "SKILL.md / ZIP" : "plugin.zip"}
              name="archive"
              required={kind === "plugin"}
              rules={[{ required: kind === "plugin" }]}
              getValueProps={() => ({})}
              getValueFromEvent={() => undefined}
            >
              <input
                key={kind}
                type="file"
                accept={kind === "skill" ? ".md,.zip" : ".zip"}
                onChange={async (e) => {
                  const file = e.target.files?.[0];
                  if (!file) return;
                  setBusy(true);
                  try {
                    if (
                      kind === "skill" &&
                      file.name.toLowerCase().endsWith(".md")
                    ) {
                      form.setFieldValue("source", await file.text());
                    } else {
                      const data = await new Promise<string>(
                        (resolve, reject) => {
                          const reader = new FileReader();
                          reader.onload = () =>
                            resolve(String(reader.result).split(",")[1]);
                          reader.onerror = () => reject(reader.error);
                          reader.readAsDataURL(file);
                        },
                      );
                      form.setFieldValue("archive", data);
                    }
                  } catch (error) {
                    message.error((error as Error).message);
                  } finally {
                    setBusy(false);
                  }
                }}
              />
            </Form.Item>
          )}
        </Form>
      </Modal>
    </>
  );
}
