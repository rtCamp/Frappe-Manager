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
  // Command pages are generated from the Typer app as subcommand (h2 or h3) ->
  // "Examples" (h3 or h4) -> one heading per example (h4 or h5): a bench with
  // several subcommands and several examples each turns into a TOC rail of 50+
  // entries, with each example title ranked the same as the subcommand it
  // belongs to. Dropping depth > 3 keeps subcommands navigable and leaves the
  // example headings as real anchors (still linked, still deep-linkable) without
  // listing them in the rail. No other section nests this deep, so the cap is
  // scoped to `/lookup/commands/*` rather than applied site-wide.
  const inCommands = page.slugs[0] === 'lookup' && page.slugs[1] === 'commands';
  const toc = inCommands ? page.data.toc.filter((item) => item.depth <= 3) : page.data.toc;
  // fumadocs-ui runs this through its own withBasePath, which reads import.meta.env.BASE_URL,
  // a Vite convention that is undefined under Next: it resolves to "/" and the copy-markdown
  // button fetches a path that does not exist once the site is served under a basePath.
  const markdownUrl = `${process.env.NEXT_PUBLIC_BASE_PATH ?? ''}/llms.mdx${page.url}.md`;
  // page.path is the GENERATED mdx under content/docs, which is gitignored: an edit link
  // pointing there 404s on GitHub. Writers edit docs/**/*.mdx directly, byte-for-byte what
  // `website/scripts/sync-content.mjs` copies in, so the real source is the same path under docs/.
  const sourcePath = `docs/${page.path}`;

  return (
    <DocsPage toc={toc} full={page.data.full}>
      {/* Landing only: rtCamp's faint square grid, the same texture the launch
          film's background carries. Scoped to the rtcamp palette in global.css,
          so data-palette="orange" removes it with everything else. */}
      {<div className={page.slugs.length === 0 ? "rt-landing-grid" : "rt-page-grid"} aria-hidden />}
      {/* Landing page only: the title's last word gets the rtCamp hero gradient.
          .rt-hero-gradient is palette-scoped in global.css, so under
          data-palette="orange" the span renders as plain text. */}
      <DocsTitle>
        {page.slugs.length === 0 && page.data.title.includes(' ') ? (
          <>
            {page.data.title.slice(0, page.data.title.lastIndexOf(' ') + 1)}
            <span className="rt-hero-gradient">{page.data.title.slice(page.data.title.lastIndexOf(' ') + 1)}</span>
          </>
        ) : (
          page.data.title
        )}
      </DocsTitle>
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
