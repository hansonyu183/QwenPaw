import { useState } from "react";
import {
  Checkbox,
  Flex,
  Form,
  Input,
  InputNumber,
  Select,
  Switch,
  Tag,
} from "antd";
import { useTranslation } from "react-i18next";
import {
  kinds,
  matches,
  useResources,
  type ResourceSection,
  type Resource,
  type Grants,
  type Grant,
} from "./resources";
import {
  PresentationFields,
  MessageBehavior,
} from "../../Control/Channels/components/PresentationFields";
import styles from "./governance.module.less";

function Parameters({
  item,
  grant,
  update,
}: {
  item: Resource;
  grant: Grant;
  update: (patch: Partial<Grant>) => void;
}) {
  return item.definition.parameters?.map((name) => {
    const fallback = item.definition.config?.[name];
    const value = grant.config?.[name];
    const change = (next: unknown) => {
      const config = { ...grant.config, [name]: next };
      if (next === undefined) delete config[name];
      update({ config });
    };
    if (typeof fallback === "boolean")
      return (
        <Select
          key={name}
          aria-label={name}
          allowClear
          placeholder={name + " · " + fallback}
          value={value === undefined ? undefined : String(value)}
          options={[{ value: "true" }, { value: "false" }]}
          onChange={(v) => change(v === undefined ? undefined : v === "true")}
        />
      );
    if (typeof fallback === "number")
      return (
        <InputNumber
          aria-label={name}
          key={name}
          addonBefore={name}
          placeholder={String(fallback)}
          value={value as number}
          onChange={(v) => change(v ?? undefined)}
        />
      );
    return (
      <Input
        aria-label={name}
        key={name}
        addonBefore={name}
        allowClear
        placeholder={String(fallback ?? "")}
        value={String(value ?? "")}
        onChange={(e) => change(e.target.value || undefined)}
      />
    );
  });
}

export default function TemplateGrants({
  section,
  value = {},
  onChange,
}: {
  section: string;
  value?: Grants;
  onChange?: (next: Grants) => void;
}) {
  const { t } = useTranslation();
  const { resources } = useResources();
  const [queries, setQueries] = useState<Record<string, string>>({});
  const query = queries[section] ?? "";
  const channels = resources
    .filter((r) => r.enabled && r.key.startsWith("channel/"))
    .map((r) => r.key.slice(8));
  const kind = kinds[section as ResourceSection];
  if (!kind) return null;
  return (
    <Flex vertical gap={12}>
      <Input
        type="search"
        allowClear
        placeholder={t("common.search")}
        value={query}
        onChange={(e) => setQueries({ ...queries, [section]: e.target.value })}
      />
      {resources
        .filter(
          (item) => item.key.startsWith(kind + "/") && matches(item, query),
        )
        .map((item) => {
          const grant = value[item.id];
          function update(patch: Partial<Grant>) {
            onChange?.({ ...value, [item.id]: { ...grant, ...patch } });
          }
          return (
            <div key={item.id} className={styles.card}>
              <Flex align="center" justify="space-between" wrap gap={8}>
                <Checkbox
                  checked={!!grant}
                  disabled={!item.enabled && !grant}
                  onChange={({ target }) => {
                    const next = { ...value };
                    if (target.checked)
                      next[item.id] = {
                        revision: item.revision,
                        enabled: true,
                        ...(kind === "mcp" && { allowed_tools: [] }),
                      };
                    else delete next[item.id];
                    onChange?.(next);
                  }}
                >
                  {item.key}
                </Checkbox>
                {!item.enabled && <Tag>{t("common.disabled")}</Tag>}
                {grant && (
                  <Switch
                    aria-label={t("common.enable")}
                    disabled={!item.enabled || item.key === "channel/console"}
                    checked={grant.enabled}
                    onChange={(enabled) => update({ enabled })}
                  />
                )}
              </Flex>
              <p>
                {[item.definition.description, item.id]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
              {grant && item.enabled && (
                <>
                  {kind === "mcp" && !item.definition.tools?.length && (
                    <p>{t("mcp.noTools")}</p>
                  )}
                  {kind === "mcp" && (
                    <Checkbox.Group
                      options={item.definition.tools}
                      value={grant.allowed_tools ?? []}
                      onChange={(allowed_tools) => update({ allowed_tools })}
                    />
                  )}
                  {kind === "channel" && (
                    <Form
                      component={false}
                      name={item.id}
                      initialValues={{
                        show_tool_calls: true,
                        show_tool_results: true,
                        show_thinking: true,
                        tool_call_max_length: 200,
                        tool_result_max_length: 500,
                        no_text_debounce: true,
                        ...grant,
                      }}
                      onValuesChange={update}
                    >
                      <PresentationFields activeKey={item.key.slice(8)} />
                      <MessageBehavior activeKey={item.key.slice(8)} />
                    </Form>
                  )}
                  {kind === "tool" && (
                    <Checkbox
                      checked={!!grant.async_execution}
                      onChange={(e) =>
                        update({ async_execution: e.target.checked })
                      }
                    >
                      {t("tools.asyncExecution")}
                    </Checkbox>
                  )}
                  {kind === "skill" && (
                    <>
                      <Checkbox
                        checked={!!grant.preload}
                        onChange={(e) => update({ preload: e.target.checked })}
                      >
                        {t("skills.preload")}
                      </Checkbox>
                      <Select
                        mode="multiple"
                        aria-label={t("nav.channels")}
                        options={["all", ...channels].map((value) => ({
                          value,
                        }))}
                        value={grant.channels ?? ["all"]}
                        onChange={(values) =>
                          update({
                            channels:
                              values[values.length - 1] === "all"
                                ? ["all"]
                                : values.filter((v) => v !== "all"),
                          })
                        }
                      />
                    </>
                  )}
                  <Parameters item={item} grant={grant} update={update} />
                </>
              )}
            </div>
          );
        })}
    </Flex>
  );
}
