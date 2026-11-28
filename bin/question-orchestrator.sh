#!/bin/bash
# Jarvis Voice Assistant - Question Handler with Orchestrator (Cloud)
# Records audio, transcribes, routes through orchestrator, and speaks response
#
# Examples:
#   ./bin/question-orchestrator.sh
#   ./bin/question-orchestrator.sh "turn off the kitchen light"
#   # no args: listen from mic; with text: skip recording, run full orchestrator
set -euo pipefail

# Get project root
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Load config
source "$PROJECT_ROOT/lib/config_loader.sh"
load_config "cloud"

# Keep wake-word sensitivity separate from question-recording silence detection.
# THRESH remains a compatibility fallback for older private config files.
START_THRESH="${START_THRESH:-${THRESH:-3%}}"
STOP_THRESH="${STOP_THRESH:-${THRESH:-5%}}"
MIC_HIGHPASS_HZ="${MIC_HIGHPASS_HZ:-300}"

MODE=cloud
SAY_SCRIPT="$PROJECT_ROOT/bin/say.sh"
mkdir -p "$AUDIO_DIR/recordings"

record_initial_question() {
    local mic_wav="$1"
    local sox_error attempt bytes
    # Record user's question (retry if wake listener still holds the mic)
    sox_error=$(mktemp)
    for attempt in 1 2 3 4 5; do
        if sox -t alsa "$IN_DEV" \
            -r "$RATE" -c "$CHAN" -b 16 \
            "$mic_wav" \
            trim 0 "$MAX_RECORD_TIME" \
            highpass "$MIC_HIGHPASS_HZ" \
            silence 1 "$PRE_SIL" "$START_THRESH" 1 "$POST_SIL" "$STOP_THRESH" \
            2> >(tee "$sox_error" >&2); then
            break
        fi
        if grep -qiE 'busy|resource busy' "$sox_error" && [ "$attempt" -lt 5 ]; then
            echo "⏳ Mic busy (attempt ${attempt}/5), waiting for wake listener to release…" >&2
            sleep 0.5
            continue
        fi
        echo "❌ Recording failed:" >&2
        cat "$sox_error" >&2
        rm -f "$sox_error"
        return 1
    done
    rm -f "$sox_error"
    bytes=$(stat -c%s "$mic_wav" || echo 0)
    if [ "$bytes" -lt 20000 ]; then
        echo "⚠️ Very short recording ($bytes bytes). Try speaking louder/longer." >&2
        return 1
    fi
}

transcribe_question() {
    python3 "$PROJECT_ROOT/bin/stt.py" --mode cloud "$1"
}

source "$PROJECT_ROOT/bin/question-orchestrator-common.sh"
run_native_questions "$@"
