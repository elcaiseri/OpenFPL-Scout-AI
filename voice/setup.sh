#!/bin/bash
# Composio sandbox: install the voice tools, then speak lines.json in the background. Usage: bash setup.sh
cd "$(dirname "$0")"
pip install -q kokoro-onnx==0.6.1 soundfile av faster-whisper 2>&1 | grep -v notice | tail -2
B=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
for f in voices-v1.0.bin:28214398 kokoro-v1.0.onnx:325532387 kokoro-v1.0.int8.onnx:92361271; do
  n=${f%%:*}; [ "$(stat -c %s $n 2>/dev/null)" = "${f##*:}" ] || curl -sSL --retry 3 --max-time 170 -o $n $B/$n
done
python3 tts.py run lines.json
