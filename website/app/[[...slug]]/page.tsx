import { source } from '@/lib/source';
import {
  DocsBody,
  DocsPage,
  DocsTitle,
  MarkdownCopyButton,
  ViewOptionsPopover,
} from 'fumadocs-ui/layouts/docs/page';
import { notFound } from 'next/navigation';
import { getMDXComponents } from '@/components/mdx';
import type { Metadata } from 'next';
import { createRelativeLink } from 'fumadocs-ui/mdx';
import { getPageImageUrl, gitConfig } from '@/lib/shared';

export default async function Page(props: PageProps<'/[[...slug]]'>) {
  const params = await props.params;
  const page = source.getPage(params.slug);
  if (!page) notFound();

  const MDX = page.data.body;
  // fumadocs-ui runs this through its own withBasePath, which reads import.meta.env.BASE_URL,
  // a Vite convention that is undefined under Next: it resolves to "/" and the copy-markdown
  // button fetches a path that does not exist once the site is served under a basePath.
  const markdownUrl = `${process.env.NEXT_PUBLIC_BASE_PATH ?? ''}/llms.mdx${page.url}.md`;
  // page.path is the GENERATED mdx under content/docs, which is gitignored: an edit link
  // pointing there 404s on GitHub. Writers edit docs/**/*.md, which docs_to_mdx.py reads.
  const sourcePath = `docs/${page.path.replace(/\.mdx$/, '.md')}`;

  return (
    <DocsPage toc={page.data.toc} full={page.data.full}>
      <DocsTitle>{page.data.title}</DocsTitle>
      {/* No DocsDescription: the description is derived from the page's own first
          sentence, so rendering it here opened all 75 pages by saying the same
          sentence twice. It still feeds the sidebar, cards, search and llms.txt. */}
      <div className="flex flex-row gap-2 items-center border-b pb-6">
        <MarkdownCopyButton markdownUrl={markdownUrl} />
        <ViewOptionsPopover
          markdownUrl={markdownUrl}
          githubUrl={`https://github.com/${gitConfig.user}/${gitConfig.repo}/blob/${gitConfig.branch}/${encodeURI(sourcePath)}`}
        />
      </div>
      <DocsBody>
        <MDX
          components={getMDXComponents({
            // this allows you to link to other pages with relative file paths
            a: createRelativeLink(source, page),
          })}
        />
      </DocsBody>
    </DocsPage>
  );
}

export async function generateStaticParams() {
  return source.generateParams();
}

export async function generateMetadata(props: PageProps<'/[[...slug]]'>): Promise<Metadata> {
  const params = await props.params;
  const page = source.getPage(params.slug);
  if (!page) notFound();

  return {
    title: page.data.title,
    description: page.data.description,
    openGraph: {
      images: getPageImageUrl(page).url,
    },
  };
}
