import { App } from "antd";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { governanceRequest } from "@/api/modules/hubGovernance";

// A runtime failure after the Hub transaction commits still requires closing
// the editor and reloading the directory. Submitting again can create a duplicate.
export function useGovernanceSave(
  onSaved: () => void,
  reload: () => Promise<unknown>,
) {
  const { message } = App.useApp();
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const submit = async (path: string, method: string, body?: unknown) => {
    setBusy(true);
    try {
      await governanceRequest(path, method, body);
      message.success(t("hub.templates.saved"));
    } catch (e) {
      message.error((e as Error).message);
      if (!(e instanceof Error && "saved" in e && e.saved)) return;
    } finally {
      await reload();
      setBusy(false);
    }
    onSaved();
  };
  return { busy, submit };
}
