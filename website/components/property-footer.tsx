import type { ReactNode } from 'react';

export interface PropertyFooterItemProps {
  /** "Set via" / "Change via" / "See also", without the trailing colon. */
  label: string;
  children: ReactNode;
}

export function PropertyFooterItem({ label, children }: PropertyFooterItemProps) {
  return (
    <div className="fd-property-footer-item">
      <span className="fd-property-footer-label">{label}</span>
      <div className="fd-property-footer-value">{children}</div>
    </div>
  );
}

/**
 * Closes a reference entry: the sibling of `<PropertyMeta>`, which opens one.
 * Subordinate on purpose — smaller type, no border/background of its own —
 * since it is trailing context, not the fact a reader scans for.
 */
export function PropertyFooter({ children }: { children: ReactNode }) {
  return <div className="fd-property-footer not-prose">{children}</div>;
}
