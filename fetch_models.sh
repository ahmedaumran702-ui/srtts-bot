#!/usr/bin/env bash
# Download the SRTTS model files and voices into /app/models at image build time.
set -euo pipefail
B="https://huggingface.co/AhmedWaelOmran/srtts-models/resolve/main"
mkdir -p /app/models/ar/voices /app/models/en/voices

for lang in ar en; do
  for f in config.json tokenizer.json tokenizer_config.json processor_config.json chat_template.jinja generation_config.json; do
    curl -sSL --retry 3 -o "/app/models/$lang/$f" "$B/models/$lang/$f"
  done
  curl -sSL --retry 3 -o "/app/models/$lang/model.q4k.gguf" "$B/models/$lang/model.q4k.gguf"
done

curl -sSL --retry 3 -o /app/models/ar/voices/ahmed.safetensors   "$B/models/ar/voices/ahmed.safetensors"
curl -sSL --retry 3 -o /app/models/ar/voices/hasnaa3.safetensors "$B/models/ar/voices/hasnaa3.safetensors"
curl -sSL --retry 3 -o /app/models/ar/voices/marwan.safetensors  "$B/models/ar/voices/marwan.safetensors"
curl -sSL --retry 3 -o /app/models/en/voices/ryan.safetensors    "$B/models/en/voices/ryan.safetensors"

ls -l /app/models/ar /app/models/en /app/models/ar/voices /app/models/en/voices
