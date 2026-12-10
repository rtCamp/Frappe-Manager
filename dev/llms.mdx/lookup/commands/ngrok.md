# fmx ngrok (/lookup/commands/ngrok)

## Usage [#usage]

```console
$ fmx ngrok BENCH(/DOMAIN) [OPTIONS]
```

Expose a running bench on a public ngrok URL.

The tunnel rewrites the Host header on every request, so it reaches exactly one of the bench's hostnames: fmx ngrok BENCH/DOMAIN reaches that one, and a bare fmx ngrok BENCH reaches the bench's primary site. A bench serving several sites needs the domain named, because one tunnel cannot answer for all of them.

Needs an ngrok auth token: pass --auth-token, set NGROK_AUTHTOKEN, or save one in fmx's config.

## Examples [#examples]

### Tunnel a running bench [#tunnel-a-running-bench]

Needs the bench already running and an ngrok auth token already available from --auth-token, NGROK_AUTHTOKEN or fmx's saved config; with none of those it refuses with exit 2 instead of prompting for one.

```bash
fmx ngrok mybench
```

### Supply a token and remember it [#supply-a-token-and-remember-it]

--save-token writes this token into fmx's config so later runs need no token at all; leave both --save-token and --no-save-token off and fmx prompts once a new or different token arrives, which --non-interactive turns into a refusal naming the flag.

```bash
fmx ngrok mybench --auth-token 2abcXYZ --save-token
```

### Tunnel one alias of a multi-domain bench [#tunnel-one-alias-of-a-multi-domain-bench]

Forwards a public ngrok URL straight to shop.example.com with no authentication of its own -- anyone with the link reaches the bench, so pair with fmx auth first if it should stay restricted. The tunnel then runs until stopped: Ctrl+C closes it and exits 130, never 0.

```bash
fmx ngrok mybench/shop.example.com
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/DOMAIN)">
Bench, or BENCH/DOMAIN to reach one hostname it serves. Without a domain part, the bench's primary site is used.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="-t, --auth-token" placeholder="TEXT">
ngrok auth token. Falls back to the one saved in fmx's config.
</Option>

<Option flag="--save-token/--no-save-token">
Save this token to fmx's config for later runs, or leave the config alone. fmx asks when a new token arrives and neither flag is passed.
</Option>
</OptionList>

## See also [#see-also]

- [Domains and remote access](/tasks/point-a-domain-at-a-bench)