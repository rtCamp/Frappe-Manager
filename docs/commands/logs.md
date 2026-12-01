# `fmx logs`

Show a bench's web server log, or a container's log with --service.

Without --service this reads the bench's log files on the host, so it works whether or not the bench is up. With --service the logs come from docker and that container has to be running.

This command only shows a BENCH's logs. fmx's own log lives at CLI_DIR/logs/fm.log, which is ~/frappe/logs/fm.log by default and moves with FRAPPE_MANAGER_HOME; no fmx command renders it, so read the file directly.

**Usage**:

```console
$ fmx logs BENCH [OPTIONS]
```

**Arguments**:

* `BENCH`: Bench to act on. Omit to pick from the benches you have.

**Options**:

* `--service TEXT`: Compose service whose container logs to show (frappe, nginx, redis-cache, ...).
* `-f, --follow`: Keep streaming new lines until Ctrl+C.  [default: false]

## Examples

### Read the bench's web server log

```bash
fmx logs mybench
```

### Follow it live

```bash
fmx logs mybench -f
```

### Read a container's logs instead

```bash
fmx logs mybench --service nginx -f
```

## See also

- [Logs and debugging](../reference/logs.md)
