#!/bin/bash
# Jarvis Voice Assistant - Question Handler with Orchestrator (Local)
# Records audio, transcribes, routes through orchestrator, and speaks response
#
# Examples:
#   ./bin/question-orchestrator-local.sh
#   ./bin/question-orchestrator-local.sh "what's on my calendar today"
#   # no args: listen from mic; with text: skip recording, run full orchestrator
set -euo pipefail

# Get project root
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Load config
source "$PROJECT_ROOT/lib/config_loader.sh"
load_config "local"

# Keep wake-word sensitivity separate from question-recording silence detection.
# THRESH remains a compatibility fallback for older private config files.
START_THRESH="${START_THRESH:-${THRESH:-3%}}"
STOP_THRESH="${STOP_THRESH:-${THRESH:-5%}}"
MIC_HIGHPASS_HZ="${MIC_HIGHPASS_HZ:-300}"

MODE=local
SAY_SCRIPT="$PROJECT_ROOT/bin/say-local.sh"
mkdir -p "$AUDIO_DIR/tts"

record_initial_question() {
    local mic_wav="$1"
    sox -t alsa "$IN_DEV" \
        -r "$RATE" -c "$CHAN" -b 16 \
        "$mic_wav" \
        trim 0 "$MAX_RECORD_TIME" \
        highpass "$MIC_HIGHPASS_HZ" \
        silence 1 "$PRE_SIL" "$START_THRESH" 1 "$POST_SIL" "$STOP_THRESH"
}

transcribe_question() {
    python3 "$PROJECT_ROOT/bin/stt.py" --mode local "$1"
}

source "$PROJECT_ROOT/bin/question-orchestrator-common.sh"
run_native_questions "$@"
