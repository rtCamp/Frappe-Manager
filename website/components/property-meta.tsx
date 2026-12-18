import type { ReactNode } from 'react';

export interface PropertyMetaProps {
  /** The value a key takes when nothing is set, e.g. "`null`" or "`true` (dev), `false` (prod)". */
  defaultValue?: string;
  /** The key's TOML type, e.g. "`string | null`". */
  type?: string;
  /** Where the key lives in the file, e.g. "`[logs]` → `file_level`". */
  fileKey?: string;
  /** An environment variable that overrides the key, when one exists. */
  env?: string;
}

const LABELS: Record<keyof PropertyMetaProps, string> = {
  defaultValue: 'Default',
  type: 'Type',
  fileKey: 'File key',
  env: 'Env',
};

const ORDER: (keyof PropertyMetaProps)[] = ['defaultValue', 'type', 'fileKey', 'env'];

/**
 * Splits a value string on backtick-delimited spans, rendering the code
 * spans as `<code>` and leaving the rest (parenthetical notes, arrows
 * between a table and a key) as plain muted text.
 */
function renderValue(value: string): ReactNode {
  const parts = value.split(/(`[^`]*`)/g).filter((part) => part.length > 0);
  return parts.map((part, i) => {
    if (part.startsWith('`') && part.endsWith('`')) {
      return <code key={i}>{part.slice(1, -1)}</code>;
    }
    return <span key={i}>{part}</span>;
  });
}

export function PropertyMeta(props: PropertyMetaProps) {
  const items = ORDER.filter((key) => props[key]);
  if (items.length === 0) return null;

  return (
    <div className="fd-property-meta not-prose">
      {items.map((key) => (
        <span className="fd-property-meta-item" key={key}>
          <span className="fd-property-meta-label">{LABELS[key]}</span>
          <span className="fd-property-meta-value">{renderValue(props[key] as string)}</span>
        </span>
      ))}
    </div>
  );
}
