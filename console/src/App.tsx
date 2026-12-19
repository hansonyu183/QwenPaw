import { createGlobalStyle } from "antd-style";
import {
  ConfigProvider,
  bailianDarkTheme,
  bailianTheme,
} from "@agentscope-ai/design";
import {
  App as AntdApp,
  ConfigProvider as AntdConfigProvider,
  theme as antdTheme,
} from "antd";
import type { ThemeConfig as AntThemeConfig } from "antd";
import { BrowserRouter, Routes, Route, Navigate } from "react-router-dom";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useTranslation } from "react-i18next";
import enUS from "antd/locale/en_US";
import { useUiLocale } from "./hooks/useUiLocale";
import { bindHubAgent, HUB_AGENT_KEY } from "./api/hubAgent";
import { HubModeContext, HubDirectoryContext } from "./contexts/HubModeContext";
import { useAgentStore } from "./stores/agentStore";
import MainLayout from "./layouts/MainLayout";
import { useTheme } from "./contexts/ThemeContext";
import { FontSizeProvider } from "./contexts/FontSizeContext";
import { PluginProvider } from "./plugins/PluginContext";
import { ApprovalProvider } from "./contexts/ApprovalContext";
import { DesktopUpdateProvider } from "./contexts/DesktopUpdateContext";
import { UpdateTakeoverGate } from "./components/UpdateTakeoverPage";
import { lazy } from "react";
import { ChunkRecoverySuspense } from "./components/ChunkRecoverySuspense";
import { lazyImportWithRetry } from "./utils/lazyWithRetry";
import {
  addRouterBasename,
  getLoginHref,
  getLoginPath,
  getRouterBasename,
  isOsPath,
} from "./utils/navigationMode";

const LoginPage = lazyImportWithRetry("./pages/Login/index");
const HubAgents = lazy(() => import("./pages/Hub/governance/HubAgents"));
const HubPage = lazyImportWithRetry("./pages/Hub/index");
// Desktop OS shell. Uses React.lazy (not lazyImportWithRetry, which only
// resolves the ./pages/** glob) so it can load from ./os/.
const DesktopOSPage = lazy(() => import("./os/DesktopOS"));
import { languageApi } from "./api/modules/language";
import { useUploadLimitStore } from "./stores/uploadLimitStore";
import BackendLoadingPage from "./tauri/BackendLoadingPage";
import {
  resolveAuthGate,
  resolveBackendInfo,
  type BackendInfo,
} from "./auth/gate";
import type { AuthStatusResponse } from "./api/modules/auth";
import { hubApi, type HubHealth, type HubDirectory } from "./api/modules/hub";
import { isTauri } from "@tauri-apps/api/core";
import { useDesktopTrayLabels } from "./tauri/useDesktopTrayLabels";
import { isDesktopTauriRuntime } from "./utils/openExternalLink";
import { interceptBlankLinkClicks } from "./utils/interceptBlankLinkClicks";
import { isSafeCssColor } from "./utils/chatThemeColor";
import {
  applyUiFontSizeToRoot,
  getUiFontScale,
  getUiFontSize,
  subscribeUiFontSize,
  UI_FONT_SIZE_DEFAULT,
} from "./utils/uiFontSizePreference";
import type { ThemeConfig } from "./api/modules/theme";
import "./styles/tokens.css";
import "./styles/layout.css";
import "./styles/form-override.css";
import "./styles/workspace.css";
import { PressFeedback } from "./components/interaction/PressFeedback";
import { AuthStatusProvider } from "./contexts/AuthStatusContext";
import { HostNavigation } from "./features/platform-web/HostNavigation";
import "katex/dist/katex.min.css";

export function getAppThemeToken(
  userTheme: ThemeConfig,
  isDark: boolean,
  fontSize: number = UI_FONT_SIZE_DEFAULT,
): NonNullable<AntThemeConfig["token"]> {
  // Grow control heights with the font size so text never outgrows its
  // control box. Clamp the multiplier at 1 so smaller sizes keep the shared
  // semantic control ladder (medium / small / large: 36 / 32 / 44).
  const controlScale = Math.max(1, fontSize / UI_FONT_SIZE_DEFAULT);
  return {
    colorPrimary:
      userTheme.dark?.accent && isDark
        ? userTheme.dark.accent
        : userTheme.accent ?? (isDark ? "#FF9D4D" : "#FF7F16"),
    borderRadius: 10,
    borderRadiusLG: 16,
    fontFamily:
      "system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif",
    fontSize,
    controlHeight: Math.round(36 * controlScale),
    controlHeightSM: Math.round(32 * controlScale),
    controlHeightLG: Math.round(44 * controlScale),
    ...(userTheme.radius
      ? { borderRadius: Number.parseFloat(userTheme.radius) }
      : {}),
  };
}

type AppComponentTokens = NonNullable<AntThemeConfig["components"]>;

/**
 * Spark pins the modal title size outside Ant's font token. Scale it here so
 * portalled modals and confirm dialogs follow the console font size too; at
 * the default size Spark's value passes through unchanged.
 */
export function getAppComponentTokens(
  base: AppComponentTokens = {},
  fontSize: number = UI_FONT_SIZE_DEFAULT,
): AppComponentTokens {
  const titleFontSize = base.Modal?.titleFontSize;
  if (titleFontSize === undefined) return base;
  return {
    ...base,
    Modal: {
      ...base.Modal,
      titleFontSize: titleFontSize * getUiFontScale(fontSize),
    },
  };
}

const GlobalStyle = createGlobalStyle`
* {
  margin: 0;
  box-sizing: border-box;
}
`;

function AuthGuard({
  children,
  authStatus,
  useHardRedirect = false,
  loadingFallback,
}: {
  children: React.ReactNode;
  authStatus: AuthStatusResponse;
  useHardRedirect?: boolean;
  loadingFallback?: React.ReactNode;
}) {
  const [status, setStatus] = useState<
    "loading" | "auth-required" | "ok" | "error"
  >("loading");
  const [errorMessage, setErrorMessage] = useState("");
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setStatus("loading");
    setErrorMessage("");
    resolveAuthGate(authStatus)
      .then((nextStatus) => {
        if (!cancelled) setStatus(nextStatus);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setErrorMessage(
          error instanceof Error ? error.message : "Authentication failed",
        );
        setStatus("error");
      });
    return () => {
      cancelled = true;
    };
  }, [authStatus, retryKey]);

  if (status === "loading") {
    return <>{loadingFallback}</>;
  }
  if (status === "error") {
    return (
      <BackendLoadingPage
        status="error"
        elapsed={0}
        totalSec={1}
        errorMessage={errorMessage}
        onRetry={() => setRetryKey((current) => current + 1)}
      />
    );
  }
  if (status === "auth-required") {
    const loginTo = getLoginPath(window.location);
    if (useHardRedirect) {
      // The OS shell renders outside a Router, so <Navigate> is unavailable.
      window.location.replace(getLoginHref(window.location));
      return null;
    }
    return <Navigate to={loginTo} replace />;
  }
  return <>{children}</>;
}

export function RuntimeAvailabilityGuard({
  children,
  enabled,
}: {
  children: React.ReactNode;
  enabled: boolean;
}) {
  const { t } = useTranslation();
  const directory = useRef<HubDirectory>();
  const [manage, setManage] = useState(false);
  const [health, setHealth] = useState<HubHealth | null>(null);
  const [errorMessage, setErrorMessage] = useState("");
  const [restarting, setRestarting] = useState(false);
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    setHealth(null);
    setErrorMessage("");
    (directory.current
      ? Promise.resolve(directory.current)
      : hubApi.listAgents()
    )
      .then((next) => {
        if (cancelled) return;
        const selected = sessionStorage.getItem(HUB_AGENT_KEY);
        const available = next.agents.filter((a) => a.enabled && a.authorized);
        const agent =
          available.find((a) => a.runtime_id === selected) ?? available[0];
        bindHubAgent(agent?.runtime_id);
        directory.current = next;
        return hubApi.getHealth();
      })
      .then((nextHealth) => {
        if (!cancelled && nextHealth) setHealth(nextHealth);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setErrorMessage(
          error instanceof Error
            ? error.message
            : "Runtime security preflight failed",
        );
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, retryKey]);

  useEffect(() => {
    if (
      !enabled ||
      !health?.runtime_available ||
      health.runtime_desired_state === "stopped" ||
      !["created", "starting", "stopped"].includes(health.runtime_state || "")
    ) {
      return;
    }
    const timeoutId = window.setTimeout(
      () => setRetryKey((current) => current + 1),
      1000,
    );
    return () => window.clearTimeout(timeoutId);
  }, [enabled, health]);

  const restartRuntime = async () => {
    setRestarting(true);
    setHealth(null);
    setErrorMessage("");
    try {
      await hubApi.restartOwnRuntime();
      setRetryKey((current) => current + 1);
    } catch (error: unknown) {
      setErrorMessage(
        error instanceof Error ? error.message : "Runtime restart failed",
      );
    } finally {
      setRestarting(false);
    }
  };

  useEffect(() => {
    if (!enabled || !health || health.runtime_available) return;
    window.location.replace(
      addRouterBasename(window.location.pathname, "/hub/admin"),
    );
  }, [enabled, health]);

  if (!enabled) return <>{children}</>;
  if (!health && !errorMessage) {
    return (
      <BackendLoadingPage
        status="checking"
        elapsed={0}
        totalSec={1}
        statusText={t("startup.starting")}
        showRetry={false}
      />
    );
  }
  if (manage || (health?.runtime_available && !health.runtime_state)) {
    return (
      <ChunkRecoverySuspense fallback={null}>
        <HubAgents withoutRuntime />
      </ChunkRecoverySuspense>
    );
  }
  const manageButton = (
    <button
      type="button"
      onClick={() => setManage(true)}
      style={{ position: "fixed", right: 20, top: 20, zIndex: 1 }}
    >
      {t("agent.management")}
    </button>
  );

  const stopped = health?.runtime_desired_state === "stopped";
  if (
    stopped ||
    (health?.runtime_available && health.runtime_state === "failed")
  ) {
    const ownerCanStart =
      !stopped || health.runtime_start_policy === "owner_allowed";
    return (
      <>
        {manageButton}
        <BackendLoadingPage
          status="error"
          elapsed={0}
          totalSec={1}
          statusText={
            stopped
              ? t(
                  ownerCanStart
                    ? "account.runtimeStoppedTitle"
                    : "account.runtimeDisabledTitle",
                )
              : undefined
          }
          hintText={
            stopped
              ? t(
                  ownerCanStart
                    ? "account.runtimeStoppedDescription"
                    : "account.runtimeDisabledDescription",
                )
              : undefined
          }
          errorMessage={health.runtime_last_error || errorMessage}
          onRetry={restartRuntime}
          retryLabel={
            restarting
              ? t("account.runtimeRestarting")
              : t("account.runtimeRestart")
          }
          showRetry={ownerCanStart}
          retryDisabled={restarting}
        />
      </>
    );
  }
  if (health?.runtime_available && health.runtime_state === "running") {
    return (
      <HubDirectoryContext.Provider value={directory.current}>
        {children}
      </HubDirectoryContext.Provider>
    );
  }

  if (health?.runtime_available) {
    return (
      <BackendLoadingPage
        status="checking"
        elapsed={0}
        totalSec={1}
        statusText={t("startup.starting")}
        showRetry={false}
      />
    );
  }

  if (health) return null;

  return (
    <>
      {manageButton}
      <BackendLoadingPage
        status="error"
        elapsed={0}
        totalSec={1}
        errorMessage={errorMessage}
        onRetry={() => {
          directory.current = undefined;
          setRetryKey((current) => current + 1);
        }}
      />
    </>
  );
}

function AppInner({
  backendInfo,
  loadingFallback,
}: {
  backendInfo: BackendInfo;
  loadingFallback?: React.ReactNode;
}) {
  useDesktopTrayLabels();
  const hubMode = backendInfo.mode === "hub";
  useEffect(() => {
    if (hubMode && useAgentStore.getState().selectedAgent !== "default") {
      useAgentStore.getState().setSelectedAgent("default");
    }
  }, [hubMode]);
  const basename = getRouterBasename(window.location.pathname);
  const { i18n } = useTranslation();
  const { isDark, previewTheme: userTheme } = useTheme();
  const uiFontSize = useSyncExternalStore(subscribeUiFontSize, getUiFontSize);
  const osActive = isOsPath(window.location.pathname);
  // The console font-size setting is intentionally scoped to the classic
  // web console and login page; inside the desktop OS shell we fall back to
  // the default so its fixed-px chrome stays visually consistent.
  const effectiveFontSize = osActive ? UI_FONT_SIZE_DEFAULT : uiFontSize;
  // Apply before paint (not in useEffect) so the very first frame already
  // uses the persisted size and there is no visible reflow/flicker.
  useLayoutEffect(() => {
    applyUiFontSizeToRoot(effectiveFontSize);
  }, [effectiveFontSize]);
  const selectedTheme = isDark ? bailianDarkTheme : bailianTheme;
  const sparkTheme = (selectedTheme as { theme?: AntThemeConfig }).theme;
  const lang = i18n.resolvedLanguage || i18n.language || "en";
  const antdLocale = useUiLocale(lang);

  useEffect(() => {
    if (!localStorage.getItem("language")) {
      languageApi
        .getLanguage()
        .then(({ language }) => {
          if (language && language !== i18n.language) {
            i18n.changeLanguage(language);
            localStorage.setItem("language", language);
          }
        })
        .catch((err) =>
          console.error("Failed to fetch language preference:", err),
        );
    }
    useUploadLimitStore.getState().fetch();
  }, []);

  useEffect(() => {
    const darkTheme = isDark ? userTheme.dark : undefined;
    const accent = darkTheme?.accent ?? userTheme.accent;
    const accentHover = userTheme.accent_hover;
    const accentBg = darkTheme?.accent_bg ?? userTheme.accent_bg;
    const root = document.documentElement;
    const setOrRemove = (
      name: string,
      value: string | undefined,
      validateColor = false,
    ) => {
      if (value === undefined) {
        root.style.removeProperty(name);
      } else if (!validateColor || isSafeCssColor(value)) {
        root.style.setProperty(name, value);
      }
    };

    setOrRemove("--app-accent", accent);
    setOrRemove("--app-accent-hover", accentHover);
    setOrRemove("--app-accent-soft", accentBg, true);
    setOrRemove("--app-surface", darkTheme?.surface, true);
    setOrRemove("--app-radius", userTheme.radius);
    setOrRemove("--border-radius", userTheme.radius);
  }, [isDark, userTheme]);

  // Disable the default browser context menu in the Tauri desktop build so
  // users cannot open DevTools via right-click. DevTools is still available
  // through the hidden 8-click logo gesture handled in Header.tsx.
  useEffect(() => {
    if (!isTauri()) return;
    const preventContextMenu = (e: MouseEvent) => e.preventDefault();
    window.addEventListener("contextmenu", preventContextMenu);
    return () => window.removeEventListener("contextmenu", preventContextMenu);
  }, []);

  // Vendor-rendered markdown (e.g. chat bubbles) emits native
  // `<a target="_blank">` anchors we cannot override at the React level. The
  // Tauri WebView ignores such clicks, so route them to the system browser.
  useEffect(() => {
    if (!isDesktopTauriRuntime()) return;
    return interceptBlankLinkClicks();
  }, []);

  // The Desktop OS shell renders OUTSIDE any Router: each window supplies its
  // own MemoryRouter (WindowRouter.tsx) and React Router forbids nesting a
  // <Router> inside another. The classic browser layout keeps its BrowserRouter.
  const routedContent = osActive ? (
    <AuthGuard
      loadingFallback={loadingFallback}
      authStatus={backendInfo.authStatus}
      useHardRedirect
    >
      <RuntimeAvailabilityGuard enabled={hubMode}>
        <ChunkRecoverySuspense fallback={null}>
          <DesktopOSPage />
        </ChunkRecoverySuspense>
      </RuntimeAvailabilityGuard>
    </AuthGuard>
  ) : (
    <BrowserRouter basename={basename}>
      <HostNavigation />
      <Routes>
        <Route path="/index.html" element={<Navigate to="/" replace />} />
        <Route
          path="/login"
          element={
            <ChunkRecoverySuspense fallback={null}>
              <LoginPage />
            </ChunkRecoverySuspense>
          }
        />
        <Route
          path="/hub/admin"
          element={
            hubMode ? (
              <AuthGuard
                loadingFallback={loadingFallback}
                authStatus={backendInfo.authStatus}
              >
                <ChunkRecoverySuspense fallback={null}>
                  <HubPage />
                </ChunkRecoverySuspense>
              </AuthGuard>
            ) : (
              <Navigate to="/" replace />
            )
          }
        />
        <Route
          path="/*"
          element={
            <AuthGuard
              loadingFallback={loadingFallback}
              authStatus={backendInfo.authStatus}
            >
              <RuntimeAvailabilityGuard enabled={hubMode}>
                <HubModeContext.Provider value={hubMode}>
                  <MainLayout hubMode={hubMode} />
                </HubModeContext.Provider>
              </RuntimeAvailabilityGuard>
            </AuthGuard>
          }
        />
      </Routes>
    </BrowserRouter>
  );

  return (
    <>
      <GlobalStyle />
      <PressFeedback />
      <ConfigProvider
        {...selectedTheme}
        prefix="qwenpaw"
        prefixCls="qwenpaw"
        // Spark keys its App by locale. Keep that boundary stable and update
        // Ant Design's context below it so unsent attachments survive.
        locale={enUS}
        theme={{
          ...sparkTheme,
          algorithm: isDark
            ? antdTheme.darkAlgorithm
            : antdTheme.defaultAlgorithm,
          token: getAppThemeToken(userTheme, isDark, effectiveFontSize),
          components: getAppComponentTokens(
            sparkTheme?.components,
            effectiveFontSize,
          ),
        }}
      >
        <AntdConfigProvider locale={antdLocale}>
          <AntdApp>
            <DesktopUpdateProvider>
              <UpdateTakeoverGate>
                <ApprovalProvider>
                  <FontSizeProvider value={effectiveFontSize}>
                    <AuthStatusProvider value={backendInfo.authStatus}>
                      {routedContent}
                    </AuthStatusProvider>
                  </FontSizeProvider>
                </ApprovalProvider>
              </UpdateTakeoverGate>
            </DesktopUpdateProvider>
          </AntdApp>
        </AntdConfigProvider>
      </ConfigProvider>
    </>
  );
}

function App({
  loadingFallback = null,
}: {
  loadingFallback?: React.ReactNode;
}) {
  const [backendInfo, setBackendInfo] = useState<
    "loading" | "error" | BackendInfo
  >("loading");
  const [errorMessage, setErrorMessage] = useState("");
  const [retryKey, setRetryKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setBackendInfo("loading");
    setErrorMessage("");
    resolveBackendInfo()
      .then((nextInfo) => {
        if (!cancelled) setBackendInfo(nextInfo);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        setErrorMessage(
          error instanceof Error ? error.message : "Backend detection failed",
        );
        setBackendInfo("error");
      });
    return () => {
      cancelled = true;
    };
  }, [retryKey]);

  if (backendInfo === "loading") {
    return <>{loadingFallback}</>;
  }
  if (backendInfo === "error") {
    return (
      <BackendLoadingPage
        status="error"
        elapsed={0}
        totalSec={1}
        errorMessage={errorMessage}
        onRetry={() => setRetryKey((current) => current + 1)}
      />
    );
  }
  return (
    <PluginProvider>
      <AppInner backendInfo={backendInfo} loadingFallback={loadingFallback} />
    </PluginProvider>
  );
}

export default App;
