import { useContext, useEffect, useState } from "react";
import { HubModeContext } from "@/contexts/HubModeContext";
import { request } from "@/api/request";
import { message } from "antd";

type Mode = { mode: "allowed" | "required" };
type Assignments = Record<string, Mode> &
  Record<
    `mcp/${string}`,
    Mode & { field: "env" | "headers"; credentials: string[] }
  >;
export function useAssignments() {
  const hub = useContext(HubModeContext);
  const [items, setItems] = useState<Assignments>({});
  useEffect(() => {
    if (hub)
      void request<Assignments>("/tools/assignments")
        .then(setItems)
        .catch((e) => message.error(e.message));
  }, [hub]);
  return hub ? items : null;
}
