import { useCallback, useEffect, useState } from "react";
import { App } from "antd";
import { governanceRequest as request } from "@/api/modules/hubGovernance";

export const resourcesPath = "admin/resources";
export const kinds = {
  plugins: "plugin",
  channels: "channel",
  skills: "skill",
  tools: "tool",
  mcp: "mcp",
} as const;
export type ResourceSection = keyof typeof kinds;

export interface Definition {
  description?: string;
  parameters?: string[];
  config?: Record<string, unknown>;
  auth?: "none" | "user" | "platform";
  tools?: string[];
  dependencies?: string[];
  service?: {
    transport: string;
    url?: string;
    command?: string;
    args?: string[];
  };
}
export interface Resource {
  id: string;
  key: string;
  revision: string;
  enabled: boolean;
  global_enabled: boolean;
  definition: Definition;
  templates: { id: string; name: string }[];
  user_count: number;
  agent_count: number;
  restarts: string[];
  configured: boolean;
  admin_page?: boolean;
  credential_page?: boolean;
}
export interface Grant {
  revision: string;
  enabled: boolean;
  allowed_tools?: string[];
  config?: Record<string, unknown>;
  async_execution?: boolean;
  preload?: boolean;
  channels?: string[];
}
export type Grants = Record<string, Grant>;

export function useResources() {
  const { message } = App.useApp();
  const [resources, setResources] = useState<Resource[]>([]);
  const load = useCallback(
    () =>
      request<Resource[]>(resourcesPath)
        .then(setResources)
        .catch((e) => message.error(e.message)),
    [message],
  );
  useEffect(() => {
    void load();
  }, [load]);
  return { resources, load };
}

export function matches(item: Resource, query: string) {
  return [item.key, item.id, item.definition.description]
    .join(" ")
    .toLowerCase()
    .includes(query.trim().toLowerCase());
}
