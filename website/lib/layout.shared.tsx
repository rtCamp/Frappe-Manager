import type { BaseLayoutProps } from 'fumadocs-ui/layouts/shared';
import { appName, gitConfig } from './shared';
import VersionSwitcher from '@/components/version-switcher';

export function baseOptions(): BaseLayoutProps {
  return {
    nav: {
      title: (
        <>
          <span
            aria-hidden
            className="flex size-[22px] items-center justify-center rounded-[7px] text-[10px] font-bold text-white not-italic"
            style={{ background: 'var(--rt-brand-gradient)' }}
          >
            rt
          </span>
          {appName}
        </>
      ),
      children: <VersionSwitcher />,
    },
    githubUrl: `https://github.com/${gitConfig.user}/${gitConfig.repo}`,
  };
}
