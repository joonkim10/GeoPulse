#!/usr/bin/env bash
set -euo pipefail

MODEL="${GEOPULSE_LOCAL_LLM_MODEL:-Qwen/Qwen3.5-27B-GPTQ-Int4}"
PORT="${GEOPULSE_LOCAL_LLM_PORT:-18765}"
MAX_MODEL_LEN="${GEOPULSE_LOCAL_LLM_MAX_LENGTH:-8192}"
GPU_MEMORY_UTILIZATION="${GEOPULSE_LOCAL_LLM_GPU_MEMORY_UTILIZATION:-0.90}"
MAX_NUM_SEQS="${GEOPULSE_LOCAL_LLM_MAX_NUM_SEQS:-4}"

if ! command -v vllm >/dev/null 2>&1; then
  echo "vLLM is not installed in this RunPod environment." >&2
  exit 1
fi
if ! command -v nvidia-smi >/dev/null 2>&1 || ! nvidia-smi -L | grep -Eq "RTX 4090|RTX PRO 6000"; then
  echo "This startup profile expects an RTX 4090 or RTX PRO 6000." >&2
  exit 1
fi

# vLLM sleep control is required so GLiNER and embedding stages can release VRAM.
export VLLM_SERVER_DEV_MODE=1
export HF_HOME="${HF_HOME:-/workspace/model-cache/huggingface}"
export HUGGINGFACE_HUB_CACHE="${HUGGINGFACE_HUB_CACHE:-$HF_HOME/hub}"
if [[ -n "${GEOPULSE_LOCAL_LLM_API_KEY:-}" ]]; then
  export VLLM_API_KEY="$GEOPULSE_LOCAL_LLM_API_KEY"
fi

args=(
  serve "$MODEL"
  --host "${GEOPULSE_LOCAL_LLM_HOST:-127.0.0.1}"
  --port "$PORT"
  --tensor-parallel-size 1
  --max-model-len "$MAX_MODEL_LEN"
  --max-num-seqs "$MAX_NUM_SEQS"
  --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION"
  --dtype auto
  --quantization moe_wna16
  --reasoning-parser qwen3
  --enable-sleep-mode
  --disable-log-requests
)

exec vllm "${args[@]}"
