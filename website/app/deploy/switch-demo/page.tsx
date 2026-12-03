// TEMPORARY: proves the two components the old (zensical/mkdocs) site could not
// render — numbered <Steps> and a titled code block — against real content
// converted by hand from docs/deploy/pipeline.md. Delete this route once the
// docs_to_mdx.py converter emits <Steps> for top-level ordered lists and the
// generated /deploy/pipeline page carries the same content for real.
import {
  DocsBody,
  DocsDescription,
  DocsPage,
  DocsTitle,
} from 'fumadocs-ui/layouts/docs/page';
import { Steps, Step } from 'fumadocs-ui/components/steps';
import { Callout } from 'fumadocs-ui/components/callout';
import { Card, Cards } from 'fumadocs-ui/components/card';
import { DynamicCodeBlock } from 'fumadocs-ui/components/dynamic-codeblock';

const toc = [
  { title: 'The switch pipeline', url: '#the-switch-pipeline', depth: 2 },
  { title: 'The maintenance window', url: '#the-maintenance-window', depth: 2 },
  { title: 'Go deeper', url: '#go-deeper', depth: 2 },
];

const switchCommand = `$ fmx switch prodbench local/mybench:v2 --maintenance never
  Maintenance window: never (this run only); fmx cannot check that this migration only adds things`;

export default function Page() {
  return (
    <DocsPage toc={toc}>
      <DocsTitle>How a switch works</DocsTitle>
      <DocsDescription>
        The pipeline every <code>fmx switch</code> runs, the maintenance window it may
        raise, and the rolling swap that moves traffic.
      </DocsDescription>
      <DocsBody>
        <h2 id="the-switch-pipeline">The switch pipeline</h2>
        <p>
          Forward deploys and rollbacks are the same pipeline pointed at different
          images. Everything before the swap is reversible: an abort puts the bench
          back as it was.
        </p>

        <Steps>
          <Step>
            <h3>Fetch the image onto the daemon</h3>
            <p>
              The switch gets the image pair, app and nginx, onto the target daemon
              before anything else is touched.
            </p>
          </Step>
          <Step>
            <h3>Snapshot and re-pin the compose files</h3>
            <p>
              A one-shot boot check runs, then the compose files are snapshotted and
              pinned to the new image.
            </p>
          </Step>
          <Step>
            <h3>Page, drain, dump</h3>
            <p>
              If this run migrates, the maintenance page goes up; workers drain, then
              the DB dump is taken.
            </p>
          </Step>
          <Step>
            <h3>Migrate and swap</h3>
            <p>
              From the first site&apos;s migrate onward, a failure parks the bench
              instead of unwinding it.
            </p>
          </Step>
        </Steps>

        <Callout
          title="The DB dump is exact."
          icon={
            <span
              aria-hidden
              className="block size-5 shrink-0 rounded-full"
              style={{ background: 'linear-gradient(115deg, #ff6e42, #AB3A6C)' }}
            />
          }
        >
          It&apos;s taken after the workers have drained, and, when a schema step put
          it up, with requests already on the maintenance page, so restoring it loses
          nothing that happened before the migrate.
        </Callout>

        <h2 id="the-maintenance-window">The maintenance window</h2>
        <p>
          Set it with <code>[switch].maintenance</code>, or override one run with{' '}
          <code>--maintenance</code>.
        </p>

        <table>
          <thead>
            <tr>
              <th>Value</th>
              <th>Sequence</th>
              <th>Use it when</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>
                <code>drain</code>
              </td>
              <td>page UP → drain → dump → migrate → swap → page DOWN</td>
              <td>the migration is not additive</td>
            </tr>
            <tr>
              <td>
                <code>migrate</code>
              </td>
              <td>drain (site still serving) → page UP → dump → migrate → swap → page DOWN</td>
              <td>the drain is the long part</td>
            </tr>
            <tr>
              <td>
                <code>never</code>
              </td>
              <td>drain → dump → migrate → rolling swap, no page at any point</td>
              <td>you assert the migration only adds</td>
            </tr>
          </tbody>
        </table>

        <DynamicCodeBlock
          lang="bash"
          code={switchCommand}
          codeblock={{ title: 'terminal — fmx switch' }}
        />

        <h2 id="go-deeper">Go deeper</h2>
        <Cards>
          <Card href="#" title="Switch hooks →" description="Run your own scripts at fixed points of a deploy." />
          <Card href="#" title="Rollback →" description="Back to the previous release, with or without the database." />
          <Card href="#" title="Transports →" description="Registry, airgap, CI, CPU architectures." />
        </Cards>
      </DocsBody>
    </DocsPage>
  );
}
