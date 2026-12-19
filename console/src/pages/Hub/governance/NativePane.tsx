import { lazy, Suspense, useSyncExternalStore } from "react";
import { App, Spin, ConfigProvider, theme } from "antd";
import { useTheme } from "@/contexts/ThemeContext";
import { useTranslation } from "react-i18next";
import { useUiLocale } from "@/hooks/useUiLocale";
import { MemoryRouter } from "react-router-dom";
const Skills = lazy(() => import("../../Agent/Skills"));
const Tools = lazy(() => import("../../Agent/Tools"));
const MCP = lazy(() => import("../../Agent/MCP"));
const Channels = lazy(() => import("../../Control/Channels"));

// Observe the owning frame so switching sections never navigates the draft.
function subscribePane(notify: () => void) {
  const frame = window.frameElement;
  if (!frame) return () => {};
  const observer = new MutationObserver(notify);
  observer.observe(frame, { attributeFilter: ["data-pane"] });
  return () => observer.disconnect();
}

function currentPane() {
  return (
    window.frameElement?.getAttribute("data-pane") ??
    new URLSearchParams(window.location.search).get("pane")
  );
}

export default function NativePane() {
  const pane = useSyncExternalStore(subscribePane, currentPane);
  const { isDark } = useTheme();
  const { i18n } = useTranslation();
  const locale = useUiLocale(i18n.language);
  return (
    <MemoryRouter>
      <ConfigProvider
        locale={locale}
        theme={{
          algorithm: isDark ? theme.darkAlgorithm : theme.defaultAlgorithm,
        }}
      >
        <App
          key={pane}
          style={{
            height: "100dvh",
            overflow: "auto",
            overscrollBehavior: "contain",
          }}
        >
          <Suspense fallback={<Spin />}>
            {pane === "channels" && <Channels />}
            {pane === "skills" && <Skills />}
            {pane === "tools" && <Tools />}
            {pane === "mcp" && <MCP managementAvailable managementMounted />}
          </Suspense>
        </App>
      </ConfigProvider>
    </MemoryRouter>
  );
}
