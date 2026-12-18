import { highlightJson } from "./highlightJson";
import { useRef } from "react";
import type { KeyboardEvent, UIEvent } from "react";
import styles from "../../index.module.less";

interface JsonConfigEditorProps {
  value?: string;
  onChange?: (value: string) => void;
  placeholder?: string;
  rows?: number;
  variant?: "compact" | "expanded";
}

export function JsonConfigEditor({
  value = "",
  onChange,
  placeholder,
  rows = 5,
  variant = "compact",
}: JsonConfigEditorProps) {
  const indentUnit = "  ";
  const highlightRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const handleScroll = (event: UIEvent<HTMLTextAreaElement>) => {
    if (!highlightRef.current) return;
    highlightRef.current.scrollTop = event.currentTarget.scrollTop;
    highlightRef.current.scrollLeft = event.currentTarget.scrollLeft;
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== "Tab") return;
    event.preventDefault();

    const textarea = event.currentTarget;
    const selectionStart = textarea.selectionStart;
    const selectionEnd = textarea.selectionEnd;

    if (event.shiftKey) {
      const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
      const linePrefix = value.slice(lineStart, selectionStart);
      if (!linePrefix.endsWith(indentUnit)) return;
      const nextValue =
        value.slice(0, selectionStart - indentUnit.length) +
        value.slice(selectionStart);
      onChange?.(nextValue);
      requestAnimationFrame(() => {
        textareaRef.current?.setSelectionRange(
          selectionStart - indentUnit.length,
          selectionStart - indentUnit.length,
        );
      });
      return;
    }

    const nextValue =
      value.slice(0, selectionStart) + indentUnit + value.slice(selectionEnd);
    onChange?.(nextValue);
    requestAnimationFrame(() => {
      const nextCursor = selectionStart + indentUnit.length;
      textareaRef.current?.setSelectionRange(nextCursor, nextCursor);
    });
  };

  return (
    <div
      className={`${styles.jsonEditorContainer} ${styles.jsonEditorSpacing} ${
        variant === "expanded"
          ? styles.jsonEditorExpanded
          : styles.jsonEditorCompact
      }`}
    >
      <div
        ref={highlightRef}
        aria-hidden="true"
        className={styles.jsonEditorHighlight}
      >
        {value ? highlightJson(value) : placeholder}
        {!value && <span>{"\n"}</span>}
      </div>
      <textarea
        ref={textareaRef}
        rows={rows}
        value={value}
        onChange={(event) => onChange?.(event.target.value)}
        onKeyDown={handleKeyDown}
        onScroll={handleScroll}
        placeholder={placeholder}
        spellCheck={false}
        className={styles.jsonEditorTextarea}
      />
    </div>
  );
}
