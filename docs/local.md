# Local Neon proxy

Use this adapter to run the PLE Hermes entry against an OpenAI-compatible development model. It serves only `POST /v1/chat/completions`. Both `gemini-4-neon` and `google-cloud/gemini-4-neon` map to the configured `DEV_MODEL`. Mark results with the **actual provider and model**. A substitute model's score does not measure Neon quality.

## 1. Check the proxy offline

From the harness root, run the HTTP tests. They use temporary files, dummy credentials and ephemeral loopback ports.

```sh
uv run --locked pytest -v tests/test_local_proxy.py
git check-ignore -v local.env
```

The mock checks both model names, the outgoing bearer token and payload, local rejections, status forwarding and log redaction. The SSE test holds the upstream open until the client receives its first event.

## 2. Configure the host

Use two separate files so the provider secret stays with the proxy. Both repositories ignore `*.env`. Create each file with owner-only permissions (for example, use `umask 077` before creating it). Replace every placeholder locally. Use a fresh random proxy key, distinct from the provider key.

In `dekpan-harness/local.env` put

```dotenv
MODEL_PROXY_KEY=<random-proxy-key>
DEV_BASE_URL=https://provider.example/v1
DEV_API_KEY=<provider-key>
DEV_MODEL=<provider-chat-model>
SEND_REASONING_EFFORT=0
```

The proxy reads literal `NAME=value` lines, matching single or double quotes, and full-line comments. Use one assignment per name. There is no shell expansion or inline comment parsing. Keep keys and model IDs free of whitespace. Use a trusted HTTPS base URL without credentials, query parameters or the final `/chat/completions`. A bare origin defaults to `/v1`. HTTP is permitted for loopback development servers.

In `../ple/local.env` put only the kit settings for this check

```dotenv
MODEL_PROXY_URL=http://localhost:4000
MODEL_PROXY_KEY=<same-random-proxy-key>
```

Keep the provider key out of the kit file, submission manifest, command line, screenshots and PR evidence. Verify the files are ignored with `git check-ignore local.env` in each repository. If a credential is exposed, revoke it before sharing further diagnostics.

## 3. Start the proxy

Run this in the harness directory. The default bind is `127.0.0.1:4000`. Use Ctrl+C to stop it.

```sh
uv run python tools/local_neon_proxy.py --env-file local.env
```

The proxy accepts one `Authorization: Bearer <MODEL_PROXY_KEY>` header and a JSON body with Content-Length up to 32 MiB. It sends a fresh bearer header using only `DEV_API_KEY`. It drops top-level reasoning and thinking controls by default. Set `SEND_REASONING_EFFORT=1` to forward `reasoning_effort` to a compatible provider. Stream options and SSE events pass through, including usage and the final marker.

### Docker networking

The kit translates localhost to `host.docker.internal` inside Docker. A container's own loopback points to the container. If Docker cannot reach the host's loopback listener, stop the first proxy and explicitly enable the wider bind on a trusted development machine.

```sh
uv run python tools/local_neon_proxy.py --env-file local.env --host 0.0.0.0 --port 4000
```

This opens **all IPv4 interfaces** and uses plain HTTP. Restrict inbound traffic to the Docker network with the host firewall, keep the kit URL at `http://localhost:4000`, and stop the listener after testing. Never expose it publicly. Check the host gateway mapping and port conflicts if connections fail. If changing `--port`, update the kit URL too.

## 4. Run the kit smoke check

Use a second terminal. The first command validates the manifest offline once dependencies are installed. The second requires Docker, a running proxy and a provider that supports streaming and tool calls. It can incur provider charges.

```sh
cd ../ple
uv run python -m kit validate ../dekpan-harness
uv run python -m kit check ../dekpan-harness --env-file local.env
```

Check the model probe, serve startup, file creation, MCP and cancellation stages individually. The official probe tries `max_completion_tokens` first and can retry with `max_tokens` after a matching 400. A successful probe proves connectivity. Full readiness also requires the committed dev artifacts described in the [PLE guide](https://github.com/google-research/ple/blob/40357c967e22240509792623c54ffd4a61e044d3/docs/artifacts.md). Configure a separate judge endpoint before running judge-based evaluations because this proxy serves only the two Neon aliases.

## Troubleshooting and redaction

- Local 401 means the bearer header is missing, duplicated or incorrect. Local 403 means the model is outside the alias list. Neither request reaches the provider.
- The proxy forwards provider error status codes with a generic message, an optional numeric Retry-After and the kit's parameter hint when applicable. A connection failure before headers returns 502. It never follows redirects.
- Request logging is disabled. Successful model responses and streams are relayed as received, so treat their contents as private. Share only sanitized status codes, model identifiers, stage results and timings. Remove authorization headers, keys, prompts, task data and provider responses from evidence.
