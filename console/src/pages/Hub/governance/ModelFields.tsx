import { useEffect, useState } from "react";
import { App, Form, InputNumber, Select } from "antd";
import { useTranslation } from "react-i18next";
import {
  governanceRequest as request,
  type ManagedModel,
} from "@/api/modules/hubGovernance";
export type Policy = {
  model_ids?: string[];
  default_model_id?: string;
  token_limit?: number;
};
export function ModelFields() {
  const { t } = useTranslation();
  const { message } = App.useApp();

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
    </>
  );
}
