import type { ReactNode } from 'react';

export interface ArgProps {
  /** The backtick argument token verbatim, e.g. "BENCH(/SITE)" or "SERVICE_NAME". */
  name: string;
  /** Set when the generated bullet carries `[required]`. */
  required?: boolean;
  /** Description prose, as markdown. */
  children?: ReactNode;
}

export function Arg({ name, required, children }: ArgProps) {
  return (
    <div className="fd-option fd-arg">
      <div className="fd-option-head">
        <code className="fd-option-flag">{name}</code>
        {required ? <span className="fd-option-required">required</span> : null}
      </div>
      {children ? <div className="fd-option-desc">{children}</div> : null}
    </div>
  );
}

export function ArgList({ children }: { children: ReactNode }) {
  return <div className="fd-option-list not-prose">{children}</div>;
}
