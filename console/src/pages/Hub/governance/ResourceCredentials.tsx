import { useEffect, useState } from "react";
import {
  Alert,
  App,
  Button,
  Empty,
  Flex,
  Form,
  Input,
  Modal,
  Popconfirm,
  Tag,
} from "antd";
import { useTranslation } from "react-i18next";
import { governanceRequest as request } from "@/api/modules/hubGovernance";
import { resourcesPath, useResources, type Resource } from "./resources";
import { useGovernanceSave } from "./useGovernanceSave";
import { ChannelButton, useAgentDirectory } from "./HubAgents";
import { PluginAdmin } from "./PluginAdmin";
import dialogs from "../dialogs.module.less";

export function CredentialEditor({
  item,
  uid,
  close,
  reload,
}: {
  item: Resource;
  uid: string;
  close: () => void;
  reload: () => Promise<unknown>;
}) {
  const { t } = useTranslation();
  const { message } = App.useApp();
  const [form] = Form.useForm();
  const [status, setStatus] = useState<{
    configured: boolean;
    revision: string;
  }>();
  const path = resourcesPath + "/" + item.id + "/credentials/" + uid;
  const { busy, submit } = useGovernanceSave(close, reload);
  useEffect(() => {
    void request<{ configured: boolean; revision: string }>(path)
      .then(setStatus)
      .catch((e) => message.error(e.message));
  }, [path, message]);
  const save = (values: Record<string, string> | null) =>
    submit(path, "PUT", { revision: status?.revision, values });
  return (
    <Modal
      centered
      width="min(800px, 92vw)"
      className={dialogs.editor}
      open
      title={item.key + " · " + uid}
      onCancel={() => !busy && close()}
      confirmLoading={busy}
      okButtonProps={{ disabled: !status }}
      okText={t("common.save")}
      onOk={() => form.submit()}
    >
      <Flex vertical gap={12}>
        <Alert type="warning" message={t("hub.resources.rotate")} />
        {status && (
          <Flex align="center" justify="space-between">
            <Tag>
              {t(
                status.configured ? "tools.configured" : "tools.requiresConfig",
              )}
            </Tag>
            {status.configured && (
              <Popconfirm
                title={t("common.delete") + "?"}
                onConfirm={() => save(null)}
              >
                <Button danger disabled={busy}>
                  {t("common.delete")}
                </Button>
              </Popconfirm>
            )}
          </Flex>
        )}
        <Form
          form={form}
          initialValues={{ pairs: [{}] }}
          onFinish={({
            pairs,
          }: {
            pairs: { name: string; value: string }[];
          }) => {
            const values = Object.fromEntries(
              pairs.map(({ name, value }) => [name, value]),
            );
            if (Object.keys(values).length !== pairs.length)
              return message.error(
                t("environments.duplicateKey", { name: item.key }),
              );
            void save(values);
          }}
        >
          <Form.List name="pairs">
            {(fields, { add, remove }) => (
              <>
                {fields.map(({ key, name }) => (
                  <div className={dialogs.credentialRow} key={key}>
                    <Form.Item
                      name={[name, "name"]}
                      rules={[{ required: true, pattern: /^[\w.-]+$/ }]}
                    >
                      <Input
                        autoComplete="off"
                        placeholder={t("environments.key")}
                      />
                    </Form.Item>
                    <Form.Item
                      name={[name, "value"]}
                      rules={[{ required: true }]}
                    >
                      <Input.Password
                        autoComplete="new-password"
                        placeholder={t("environments.value")}
                      />
                    </Form.Item>
                    <Button
                      disabled={fields.length === 1}
                      onClick={() => remove(name)}
                    >
                      {t("environments.deleteRow")}
                    </Button>
                  </div>
                ))}
                <Button onClick={() => add()}>
                  {t("environments.insertRowBelow")}
                </Button>
              </>
            )}
          </Form.List>
        </Form>
      </Flex>
    </Modal>
  );
}

export function PersonalCredentials({
  uid,
  username,
}: {
  uid: string;
  username: string;
}) {
  const { resources, load } = useResources();
  const [item, setItem] = useState<Resource>();
  const { directory, load: reloadAgents } = useAgentDirectory(uid);
  const agents =
    directory?.agents.filter((a) => a.allowed_channels?.length) ?? [];
  const personal = resources.filter(
    (r) => r.credential_page || r.definition.auth === "user",
  );
  return (
    <Flex wrap gap={10}>
      {directory && !personal.length && !agents.length && <Empty />}
      {agents.map((a) => (
        <ChannelButton
          key={a.agent_id}
          agent={a}
          uid={uid}
          username={username}
          reload={reloadAgents}
        >
          {a.allowed_channels?.join(", ")} · {a.name}
        </ChannelButton>
      ))}
      {personal.map((resource) => (
        <Button
          style={{
            maxWidth: "100%",
            whiteSpace: "normal",
            overflowWrap: "anywhere",
            height: "auto",
          }}
          key={resource.id}
          onClick={() => setItem(resource)}
        >
          <span>{resource.key}</span> · {resource.id.slice(0, 8)}
        </Button>
      ))}
      {item?.credential_page ? (
        <PluginAdmin item={item} uid={uid} close={() => setItem(undefined)} />
      ) : (
        item && (
          <CredentialEditor
            item={item}
            uid={uid}
            close={() => setItem(undefined)}
            reload={load}
          />
        )
      )}
    </Flex>
  );
}
