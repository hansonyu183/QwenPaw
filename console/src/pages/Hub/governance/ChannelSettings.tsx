import { Button, Form } from "antd";
import { useTranslation } from "react-i18next";
import { presentationDefaults } from "../../Control/Channels/components/channelConfig";
import {
  PresentationFields,
  MessageBehavior,
} from "../../Control/Channels/components/PresentationFields";
import type { Resource } from "./resources";

export function ChannelSettings({
  item,
  inherited,
  value = {},
  onChange,
}: {
  item: Resource;
  inherited?: Record<string, unknown>;
  value?: Record<string, unknown>;
  onChange?: (value: Record<string, unknown>) => void;
}) {
  const { t } = useTranslation();
  const [form] = Form.useForm();
  const channel = item.key.slice(8);
  const defaults = {
    ...presentationDefaults,
    no_text_debounce: true,
    streaming_enabled: false,
    ignore_mention_all: false,
    auto_collapse_thinking: false,
    ...inherited,
  };
  return (
    <Form
      component={false}
      name={item.id}
      form={form}
      initialValues={{ ...defaults, ...value }}
      onValuesChange={(patch) => onChange?.({ ...value, ...patch })}
    >
      <PresentationFields activeKey={channel} />
      <MessageBehavior activeKey={channel} />
      <Button
        size="small"
        disabled={!Object.keys(value).length}
        onClick={() => {
          form.setFieldsValue(defaults);
          onChange?.({});
        }}
      >
        {t(inherited ? "hub.environment.inherit" : "common.reset")}
      </Button>
    </Form>
  );
}
