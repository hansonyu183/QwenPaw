import { useEffect, useState } from "react";
import { List, Switch } from "antd";
import {
  fetchPlugins,
  setPluginEnabled,
  type PluginInfo,
} from "@/api/modules/plugin";
import { useAppMessage } from "@/hooks/useAppMessage";
import type { useAssignments } from "../useAssignments";
export default function ManagedPlugins({
  items,
}: {
  items: NonNullable<ReturnType<typeof useAssignments>>;
}) {
  const [plugins, setPlugins] = useState<PluginInfo[]>([]);
  const { message } = useAppMessage();
  useEffect(() => {
    void fetchPlugins()
      .then(setPlugins)
      .catch((e) => message.error(e.message));
  }, [message]);
  return (
    <List
      dataSource={plugins.filter((p) => items["plugin/" + p.id])}
      renderItem={(p) => (
        <List.Item
          extra={
            <Switch
              aria-label={p.name}
              disabled={items["plugin/" + p.id].mode !== "allowed"}
              checked={p.enabled}
              onChange={async (enabled) => {
                try {
                  await setPluginEnabled(p.id, enabled);
                  setPlugins(await fetchPlugins());
                } catch (e) {
                  message.error((e as Error).message);
                }
              }}
            />
          }
        >
          <List.Item.Meta title={p.name} description={p.description} />
        </List.Item>
      )}
    />
  );
}
