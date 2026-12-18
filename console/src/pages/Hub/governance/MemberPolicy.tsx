import { useState } from "react";
import { App, Button, Modal, Select, Space, Table, Tag } from "antd";
import { useTranslation } from "react-i18next";
import {
  governanceRequest as request,
  type ManagedModel,
} from "@/api/modules/hubGovernance";
import type { Policy } from "./Capabilities";
import BudgetEditor from "./BudgetEditor";
import { budgetLimit, budgetMode, type BudgetMode } from "./budgetUtils";

type Exceptions = {
  models?: Record<string, boolean>;
  capabilities?: Policy["capabilities"];
  token_limit?: number | null;
};
type Member = {
  template_id: string;
  exceptions: Exceptions;
  effective: Policy;
  usage: { actual: number };
  runtime: string;
  sync: string;
  reason?: string;
};

export default function MemberPolicy({
  uid,
  name,
  label,
  onChange,
}: {
  uid: string;
  name: string;
  label?: string;
  onChange?: () => void;
}) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const path = "admin/templates/members/" + uid;
  const [data, setData] = useState<Member>();
  const [models, setModels] = useState<ManagedModel[]>([]);
  const [keys, setKeys] = useState<string[]>([]);
  const [delta, setDelta] = useState<Exceptions>({});
  const [mode, setMode] = useState<BudgetMode>("inherit");
  const [amount, setAmount] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const load = async () => {
    setBusy(true);
    try {
      const [member, aliases, catalog] = await Promise.all([
        request<Member>(path),
        request<ManagedModel[]>("admin/models"),
        request<{ items: Record<string, unknown> }>("admin/capabilities"),
      ]);
      setModels(aliases);
      setKeys(Object.keys(catalog.items));
      setData(member);
      setDelta(member.exceptions);
      const limit = member.exceptions.token_limit;
      setMode(budgetMode(limit ?? null, limit === undefined));
      setAmount(limit ?? null);
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const submit = async (retry: boolean) => {
    setBusy(true);
    try {
      if (retry) await request(path + "/retry", "POST");
      else
        await request(path, "PUT", {
          ...delta,
          template_id: data?.template_id,
          token_limit:
            mode === "inherit" ? undefined : budgetLimit(mode, amount),
        });
      message.success(t("hub.templates.saved"));
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      await load();
      onChange?.();
    }
  };
  const rows = [
    ...models.map((m) => ({
      key: m.id,
      label: m.name,
      model: true,
      disabled: !m.enabled,
    })),
    ...keys.map((key) => ({ key, label: key, model: false, disabled: false })),
  ];
  return (
    <>
      <Button type="link" size="small" loading={busy && !data} onClick={load}>
        {label ?? name}
      </Button>
      {data && (
        <Modal
          open
          width={700}
          title={t("hub.templates.exceptions") + " · " + name}
          onCancel={() => {
            if (!busy) setData(undefined);
          }}
          onOk={() => submit(false)}
          okText={t("common.save")}
          confirmLoading={busy}
          okButtonProps={{
            disabled: mode === "limited" && (!amount || amount < 1),
          }}
        >
          <Space wrap>
            <Tag>{t("hub.runtimeStates." + data.runtime)}</Tag>
            <Tag
              color={
                data.sync === "failed"
                  ? "error"
                  : data.sync === "verified"
                  ? "success"
                  : "default"
              }
            >
              {t("hub.templates." + data.sync)}
            </Tag>
            {data.reason && <span role="alert">{data.reason}</span>}
            {data.sync === "failed" && (
              <Button disabled={busy} onClick={() => submit(true)}>
                {t("common.retry")}
              </Button>
            )}
            <Button disabled={busy} onClick={load}>
              {t("common.refresh")}
            </Button>
          </Space>
          <p>
            {t("hub.governance.users.monthlyUsage")} · {data.usage.actual} /{" "}
            {data.effective.token_limit ?? t("hub.governance.budget.unlimited")}
          </p>
          <BudgetEditor
            mode={mode}
            amount={amount}
            onMode={setMode}
            onAmount={setAmount}
            inheritLabel={t("hub.templates.inherit")}
            allowInherit
          />
          <Table
            size="small"
            dataSource={rows}
            pagination={false}
            scroll={{ y: 320 }}
            columns={[
              { title: t("hub.capabilities.title"), dataIndex: "label" },
              {
                title: t("hub.templates.effective"),
                render: (_, r) => {
                  const value = r.model
                    ? data.effective.model_ids?.includes(r.key)
                      ? "allowed"
                      : "forbidden"
                    : data.effective.capabilities?.[r.key] ?? "forbidden";
                  return (
                    <>
                      {t("hub.capabilities." + value)}{" "}
                      {r.key === data.effective.default_model_id && (
                        <Tag>{t("hub.capabilities.defaultModel")}</Tag>
                      )}
                    </>
                  );
                },
              },
              {
                title: t("hub.templates.exceptions"),
                render: (_, r) => {
                  const grant = delta.models?.[r.key];
                  const value = r.model
                    ? grant === undefined
                      ? undefined
                      : grant
                      ? "allowed"
                      : "forbidden"
                    : delta.capabilities?.[r.key];
                  return (
                    <Select
                      style={{ width: "100%" }}
                      aria-label={r.label}
                      disabled={busy}
                      value={value ?? "inherit"}
                      options={(r.model
                        ? ["inherit", "allowed", "forbidden"]
                        : ["inherit", "allowed", "required", "forbidden"]
                      ).map((v) => ({
                        value: v,
                        label: t(
                          v === "inherit"
                            ? "hub.templates.inherit"
                            : "hub.capabilities." + v,
                        ),
                        disabled: r.disabled && v !== "inherit",
                      }))}
                      onChange={(v) => {
                        const field = r.model ? "models" : "capabilities";
                        const next: Record<string, string | boolean> = {
                          ...delta[field],
                        };
                        if (v === "inherit") delete next[r.key];
                        else next[r.key] = r.model ? v === "allowed" : v;
                        setDelta({ ...delta, [field]: next });
                      }}
                    />
                  );
                },
              },
            ]}
          />
          <p>{t("hub.templates.restart")}</p>
        </Modal>
      )}
    </>
  );
}
