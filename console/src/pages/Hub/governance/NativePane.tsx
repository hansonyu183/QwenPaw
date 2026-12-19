import { lazy, Suspense } from "react";
import { App, Spin, ConfigProvider, theme } from "antd";
import { useTheme } from "@/contexts/ThemeContext";
import { useTranslation } from "react-i18next";
import { useUiLocale } from "@/hooks/useUiLocale";
import { MemoryRouter } from "react-router-dom";
const Skills = lazy(() => import("../../Agent/Skills"));
const Channels = lazy(() => import("../../Control/Channels"));

const PluginManager = lazy(() => import("../../Settings/PluginManager"));

export default function NativePane() {
  const pane = new URLSearchParams(window.location.search).get("pane");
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
          style={{
            height: "100dvh",
            overflow: "auto",
            overscrollBehavior: "contain",
          }}
        >
          <Suspense fallback={<Spin />}>
            {pane === "channels" && <Channels />}
            {pane === "skills" && <Skills />}
            {pane === "plugins" && <PluginManager draft />}
          </Suspense>
        </App>
      </ConfigProvider>
    </MemoryRouter>
  );
}
