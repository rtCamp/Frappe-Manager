## `fm ngrok`

Create ngrok tunnel for bench.

Provisions a public URL for local benches using ngrok; requires an auth token either via flag or config.

**Usage**:

```console
$ fm ngrok BENCHNAME [OPTIONS]
```

**Arguments**:

* `BENCHNAME`: Name of the bench.

**Options**:

* `-t, --auth-token`: Ngrok authentication token
* `-d, --domain`: Fixed ngrok domain to use instead of a random address. Must belong to the ngrok account of the auth token.
* `--save-token/--no-save-token`: Save or don't save the ngrok auth token to config for future use


## Examples

### Create ngrok tunnel for bench

Creates a public ngrok tunnel for the bench using a specified auth token.

```bash
fm ngrok mybench --auth-token YOUR_TOKEN
```

### Use saved auth token from config

Uses an auth token stored in FM configuration to create the tunnel without passing it on the command line.

```bash
fm ngrok mybench
```

### Use a fixed ngrok domain

Starts the tunnel on a fixed domain (your free ngrok dev domain or a reserved/custom domain on the same account as the auth token), so the public address stays the same across restarts.

```bash
fm ngrok mybench --domain my-name.ngrok-free.app
```
