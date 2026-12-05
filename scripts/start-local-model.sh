#!/bin/sh
set -eu

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
model_file=${PSB_MODEL_FILE:-"$project_dir/../models/ai-sage_GigaChat3-10B-A1.8B-Q4_K_M.gguf"}
server_bin=${LLAMA_SERVER_BIN:-$(command -v llama-server || true)}
if [ -z "$server_bin" ]; then
    server_bin="$project_dir/../models/.runtime/llama-b13000/llama-server"
fi
if [ ! -x "$server_bin" ]; then
    echo "Укажите путь к llama-server в LLAMA_SERVER_BIN." >&2
    exit 1
fi
if [ ! -r "$model_file" ]; then
    echo "Файл весов недоступен. Укажите его путь в PSB_MODEL_FILE." >&2
    exit 1
fi

exec "$server_bin" --model "$model_file" --alias gigachat-local \
    --host 127.0.0.1 --port 8081 --ctx-size 8192 --parallel 1 --no-webui
