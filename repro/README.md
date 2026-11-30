# Repro: stdio wedge after a large `run_script` result (#672)

This reproduces the failure against the released `linux-mcp-server` 1.8.0
with a plain MCP stdio client, no OpenCode involved.

The server is started with a Unix socketpair as stdout. The gatekeeper is
pointed at a local OpenAI-compatible stub that always returns `OK`, so the
test exercises only the transport and the `run_script` output path.

## Setup

```bash
python3 -m venv /tmp/lms672-venv
/tmp/lms672-venv/bin/pip install 'linux-mcp-server==1.8.0'
```

## Run

```bash
# Client stops reading after 8 KiB of the large response.
/tmp/lms672-venv/bin/python repro/stdio_wedge.py \
  --mode partial --out /tmp/lms672-evidence

# Control: client drains the whole response before the follow-up.
/tmp/lms672-venv/bin/python repro/stdio_wedge.py \
  --mode drain --out /tmp/lms672-evidence
```

`--server` defaults to `/tmp/opencode/lms-672/venv/bin/linux-mcp-server`;
pass `--server /tmp/lms672-venv/bin/linux-mcp-server` for the setup above.

## Expected result

With 1.8.0, `partial` exits 0 and its `summary.json` shows:

- `large_response_bytes_read: 8192`
- `send_q` above zero (the pending response is larger than the socket buffer)
- `server_processed_followup: true` (the server completes
  `get_system_information`, but its response is stuck behind the large one)
- `followup: not read by client (stopped after 8 KiB)`

`drain` exits 0 with `followup: received`, `followup_is_error: false`, and
`send_q: 0`.

Each run kills its server process. Evidence, including the server log, stays
under `--out`.

The gatekeeper stub is deliberate: the report notes that the preceding
`validate_script` returned normally, so the model call is not part of the
failure. Swap `LINUX_MCP_GATEKEEPER__*` and `OPENAI_API_KEY` in the script if
you want to run the real gatekeeper.
