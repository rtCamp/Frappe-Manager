# fmx logs (/lookup/commands/logs)

## Usage [#usage]

```console
$ fmx logs BENCH [OPTIONS]
```

Show a bench's web server log, or a container's log with --service.

Without --service this reads the bench's log files on the host, so it works whether or not the bench is up. With --service the logs come from docker and that container has to be running.

This command only shows a BENCH's logs. fmx's own log lives at CLI_DIR/logs/fm.log, which is ~/frappe/logs/fm.log by default and moves with FRAPPE_MANAGER_HOME; no fmx command renders it, so read the file directly.

## Examples [#examples]

### Read the bench's web server log [#read-the-benchs-web-server-log]

Reads the bench's own log files on the host, so it still shows the last run when the bench is stopped (with a warning). It never shows fmx's own log: that lives at ~/frappe/logs/fm.log (CLI_DIR/logs/fm.log, moves with FRAPPE_MANAGER_HOME) and no fmx command renders it, so an fmx failure is read there directly.

```bash
fmx logs mybench
```

### Follow it live [#follow-it-live]

Streams new lines as the bench writes them. Against a stopped bench this waits on a file nothing is appending to, since there is no live process behind it; start the bench first if you want it to actually follow something.

```bash
fmx logs mybench -f
```

### Read a container's logs instead [#read-a-containers-logs-instead]

Switches the source to that service's docker container log instead of the host files, so the named service's container has to be running or fmx refuses outright; an unknown --service name lists the ones actually available rather than guessing.

```bash
fmx logs mybench --service nginx -f
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--service" placeholder="SERVICE">
Compose service whose container logs to show (frappe, nginx, redis-cache, ...).
</Option>

<Option flag="-f, --follow" default="false">
Keep streaming new lines until Ctrl+C.
</Option>
</OptionList>

## See also [#see-also]

- [Logs and debugging](/lookup/logs)