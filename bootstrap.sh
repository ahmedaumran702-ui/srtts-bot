#!/usr/bin/env bash
# First-start bootstrap for hosts that give a plain Python container (no Docker).
# Downloads the engine and the four voices, installs the Python pieces, starts the bot.
set -uo pipefail

BASE="${SRTTS_BASE:-$(pwd)}"
cd "$BASE" || exit 1
HF="https://huggingface.co/AhmedWaelOmran/srtts-models/resolve/main"

mkdir -p "$BASE/bin" "$BASE/models/ar/voices" "$BASE/models/en/voices"

pip_try() {
  for i in 1 2 3 4; do
    if python3 -m pip install --quiet --no-cache-dir --retries 10 --timeout 60 "$@"; then
      return 0
    fi
    echo "[bootstrap] retry $i for $*"
    sleep 4
  done
  return 1
}

echo "[bootstrap] python deps"
python3 -m pip --version || true
pip_try requests || echo "[bootstrap] requests FAILED"
pip_try pypdf || echo "[bootstrap] pypdf FAILED"
pip_try python-docx || echo "[bootstrap] python-docx FAILED"
pip_try ptts || echo "[bootstrap] ptts wheel FAILED"
pip_try numpy || echo "[bootstrap] numpy FAILED"
if command -v ffmpeg >/dev/null 2>&1; then
  echo "[bootstrap] system ffmpeg found: $(command -v ffmpeg)"
else
  echo "[bootstrap] no system ffmpeg, trying imageio-ffmpeg"
  pip_try imageio-ffmpeg || echo "[bootstrap] imageio-ffmpeg FAILED"
fi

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

python3 - <<'PY'
import importlib
missing = [m for m in ("requests", "pypdf", "docx") if not importlib.util.find_spec(m)]
print("[bootstrap] missing modules:", missing or "none")
PY

echo "[bootstrap] arch: $(uname -m)"
echo "[bootstrap] cpu: $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2)"
echo "[bootstrap] flags: $(grep -m1 '^flags' /proc/cpuinfo | cut -d: -f2 | tr ' ' '\n' | grep -E '^(avx|avx2|avx512f|f16c|fma|bmi1|bmi2|sse4_1|sse4_2|popcnt)$' | sort | tr '\n' ' ')"
"$BASE/bin/ptts" --version 2>&1 | head -5
echo "[bootstrap] ptts exit: $?"
command -v ffmpeg || echo "[bootstrap] no system ffmpeg"
python3 -c "import imageio_ffmpeg; print('[bootstrap] imageio ffmpeg:', imageio_ffmpeg.get_ffmpeg_exe())" 2>&1 | tail -1

if [ -s "$BASE/models/en/voices/ryan.safetensors" ] && [ ! -s "$BASE/models/ar/voices/ryan.safetensors" ]; then
  cp "$BASE/models/en/voices/ryan.safetensors" "$BASE/models/ar/voices/ryan.safetensors"
fi

python3 - <<'PYEOF'
import os
try:
    import ptts
    print("[bootstrap] ptts wheel:", ptts.build_info())
    t = ptts.TTS(model=os.path.join(os.getcwd(), "models", "ar"), lang="ar", quant="q4k", voice="hasnaa3")
    a = t.synth("اختبار سريع")
    print("[bootstrap] wheel synth OK, samples:", len(a), "sr:", t.sample_rate)
except Exception as exc:
    print("[bootstrap] wheel synth FAILED:", repr(exc)[:300])
PYEOF

echo "[bootstrap] starting"
exec python3 "$BASE/bot.py"
