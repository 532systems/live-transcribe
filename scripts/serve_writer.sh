#!/usr/bin/env bash
# Serve the second language model of the story machine: the one that writes the synthesis slide
# (vLLM, OpenAI-compatible, localhost:8084). Only where config/story.local.toml names it:
#
#   [synthesis]
#   writer_url = "http://127.0.0.1:8084"
#   writer_model = "gemma4-26b"
#
#   scripts/serve_writer.sh                 Gemma 4 26B-A4B (NVFP4) from models/gemma-4-26b-a4b-nvfp4
#   KV_GB=4 GPU_FRAC=0.20 scripts/serve_writer.sh <model id or folder> <served name> [extra vllm args...]
#
# Memory: the machine is shared with the first language model and the picture and voice models, so
# this one gets a fixed amount and not a share of the whole: its weights (17 GiB loaded) plus KV_GB
# for the texts in work (2 GiB by default, room for about 50 000 tokens; the slide's prompts are a few
# thousand tokens each, four at a time). vLLM still refuses to start unless GPU_FRAC of the machine's
# memory is free (0.18 = 22 GiB), which is the right question to ask before loading.
# Measured with vLLM 0.34.0: 28 tokens/s; 23.7 GiB with KV_GB=4.
#
# Reads the model from this folder or the local Hugging Face cache only; nothing is fetched at start.
# The model is fetched once, online, with scripts/fetch_model.sh (see its head) and copied to this machine.
cd "$(dirname "$0")/.."
MODEL="${1:-models/gemma-4-26b-a4b-nvfp4}"; NAME="${2:-gemma4-26b}"
if [ $# -ge 2 ]; then shift 2; else set --; fi
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1 VLLM_NO_USAGE_STATS=1
# max-num-seqs 4: the connections are looked for three times at once, and rejected lines are rewritten side by side
# limit-mm-per-prompt: text only, so the part of the model that reads pictures is not loaded
exec .venv-llm/bin/vllm serve "$MODEL" --host 127.0.0.1 --port 8084 --served-model-name "$NAME" \
  --gpu-memory-utilization "${GPU_FRAC:-0.18}" --kv-cache-memory-bytes "$(( ${KV_GB:-2} * 1024 * 1024 * 1024 ))" \
  --max-model-len 16384 --max-num-seqs 4 \
  --reasoning-parser gemma4 --limit-mm-per-prompt '{"image":0,"video":0}' "$@"
