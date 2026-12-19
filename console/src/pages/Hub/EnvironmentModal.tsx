import { useEffect, useState } from "react";
import { Alert, App, Button, Flex, Input, Modal, Select, Tag } from "antd";
import { useTranslation } from "react-i18next";
import {
  hubApi,
  type HubUser,
  type UserEnvironment,
} from "../../api/modules/hub";
import {
  EnvironmentName,
  validVariableName,
} from "../Settings/Environments/EnvironmentName";

type Row = { key: string; value?: string | null; added?: boolean };

function rowsFor(data: UserEnvironment) {
  return [
    ...new Set([
      ...data.keys,
      ...data.catalog.filter((s) => s.editable).map((s) => s.key),
    ]),
  ]
    .filter((key) => !Object.prototype.hasOwnProperty.call(data.conflicts, key))
    .map((key) => ({ key }));
}

export default function EnvironmentModal({
  initialUser,
  onClose,
}: {
  initialUser: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [uid, setUid] = useState(initialUser);
  const [query, setQuery] = useState("");
  const [users, setUsers] = useState<HubUser[]>([]);
  const [data, setData] = useState<UserEnvironment>();
  const [rows, setRows] = useState<Row[]>([]);
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  function display(next: UserEnvironment) {
    setData(next);
    setRows(rowsFor(next));
    setChoices({});
    setError("");
  }
  useEffect(() => {
    let active = true;
    const timer = setTimeout(
      () => {
        const request = uid
          ? hubApi.environment(uid).then((result) => {
              if (active) display(result);
            })
          : hubApi.listUsers({ query, pageSize: 100 }).then((page) => {
              if (active) setUsers(page.items);
            });
        request.catch((e) => {
          if (active) setError(e.message);
        });
      },
      uid ? 0 : 200,
    );
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [uid, query]);
  const dirty =
    rows.some((r) => r.added || r.value !== undefined) ||
    Object.keys(choices).length > 0;
  const save = async () => {
    if (!data) return;
    const seen = new Set<string>();
    const changes = new Map<string, string | null>();
    for (const row of rows) {
      const key = row.key.trim();
      if (!validVariableName(key))
        return message.error(t("environments.invalidKeyFormat"));
      if (row.value !== null && seen.has(key.toUpperCase()))
        return message.error(t("environments.duplicateKey", { name: key }));
      if (row.value !== null) seen.add(key.toUpperCase());
      if (row.value !== undefined || row.added)
        changes.set(key, row.value === undefined ? "" : row.value);
    }
    await apply(() =>
      hubApi.saveEnvironment(uid, {
        revision: data.revision,
        changes: Object.fromEntries(changes),
        choices,
      }),
    );
  };
  const apply = async (request: () => Promise<UserEnvironment>) => {
    setBusy(true);
    try {
      const result = await request();
      display(result);
      if (
        result.agents.every(
          (a) =>
            a.sync !== "failed" &&
            (a.state !== "running" || a.sync === "verified"),
        )
      )
        message.success(t("environments.saveSuccess"));
    } catch (e) {
      setError(e instanceof Error ? e.message : t("environments.saveFailed"));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      title={t("nav.environments")}
      width={860}
      centered
      styles={{ body: { maxHeight: "70dvh", overflowY: "auto" } }}
      onCancel={onClose}
      closable={!busy}
      keyboard={!busy}
      maskClosable={false}
      cancelButtonProps={{ disabled: busy }}
      okText={t("common.save")}
      confirmLoading={busy}
      okButtonProps={{
        disabled:
          !data ||
          !dirty ||
          Object.keys(data.conflicts).length !== Object.keys(choices).length,
      }}
      onOk={() => void save()}
    >
      <Flex vertical gap={12}>
        {error && <Alert type="error" message={error} />}
        {!uid && (
          <Select
            showSearch
            filterOption={false}
            onSearch={setQuery}
            onChange={setUid}
            placeholder={t("hub.table.searchUsers")}
            options={users.map((u) => ({
              label: u.username + " · " + u.user_id,
              value: u.user_id,
            }))}
          />
        )}
        {data && (
          <>
            <strong>
              {data.username} · {uid}
            </strong>
            <Alert
              type="warning"
              showIcon
              message={t("hub.environment.impact")}
            />
            {data.agents.map((a) => (
              <Flex align="center" wrap gap={6} key={a.agent_id}>
                <span>
                  {a.name} · {a.template} · {a.agent_id}
                </span>
                <Tag>{t("hub.runtimeStates." + (a.state ?? "created"))}</Tag>
                <Tag color={a.sync === "failed" ? "error" : "default"}>
                  {t("hub.templates." + a.sync)}
                </Tag>
                {a.reason && <small role="alert">{a.reason}</small>}
                {a.sync === "failed" && (
                  <Button
                    danger
                    size="small"
                    disabled={busy || dirty}
                    onClick={() =>
                      void apply(() => hubApi.restartRuntime(uid, a.runtime_id))
                    }
                  >
                    {t("environments.retry")}
                  </Button>
                )}
              </Flex>
            ))}
            {Object.keys(data.conflicts).length > 0 && (
              <Alert type="error" message={t("hub.environment.conflict")} />
            )}
            {Object.entries(data.conflicts).map(([key, sources]) => (
              <Flex key={key} align="center" gap={8}>
                <code>{key}</code>
                <Select
                  style={{ flex: 1 }}
                  disabled={busy}
                  aria-label={key}
                  value={
                    Object.prototype.hasOwnProperty.call(choices, key)
                      ? choices[key]
                      : undefined
                  }
                  onChange={(v) => setChoices({ ...choices, [key]: v })}
                  options={[...sources, "delete"].map((value) => ({
                    value,
                    label: value === "delete" ? t("common.delete") : value,
                  }))}
                />
              </Flex>
            ))}
            {rows.map(({ key, value, added }, i) => {
              const spec =
                !added && data.catalog.find((item) => item.key === key);
              const configured = data.keys.includes(key);
              const update = (patch: Partial<Row>) =>
                setRows(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
              return (
                <Flex key={i} gap={8} align="center">
                  <div
                    style={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}
                  >
                    {added ? (
                      <Input
                        disabled={busy}
                        placeholder={t("environments.variableNamePlaceholder")}
                        value={key}
                        onChange={(e) => update({ key: e.target.value })}
                      />
                    ) : (
                      <EnvironmentName
                        name={key}
                        description={
                          spec
                            ? t("environments.variableDescriptions." + key)
                            : undefined
                        }
                      />
                    )}
                  </div>
                  {spec && (
                    <Tag>
                      {t("environments.source.default")}{" "}
                      {(configured || value !== undefined) && spec.default}
                    </Tag>
                  )}
                  {spec && !configured ? (
                    <Input
                      aria-label={key}
                      style={{ flex: 1 }}
                      disabled={busy}
                      value={value ?? spec.default}
                      onChange={(event) =>
                        update({
                          value:
                            event.target.value === spec.default
                              ? undefined
                              : event.target.value,
                        })
                      }
                    />
                  ) : (
                    <Input.Password
                      style={{ flex: 1 }}
                      aria-label={key || t("environments.value")}
                      autoComplete="new-password"
                      disabled={busy || value === null}
                      placeholder={
                        value === null
                          ? t("environments.deleteVariable")
                          : configured
                          ? "••••••••"
                          : t("environments.valuePlaceholder")
                      }
                      value={value ?? ""}
                      onChange={(e) => update({ value: e.target.value })}
                    />
                  )}
                  <Button
                    danger={!spec && value !== null}
                    disabled={
                      busy || (!added && !configured && value === undefined)
                    }
                    onClick={() =>
                      added
                        ? setRows(rows.filter((_, j) => i !== j))
                        : update({
                            value:
                              value === null || !configured ? undefined : null,
                          })
                    }
                  >
                    {t(
                      value === null
                        ? "common.cancel"
                        : spec
                        ? "confirmation.resetEnv"
                        : "common.delete",
                    )}
                  </Button>
                </Flex>
              );
            })}
            <Button
              disabled={busy}
              onClick={() => setRows([...rows, { key: "", added: true }])}
            >
              {t("environments.addVariable")}
            </Button>
            <strong>{t("environments.readonlySettings")}</strong>
            {data.catalog
              .filter((s) => !s.editable)
              .map((spec) => (
                <Flex
                  key={spec.key}
                  gap={8}
                  wrap
                  align="center"
                  style={{ marginTop: 10 }}
                >
                  <code style={{ flex: 1, overflowWrap: "anywhere" }}>
                    {spec.key}
                  </code>
                  <Tag>
                    {t("environments.source.default")} {spec.default}
                  </Tag>
                  <small>
                    {t(
                      "environments.readonlyReason." +
                        spec.readonly_reason_code,
                    )}
                  </small>
                </Flex>
              ))}
          </>
        )}
      </Flex>
    </Modal>
  );
}
