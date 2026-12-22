import { useEffect, useRef, useState } from "react";
import { Alert, Modal, Spin } from "antd";
import { useTranslation } from "react-i18next";
import { governanceRequest } from "@/api/modules/hubGovernance";
import { resourcesPath, type Resource } from "./resources";
import dialogs from "../dialogs.module.less";

export function PluginAdmin({
  item,
  uid,
  close,
}: {
  item: Resource;
  uid?: string;
  close: () => void;
}) {
  const { t } = useTranslation();
  const [html, setHtml] = useState<string>();
  const [error, setError] = useState<string>();
  const port = useRef<MessagePort | null>(null);
  const path = resourcesPath + "/" + item.id + "/admin";
  const query =
    "?revision=" +
    encodeURIComponent(item.revision) +
    (uid === undefined ? "" : "&user_id=" + encodeURIComponent(uid));
  useEffect(() => {
    governanceRequest<{ html: string }>(path + "/page" + query).then(
      (page) => setHtml(page.html),
      (e) => setError(e.message),
    );
    return () => port.current?.close();
  }, [path, query]);

  function connect(frame: HTMLIFrameElement) {
    if (!frame.contentWindow || port.current) return;
    // Only this frame receives the port. It cannot select a URL or headers.
    const { port1, port2 } = new MessageChannel();
    port.current = port1;
    port1.onmessage = async ({ data, ports }) => {
      const [reply] = ports;
      if (!reply) return;
      try {
        const result = await governanceRequest(
          path + query,
          data === null ? "GET" : "POST",
          data ?? undefined,
        );
        reply.postMessage({ result });
      } catch (e) {
        reply.postMessage({ error: (e as Error).message });
      } finally {
        reply.close();
      }
    };
    frame.contentWindow.postMessage("hub.pluginAdmin", "*", [port2]);
  }

  return (
    <Modal
      open
      centered
      width="94vw"
      className={dialogs.editor}
      title={item.key + " · " + (uid ?? t("common.configure"))}
      onCancel={close}
      maskClosable={false}
      footer={null}
    >
      {error ? (
        <Alert type="error" message={error} />
      ) : html ? (
        <iframe
          title={item.key}
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          style={{ border: 0, width: "100%", height: "72dvh" }}
          srcDoc={html}
          onLoad={(e) => connect(e.currentTarget)}
        />
      ) : (
        <Spin />
      )}
    </Modal>
  );
}
