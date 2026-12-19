import { useEffect, useState } from "react";
import {
  Alert,
  App,
  Button,
  Flex,
  Input,
  Modal,
  Select,
  Switch,
  Tag,
} from "antd";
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
import dialogs from "./dialogs.module.less";

type Row = { key: string; value?: string | null; added?: boolean };

function rowsFor(data: UserEnvironment) {
  return [...new Set([...data.keys, ...Object.keys(data.effective)])]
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
  const { message, modal } = App.useApp();
  const [uid, setUid] = useState<string | undefined>(initialUser || undefined);
  const [browser, setBrowser] = useState<boolean>();
  const [query, setQuery] = useState("");
  const [users, setUsers] = useState<HubUser[]>([]);
  const [data, setData] = useState<UserEnvironment>();
  const [rows, setRows] = useState<Row[]>([]);
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  function display(next: UserEnvironment) {
    setData(next);
    setBrowser(next.browser_experimental);
    setRows(rowsFor(next));
    setChoices({});
    setError("");
  }
  useEffect(() => {
    let active = true;
    const timer = setTimeout(
      () => {
        const request =
          uid !== undefined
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
      uid !== undefined ? 0 : 200,
    );
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [uid, query]);
  const dirty =
    browser !== data?.browser_experimental ||
    rows.some((r) => r.added || r.value !== undefined) ||
    Object.keys(choices).length > 0;
  const save = async () => {
    if (!data || uid === undefined) return;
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
    const body = {
      revision: data.revision,
      changes: Object.fromEntries(changes),
      choices,
      ...(browser !== data.browser_experimental && {
        browser_experimental: browser,
      }),
    };
    const submit = () => apply(() => hubApi.saveEnvironment(uid, body));
    if (uid) return submit();
    setBusy(true);
    try {
      const targets = await hubApi.previewEnvironment(body);
      modal.confirm({
        title: t("hub.environment.preview", { count: targets.length }),
        content: (
          <div
            style={{
              maxHeight: "45dvh",
              overflowWrap: "anywhere",
              overflowY: "auto",
            }}
          >
            {targets.map((id) => (
              <div key={id}>{id}</div>
            ))}
          </div>
        ),
        okText: t("common.confirm"),
        onOk: submit,
        onCancel: () => setBusy(false),
      });
    } catch (e) {
      setBusy(false);
      setError(e instanceof Error ? e.message : t("environments.saveFailed"));
    }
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
      className={dialogs.editor}
      open
      title={t("nav.environments")}
      width="min(1200px, 92vw)"
      centered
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
        {uid === undefined && (
          <>
            <Button onClick={() => setUid("")}>
              {t("hub.environment.global")}
            </Button>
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
          </>
        )}
        {data && (
          <>
            <strong>
              {uid ? `${data.username} · ${uid}` : t("hub.environment.global")}
            </strong>
            <Alert
              type="warning"
              showIcon
              message={t(
                uid ? "hub.environment.impact" : "hub.environment.globalImpact",
              )}
            />
            {uid && (
              <Flex align="center" gap={8}>
                <Switch
                  aria-label={t("hub.environment.browser")}
                  checked={browser}
                  onChange={setBrowser}
                  disabled={busy}
                />
                {t("hub.environment.browser")}
              </Flex>
            )}
            {data.agents
              .filter((a) => uid || a.sync === "failed")
              .map((a) => (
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
                        void apply(async () => {
                          const updated = await hubApi.restartRuntime(
                            a.user_id,
                            a.runtime_id,
                          );
                          return uid ? updated : hubApi.environment("");
                        })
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
              <Flex wrap key={key} align="center" gap={8}>
                <code>{key}</code>
                <Select
                  style={{ flex: 1, minWidth: 180 }}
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
              const current = added ? undefined : data.effective[key];
              const globalDefault =
                uid && Object.prototype.hasOwnProperty.call(data.defaults, key)
                  ? data.defaults[key]
                  : undefined;
              const inherited = globalDefault ?? (spec && spec.default);
              const update = (patch: Partial<Row>) =>
                setRows(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
              return (
                <div className={dialogs.variableRow} key={i}>
                  <div className={dialogs.variableName}>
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
                  {current && (
                    <Flex vertical gap={3}>
                      {spec && (
                        <small>
                          {t("environments.source.default")} {spec.default}
                        </small>
                      )}
                      {globalDefault !== undefined && (
                        <small>
                          {t("hub.environment.global")} {globalDefault}
                        </small>
                      )}
                      <Tag>{t("hub.environment." + current.source)}</Tag>
                    </Flex>
                  )}
                  {spec ? (
                    <Input
                      aria-label={key}
                      className={dialogs.variableValue}
                      disabled={busy || value === null}
                      value={
                        value === null
                          ? inherited || ""
                          : value ?? current?.value ?? ""
                      }
                      onChange={(event) =>
                        update({ value: event.target.value })
                      }
                    />
                  ) : (
                    <Input.Password
                      className={dialogs.variableValue}
                      aria-label={key || t("environments.value")}
                      autoComplete="new-password"
                      disabled={busy || value === null}
                      placeholder={
                        value === null
                          ? inherited || t("environments.deleteVariable")
                          : value === ""
                          ? t("environments.emptyValue")
                          : current
                          ? current.value
                          : t("environments.valuePlaceholder")
                      }
                      value={value ?? ""}
                      onChange={(e) => update({ value: e.target.value })}
                    />
                  )}
                  <Flex wrap gap={8} justify="end">
                    {!spec && (
                      <Button
                        disabled={busy || value === null}
                        onClick={() => update({ value: "" })}
                      >
                        {t("environments.emptyValue")}
                      </Button>
                    )}
                    <Button
                      danger={!inherited && value !== null}
                      disabled={
                        busy || (!added && !configured && value === undefined)
                      }
                      onClick={() =>
                        added
                          ? setRows(rows.filter((_, j) => i !== j))
                          : update({
                              value:
                                value === null || !configured
                                  ? undefined
                                  : null,
                            })
                      }
                    >
                      {t(
                        value === null
                          ? "common.cancel"
                          : inherited
                          ? "hub.environment.inherit"
                          : "common.delete",
                      )}
                    </Button>
                  </Flex>
                </div>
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
                <div key={spec.key} className={dialogs.variableRow}>
                  <code>{spec.key}</code>
                  <Tag>
                    {t("environments.source.default")} {spec.default}
                  </Tag>
                  <small>
                    {t(
                      "environments.readonlyReason." +
                        spec.readonly_reason_code,
                    )}
                  </small>
                </div>
              ))}
          </>
        )}
      </Flex>
    </Modal>
  );
}
