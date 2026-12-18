import { llms, loader } from 'fumadocs-core/source';
import { docsRoute } from './shared';
import { defineDocs } from 'fumadocs-mdx/macro';
import { applyMdxPreset } from 'fumadocs-mdx/config';
import { remarkMdxMermaid } from 'fumadocs-core/mdx-plugins';
import { metaSchema, pageSchema } from 'fumadocs-core/source/schema';

const docs = defineDocs({
  // content/docs is a symlink to the repo's docs/, which is the authored MDX
  // since the bake. Next refuses to load a source file outside its own root, so
  // the link keeps the real tree where the app can read it.
  dir: 'content/docs',
  docs: {
    schema: pageSchema,
    // `applyMdxPreset` is the same builder fumadocs-mdx uses for its own
    // defaults (GFM, headings, images, TOC, structured data…); calling it
    // ourselves keeps those while splicing `remarkMdxMermaid` in, which turns
    // ```mermaid fences into `<Mermaid chart="...">` before syntax
    // highlighting ever sees them, so the raw source (incl. any leading
    // `%%{init: ...}%%` directive) reaches the Mermaid component untouched.
    // `addLanguageClass` keeps shiki's `language-<id>` on the rendered <code>,
    // which is the only place the language survives to the browser: it is what
    // components/code-block.tsx reads to label an untitled block.
    mdxOptions: applyMdxPreset({
      remarkPlugins: [remarkMdxMermaid],
      rehypeCodeOptions: { addLanguageClass: true },
    }),
    postprocess: {
      includeProcessedMarkdown: true,
    },
  },
  meta: {
    schema: metaSchema,
  },
});

// See https://fumadocs.dev/docs/headless/source-api for more info
export const source = loader({
  baseUrl: docsRoute,
  source: docs.toFumadocsSource(),
  plugins: [],
});

export const docsLlms = llms(source, {
  renderPage: async (page) => `# ${page.data.title} (${page.url})

${await page.data.getText('processed')}`,
  // link to the files under `/llms.mdx`
  renderUrl: (item) => (/^\/.*\.(md|txt)$/.test(item.url) ? `/llms.mdx${item.url}` : item.url),
});
