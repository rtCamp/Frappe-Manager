# Exposing a local bench temporarily (/tasks/expose-a-local-bench-temporarily)

Tunnel a local bench to a public URL without touching DNS or deploying anywhere:

```bash
fmx ngrok mybench --auth-token YOUR_TOKEN --save-token   # first run: save the token
fmx ngrok mybench                                        # later runs reuse it
```

The command prints the public `https://*.ngrok-free.app` URL to use as your webhook endpoint or OAuth redirect URI while it keeps running.

Check it worked: fmx prints `Ingress established at: <url>` once the tunnel is live, and that URL should answer exactly like `http://mybench.localhost` does directly.

## Before you start [#before-you-start]

- The bench must already be running: `fmx start mybench` first.
- An ngrok auth token, from an ngrok account. The token can also come from `NGROK_AUTHTOKEN` or fmx's config instead of `--auth-token`.
- `fmx ngrok` asks whether to save a new token when neither `--save-token` nor `--no-save-token` is passed.

<Callout type="warn" title="The URL is not stable">
The tunnel lives only while the command runs, and without a paid ngrok plan the URL changes on every run. Anything registered with a third party, a Google OAuth redirect URI, a webhook endpoint, has to be updated each time.
</Callout>

## If it does not work [#if-it-does-not-work]

| Symptom | Cause | Fix |
|---|---|---|
| `fmx ngrok` refuses immediately with exit code 2 | No auth token reachable from `--auth-token`, `NGROK_AUTHTOKEN`, or fmx's saved config | Pass `--auth-token`, set `NGROK_AUTHTOKEN`, or run once with `--save-token` |
| The tunnel fails to establish, with a short error message | ngrok rejected the request; fmx scrubs the auth token out of the message before printing it | Read the rest of the message; check the token on [ngrok's dashboard](https://dashboard.ngrok.com) |

Treat this as a development convenience, not a deployment mechanism. To serve a bench publicly on a fixed address, use a server with real DNS instead: see [Pointing a domain at a bench](/tasks/point-a-domain-at-a-bench) and [Issuing a certificate](/tasks/issue-https-certificate).