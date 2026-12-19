import { useCallback, useEffect, useState } from "react";
import { App } from "antd";
import { governanceRequest as request } from "@/api/modules/hubGovernance";
import type { Policy } from "./Capabilities";

export const endpoint = "admin/templates";
export type Fields = {
  name: string;
  description: string;
  language: string;
  prompt: string;
  is_default: boolean;
  policy?: Policy;
};
export type Template = Fields & {
  id: string;
  user_ids: string[];
};

export function useTemplates() {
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
