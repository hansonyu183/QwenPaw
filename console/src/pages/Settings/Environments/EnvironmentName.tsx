import InlineHelp from "@/components/InlineHelp";

export function validVariableName(key: string) {
  return /^[A-Za-z_][A-Za-z0-9_]*$/.test(key);
}

export function EnvironmentName({
  name,
  description,
}: {
  name: string;
  description?: string;
}) {
  return (
    <>
      <code>{name}</code>
      {description && <InlineHelp>{description}</InlineHelp>}
    </>
  );
}
