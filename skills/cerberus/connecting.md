# Connecting a harness to Cerberus

For whoever sets up the agent (opencode, pi, or any harness that speaks MCP). Done once.

## What you need

- Cerberus's address in the LAN or over VPN, e.g. `http://<server>:8080`. The API is not reachable from the
  internet, by design.
- A token from Cerberus's `.env`:
  - `CERBERUS_READ_TOKEN` — reads Incoming and the calendar. Give agents this one unless they should choose.
  - `CERBERUS_DECIDE_TOKEN` — the same, plus the choices (add, reject, apply, undo, release).
  - Both empty in `.env` = no API at all.
- Keep the token out of config files you share: put it in an environment variable (e.g. `CERBERUS_TOKEN`).

## MCP (preferred)

Streamable HTTP at `<address>/mcp`, with the token as a Bearer header. The read token gets the reading tools; the
decide token also gets the choosing tools.

opencode (`opencode.json`, global or per project):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "cerberus": {
      "type": "remote",
      "url": "http://<server>:8080/mcp",
      "headers": { "Authorization": "Bearer {env:CERBERUS_TOKEN}" },
      "enabled": true
    }
  }
}
```

Other harnesses need the same three things: the URL, the type "remote / streamable HTTP", and the
`Authorization: Bearer <token>` header.

## HTTP (no MCP)

Give the agent `CERBERUS_URL=http://<server>:8080` and `CERBERUS_TOKEN=<token>` in its environment; the skill's last
section shows the calls.

## The skill

Copy this folder (`SKILL.md` and this file) to where the harness looks for skills — for opencode
`~/.config/opencode/skills/cerberus/`.

## Checking it works

```sh
curl -s -H "Authorization: Bearer $CERBERUS_TOKEN" "$CERBERUS_URL/api/v1/incoming?limit=1"   # 200 with "proposals"
curl -s -o /dev/null -w "%{http_code}\n" "$CERBERUS_URL/api/v1/incoming"                     # 401 without a token
```
