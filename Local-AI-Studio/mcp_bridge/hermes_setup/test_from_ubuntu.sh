#!/usr/bin/env bash
set -euo pipefail

# Run this on a remote client or VM after setting LOCAL_HUMANIZER_TOKEN
HOST="${LOCAL_HUMANIZER_HOST:-127.0.0.1}"
PORT="${LOCAL_HUMANIZER_PORT:-8765}"
TOKEN="${LOCAL_HUMANIZER_TOKEN:-}"

echo "1) Checking Tailscale + bridge health (no auth)..."
curl -fsS --max-time 5 "http://${HOST}:${PORT}/health"
echo ""

if [ -z "${TOKEN}" ]; then
  echo "Set LOCAL_HUMANIZER_TOKEN first (from Windows bridge_config.json), e.g.:"
  echo "  export LOCAL_HUMANIZER_TOKEN='...'"
  exit 1
fi

echo "2) Checking authenticated GPU & model status..."
curl -fsS --max-time 10 \
  -H "Authorization: Bearer ${TOKEN}" \
  "http://${HOST}:${PORT}/api/status"
echo ""

echo "3) Checking MCP Streamable HTTP tools/list handshake..."
curl -fsS --max-time 15 \
  -X POST "http://${HOST}:${PORT}/mcp" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
echo ""
echo "All checks passed! Hermes can now use local_humanizer over Tailscale."
