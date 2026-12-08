'use client';

import { useEffect, useState } from 'react';
import { DynamicCodeBlock } from 'fumadocs-ui/components/dynamic-codeblock';

/** `{branch}` is substituted everywhere it appears, which is the point: the
 *  script form carries the branch TWICE (the raw.githubusercontent path the
 *  script is fetched from, and the `--branch` it is passed), and a reader who
 *  edited only one of them would fetch develop's script and install a feature
 *  branch with it. */
const TEMPLATES: Record<string, string> = {
  script:
    "curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash -s -- --yes --branch {branch}",
  uv: 'uv tool install --python 3.14 --force --reinstall git+https://github.com/rtcamp/frappe-manager@{branch}',
  pipx: 'pipx install --python 3.14 --force git+https://github.com/rtcamp/frappe-manager@{branch}',
};

const BRANCHES_URL = 'https://api.github.com/repos/rtCamp/Frappe-Manager/branches?per_page=100';

/** One fetch per page, shared by all three commands: the list is identical and
 *  the unauthenticated API allows 60 requests an hour per IP. */
let branchesPromise: Promise<string[]> | null = null;

async function loadBranches(): Promise<string[]> {
  branchesPromise ??= fetch(BRANCHES_URL)
    .then((r) => (r.ok ? r.json() : []))
    .then((rows: { name: string }[]) => rows.map((b) => b.name))
    .catch(() => []);
  return branchesPromise;
}

export function BranchCommand({ method }: { method: keyof typeof TEMPLATES }) {
  const [branch, setBranch] = useState('develop');
  const [branches, setBranches] = useState<string[]>([]);

  // The list is a convenience, never a gate: a typed name that GitHub has not
  // heard of still produces a command, because a branch can be pushed between
  // this fetch and the install, and rate-limited readers get an empty list.
  useEffect(() => {
    let live = true;
    void loadBranches().then((names) => {
      if (live) setBranches(names);
    });
    return () => {
      live = false;
    };
  }, []);

  const command = TEMPLATES[method].replaceAll('{branch}', branch.trim() || 'develop');
  const listId = `fm-branches-${method}`;

  return (
    <div className="not-prose my-4">
      <label className="mb-2 flex items-center gap-2 text-sm">
        <span className="text-fd-muted-foreground">Branch</span>
        <input
          value={branch}
          onChange={(e) => setBranch(e.target.value)}
          list={listId}
          spellCheck={false}
          placeholder="develop"
          className="w-64 rounded-md border border-fd-border bg-fd-card px-2 py-1 font-mono text-[13px] outline-none focus:border-fd-primary"
        />
      </label>
      <datalist id={listId}>
        {branches.map((name) => (
          <option key={name} value={name} />
        ))}
      </datalist>
      <DynamicCodeBlock lang="bash" code={command} />
    </div>
  );
}
