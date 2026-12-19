import { lazy, Suspense } from "react";
import { App, Spin } from "antd";
import { MemoryRouter } from "react-router-dom";
const Skills = lazy(() => import("../../Agent/Skills"));
const Tools = lazy(() => import("../../Agent/Tools"));
const MCP = lazy(() => import("../../Agent/MCP"));
const Channels = lazy(() => import("../../Control/Channels"));

export default function NativePane() {
  const pane = new URLSearchParams(window.location.search).get("pane");
  return (
    <MemoryRouter>
      <App>
        <Suspense fallback={<Spin />}>
          {pane === "channels" && <Channels />}
          {pane === "skills" && <Skills />}
          {pane === "tools" && <Tools />}
          {pane === "mcp" && <MCP managementAvailable managementMounted />}
        </Suspense>
      </App>
    </MemoryRouter>
  );
}
