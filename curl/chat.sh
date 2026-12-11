#!/bin/sh
# export SOMENODES_API_KEY=sp_live_...
curl -s https://api.somenodes.com/v1/models | head -c 400; echo
curl -s https://api.somenodes.com/v1/chat/completions \
  -H "Authorization: Bearer $SOMENODES_API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"somenodes/qwen3.5-9b","messages":[{"role":"user","content":"Say hello in five words."}]}'
