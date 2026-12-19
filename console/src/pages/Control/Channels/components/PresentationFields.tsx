import { Form, Input, Switch } from "antd";
import { useTranslation } from "react-i18next";
import { NumberSlider } from "@/components/interaction/NumberSlider";
import styles from "../index.module.less";

export function PresentationFields({
  activeKey,
}: {
  activeKey: string | null;
}) {
  const { t } = useTranslation();
  const showToolCalls = Form.useWatch("show_tool_calls") ?? true;
  const showToolResults = Form.useWatch("show_tool_results") ?? true;
  const streamingEnabled = Form.useWatch("streaming_enabled") ?? false;
  return (
    <div className={styles.presentationGrid}>
      {activeKey !== "voice" && (
        <Form.Item name="bot_prefix" label={t("channels.botPrefix")}>
          <Input placeholder="@bot" />
        </Form.Item>
      )}
      <>
        <Form.Item
          name="show_tool_calls"
          label={t("channels.showToolCalls")}
          valuePropName="checked"
          tooltip={t("channels.showToolCallsTooltip")}
        >
          <Switch />
        </Form.Item>
        {showToolCalls && (
          <Form.Item
            name="tool_call_max_length"
            label={t("channels.toolCallMaxLength")}
            tooltip={t("channels.toolMaxLengthTooltip")}
          >
            <NumberSlider
              min={0}
              max={2000}
              label={t("channels.toolCallMaxLength")}
            />
          </Form.Item>
        )}
        <Form.Item
          name="show_tool_results"
          label={t("channels.showToolResults")}
          valuePropName="checked"
          tooltip={t("channels.showToolResultsTooltip")}
        >
          <Switch />
        </Form.Item>
        {showToolResults && (
          <Form.Item
            name="tool_result_max_length"
            label={t("channels.toolResultMaxLength")}
            tooltip={t("channels.toolMaxLengthTooltip")}
          >
            <NumberSlider
              min={0}
              max={2000}
              label={t("channels.toolResultMaxLength")}
            />
          </Form.Item>
        )}
        {activeKey !== "console" && (
          <Form.Item
            name="show_thinking"
            label={t("channels.showThinking")}
            valuePropName="checked"
            tooltip={t("channels.showThinkingTooltip")}
          >
            <Switch />
          </Form.Item>
        )}
      </>
      {(activeKey === "wecom" ||
        activeKey === "telegram" ||
        activeKey === "dingtalk" ||
        activeKey === "feishu" ||
        activeKey === "qq" ||
        activeKey === "discord" ||
        activeKey === "slack" ||
        activeKey === "matrix" ||
        activeKey === "xiaoyi") && (
        <>
          <Form.Item
            name="streaming_enabled"
            label={t("channels.streamingEnabled")}
            valuePropName="checked"
            tooltip={
              activeKey === "dingtalk"
                ? t("channels.streamingEnabledDingtalkHint")
                : activeKey === "feishu"
                ? t("channels.streamingEnabledFeishuHint")
                : activeKey === "qq"
                ? t("channels.streamingEnabledQQHint")
                : undefined
            }
          >
            <Switch />
          </Form.Item>
          {activeKey === "feishu" && streamingEnabled && (
            <Form.Item
              name="auto_collapse_thinking"
              label={t("channels.autoCollapseThinking")}
              valuePropName="checked"
              tooltip={t("channels.autoCollapseThinkingTooltip")}
            >
              <Switch />
            </Form.Item>
          )}
        </>
      )}
    </div>
  );
}

export function MessageBehavior({ activeKey }: { activeKey: string | null }) {
  const { t } = useTranslation();
  return (
    <>
      {" "}
      {activeKey === "feishu" && (
        <Form.Item
          name="ignore_mention_all"
          label={t("channels.ignoreMentionAll")}
          valuePropName="checked"
          tooltip={t("channels.ignoreMentionAllTooltip")}
        >
          <Switch />
        </Form.Item>
      )}
      {activeKey !== "console" && (
        <Form.Item
          className={styles.noTextDebounceItem}
          name="no_text_debounce"
          label={t("channels.noTextDebounce")}
          valuePropName="checked"
          tooltip={t("channels.noTextDebounceTooltip")}
        >
          <Switch />
        </Form.Item>
      )}
    </>
  );
}
