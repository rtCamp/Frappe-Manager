import type { ReactNode } from 'react';

export interface OptionProps {
  /** Everything before the value placeholder, e.g. "-e, --environment" or "--drain/--no-drain". */
  flag: string;
  /** The bracketed choice or TEXT/INTEGER/PATH token, when the option takes a value. */
  placeholder?: string;
  /** Raw `[default: ...]` value, rendered verbatim. */
  default?: string;
  /** Description prose, as markdown. */
  children?: ReactNode;
}

export function Option({ flag, placeholder, default: defaultValue, children }: OptionProps) {
  return (
    <div className="fd-option">
      <div className="fd-option-head">
        <code className="fd-option-flag">{flag}</code>
        {placeholder ? <span className="fd-option-placeholder">{placeholder}</span> : null}
        {defaultValue ? (
          <span className="fd-option-default">
            <span className="fd-option-default-label">Default</span>
            <code>{defaultValue}</code>
          </span>
        ) : null}
      </div>
      {children ? <div className="fd-option-desc">{children}</div> : null}
    </div>
  );
}

export function OptionList({ children }: { children: ReactNode }) {
  return <div className="fd-option-list not-prose">{children}</div>;
}
