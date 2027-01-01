#!/usr/bin/env bash
# First-start bootstrap for hosts that give a plain Python container (no Docker).
# Downloads the engine and the four voices, installs the Python pieces, starts the bot.
set -uo pipefail

BASE="${SRTTS_BASE:-$(pwd)}"
cd "$BASE" || exit 1
HF="https://huggingface.co/AhmedWaelOmran/srtts-models/resolve/main"

mkdir -p "$BASE/bin" "$BASE/models/ar/voices" "$BASE/models/en/voices"

echo "[bootstrap] python deps"
python3 -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
python3 -m pip install --quiet requests pypdf python-docx imageio-ffmpeg || echo "[bootstrap] pip had trouble, continuing"

if [ ! -x "$BASE/bin/ptts" ]; then
  echo "[bootstrap] engine binary"
  curl -sSL --retry 3 -o /tmp/ptts.tar.gz \
    https://github.com/gradium-ai/xn-ptts/releases/download/v0.10.2/ptts-0.10.2-x86_64-unknown-linux-gnu.tar.gz \
    && tar xzf /tmp/ptts.tar.gz -C /tmp \
    && cp /tmp/ptts-0.10.2-x86_64-unknown-linux-gnu/ptts "$BASE/bin/ptts" \
    && chmod +x "$BASE/bin/ptts"
fi

for lang in ar en; do
  for f in config.json tokenizer.json tokenizer_config.json processor_config.json chat_template.jinja generation_config.json; do
    if [ ! -s "$BASE/models/$lang/$f" ]; then
      echo "[bootstrap] $lang/$f"
      curl -sSL --retry 3 -o "$BASE/models/$lang/$f" "$HF/models/$lang/$f"
    fi
  done
  if [ ! -s "$BASE/models/$lang/model.q4k.gguf" ]; then
    echo "[bootstrap] $lang weights (60 MB)"
    curl -sSL --retry 3 -o "$BASE/models/$lang/model.q4k.gguf" "$HF/models/$lang/model.q4k.gguf"
  fi
done

for v in ar/voices/hasnaa3 ar/voices/marwan ar/voices/ahmed en/voices/ryan; do
  name=$(basename "$v")
  if [ ! -s "$BASE/models/$v.safetensors" ]; then
    echo "[bootstrap] voice $name"
    curl -sSL --retry 3 -o "$BASE/models/$v.safetensors" "$HF/models/$v.safetensors"
  fi
done

echo "[bootstrap] starting"
exec python3 "$BASE/bot.py"
