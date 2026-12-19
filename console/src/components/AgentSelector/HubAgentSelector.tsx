import { useContext, useState } from "react";
import { Dropdown } from "antd";
import { Bot, ChevronDown } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import { HubDirectoryContext } from "@/contexts/HubModeContext";
import { hubApi } from "@/api/modules/hub";
import { hubAgentId } from "@/api/hubAgent";
import { switchHubAgent } from "@/utils/navigationMode";
import { useAppMessage } from "@/hooks/useAppMessage";

export default function HubAgentSelector({
  collapsed = false,
}: {
  collapsed?: boolean;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { message } = useAppMessage();
  const [directory, setDirectory] = useState(useContext(HubDirectoryContext));
  const current = hubAgentId;
  const agents = directory?.agents ?? [];
  const selected = agents.find((a) => a.runtime_id === current);
  return (
    <Dropdown
      trigger={["click"]}
      onOpenChange={(open) => {
        if (open)
          void hubApi
            .listAgents()
            .then(setDirectory)
            .catch((e) => message.error(e.message));
      }}
      menu={{
        selectable: true,
        selectedKeys: current ? [current] : [],
        items: [
          ...agents.map((a) => ({
            key: a.runtime_id,
            label: a.name + " · " + a.template_name,
            disabled: !a.enabled || !a.authorized,
            onClick: () => switchHubAgent(a.runtime_id),
          })),
          { type: "divider" },
          {
            key: "manage",
            label: t("agent.management"),
            onClick: () => navigate("/agents"),
          },
        ],
      }}
    >
      <button
        type="button"
        aria-label={t("agent.selectAgent")}
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
          maxWidth: "100%",
          background: "transparent",
          color: "inherit",
          border: 0,
          cursor: "pointer",
        }}
      >
        <Bot size={17} style={{ flexShrink: 0 }} />
        {!collapsed && (
          <>
            <span
              style={{
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {selected?.name ?? t("agent.selectAgent")}
            </span>
            <ChevronDown size={14} />
          </>
        )}
      </button>
    </Dropdown>
  );
}
