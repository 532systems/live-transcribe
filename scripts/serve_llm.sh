#!/usr/bin/env bash
# Serve the story service's language model on the second machine (vLLM, OpenAI-compatible, localhost:8081).
#   scripts/serve_llm.sh                 the default model: Qwen3.8-27B (NVFP4) with speculative decoding
#   KV_GB=14 GPU_FRAC=0.36 scripts/serve_llm.sh <model id or path> <served name> [extra vllm args...]
# Reads the model from the local Hugging Face cache only; nothing is fetched at start.
# Measured on a GB10: 20 tokens/s.
# Memory: the model takes 22.5 GiB, and KV_GB more for the texts being worked on: 10 GiB hold 104,500 tokens,
# 32.7 GiB in all. The most in use at once in the trials was 39,000 tokens (two talks of 3,400 words read
# side by side for the synthesis slide); a request that does not fit waits, it does not fail. That room is a
# fixed amount and not a share of the machine's memory: a share gives whatever is left over at the moment of
# loading, which depends on what else is loading just then. GPU_FRAC is needed all the same: vLLM refuses to
# start unless that share of the machine's memory is free at that moment.
cd "$(dirname "$0")/.."
MODEL="${1:-nvidia/Qwen3.8-27B-NVFP4}"; NAME="${2:-qwen38-27b}"
if [ $# -ge 2 ]; then shift 2; else set -- --speculative-config '{"method":"mtp","num_speculative_tokens":3}'; fi
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 DO_NOT_TRACK=1 VLLM_NO_USAGE_STATS=1
# max-num-seqs 4: a minute's description and the two summaries can be written at the same time
exec .venv-llm/bin/vllm serve "$MODEL" --host 127.0.0.1 --port 8081 --served-model-name "$NAME" \
  --gpu-memory-utilization "${GPU_FRAC:-0.30}" --kv-cache-memory-bytes "$(( ${KV_GB:-10} * 1024 * 1024 * 1024 ))" \
  --max-model-len 32768 --max-num-seqs 4 --reasoning-parser qwen3 "$@"
