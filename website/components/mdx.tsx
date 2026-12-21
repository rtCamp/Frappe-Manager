import defaultMdxComponents from 'fumadocs-ui/mdx';
import { Arg, ArgList } from '@/components/arg-list';
import { BranchCommand } from '@/components/branch-command';
import { CodeBlock, InlineCode } from '@/components/code-block';
import { Mermaid } from '@/components/mermaid';
import { Option, OptionList } from '@/components/option-list';
import { PropertyFooter, PropertyFooterItem } from '@/components/property-footer';
import { PropertyMeta } from '@/components/property-meta';
import { Steps, Step } from 'fumadocs-ui/components/steps';
import { Tabs, Tab } from 'fumadocs-ui/components/tabs';
import type { MDXComponents } from 'mdx/types';

export function getMDXComponents(components?: MDXComponents) {
  return {
    ...defaultMdxComponents,
    pre: CodeBlock,
    code: InlineCode,
    Arg,
    ArgList,
    BranchCommand,
    Mermaid,
    Option,
    OptionList,
    PropertyFooter,
    PropertyFooterItem,
    PropertyMeta,
    Steps,
    Step,
    Tabs,
    Tab,
    ...components,
  } satisfies MDXComponents;
}

export const useMDXComponents = getMDXComponents;

declare global {
  type MDXProvidedComponents = ReturnType<typeof getMDXComponents>;
}
