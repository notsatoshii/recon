#!/usr/bin/env bash
# Add or replace the Agent Reach key without it touching chat, shell history or a command line.
#   bash scripts/set_key.sh        asks for the key (hidden), checks it for free, then saves it in the env file
set -euo pipefail
ENV_FILE="${RECON_ENV:-/home/recon/.recon.env}"; NAME=RECON_AGENT_REACH_KEY
read -rsp "Paste the Agent Reach key and press Enter (nothing will show): " KEY; echo
KEY="$(printf '%s' "$KEY" | tr -d '[:space:]')"
[[ "$KEY" =~ ^[A-Za-z0-9._-]{12,}$ ]] || { echo "That does not look like a key. Nothing was saved."; exit 1; }
# the free account check from the vendor's guide; the header goes in through stdin
CODE=$(printf 'header = "Authorization: Bearer %s"\n' "$KEY" | curl -sS -m 25 -K - -o /dev/null -w '%{http_code}' \
    -H 'Content-Type: application/json' -d '{"target":"account"}' https://agent-reach.ai/v1/read) || CODE=000
[ "$CODE" = 200 ] || { echo "Agent Reach did not accept the key (answer $CODE). Nothing was saved."; exit 1; }
TMP=$(mktemp "$ENV_FILE.XXXX"); trap 'rm -f "$TMP"' EXIT
{ grep -vE "^(export )?$NAME=" "$ENV_FILE" || true; printf 'export %s="%s"\n' "$NAME" "$KEY"; } > "$TMP"
chmod 600 "$TMP"; chown --reference="$ENV_FILE" "$TMP"; mv "$TMP" "$ENV_FILE"
echo "Key accepted and saved. You can go back to the chat."
