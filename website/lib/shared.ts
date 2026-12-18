import { createGetUrl } from 'fumadocs-core/source';

export const appName = 'Frappe Manager';
export const docsRoute = '/';
export const docsImageRoute = '/og/docs';

// Mirrors the fork-handling step in `.github/workflows/pages.yml`
// ("Point the docs at the repo they are built from"): on a fork running the
// deploy workflow manually, these point at the fork's own repo instead of
// hardcoding rtcamp upstream. The workflow sets the env vars; local dev and
// `just` builds fall back to the real repo.
export const gitConfig = {
  user: process.env.NEXT_PUBLIC_GITHUB_USER ?? 'rtcamp',
  repo: process.env.NEXT_PUBLIC_GITHUB_REPO ?? 'frappe-manager',
  // Docs are authored and published from `develop`, same as zensical's
  // `edit_uri` (see pages.yml), not `main`.
  branch: process.env.NEXT_PUBLIC_GITHUB_BRANCH ?? 'develop',
};

const getImageUrl = createGetUrl(docsImageRoute);

// `createGetUrl` returns a root-relative path with no basePath, same gap as
// fumadocs-core's url helper in search/client (see components/search.tsx):
// it has no idea the whole export is served under a basePath. Next's own
// metadata resolver doesn't add one either (it only combines `metadataBase`
// with the path as-is), so without this every `og:image` would 404 one
// level up from where the file actually sits.
const basePath = process.env.NEXT_PUBLIC_BASE_PATH ?? '';

export function getPageImageUrl(page: { slugs: string[]; locale?: string }) {
  const segments = [...page.slugs, 'image.png'];

  return { segments, url: basePath + getImageUrl(segments, page.locale) };
}
