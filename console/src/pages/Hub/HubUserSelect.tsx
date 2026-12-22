import { useEffect, useState } from "react";
import { Alert, Select } from "antd";
import { useTranslation } from "react-i18next";
import { hubApi, type HubUser } from "../../api/modules/hub";

export default function HubUserSelect({
  onSelect,
}: {
  onSelect: (user: HubUser) => void;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [users, setUsers] = useState<HubUser[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const timer = setTimeout(() => {
      hubApi.listUsers({ query, pageSize: 100 }).then(
        (page) => {
          if (active) {
            setUsers(page.items);
            setError("");
          }
        },
        (e) => {
          if (active) setError(e.message);
        },
      );
    }, 200);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [query]);
  return (
    <>
      {error && <Alert type="error" message={error} />}
      <Select
        showSearch
        filterOption={false}
        onSearch={setQuery}
        onChange={(_, option) => {
          if (!Array.isArray(option) && option) onSelect(option.user);
        }}
        placeholder={t("hub.table.searchUsers")}
        options={users.map((user) => ({
          label: user.username + " · " + user.user_id,
          value: user.user_id,
          user,
        }))}
      />
    </>
  );
}
