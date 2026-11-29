#!/bin/bash
# Shared native Q&A loop. Each mode supplies its initial recording and STT.

configure_wake_overrides() {
    local wake_style="${JARVIS_WAKE_RESPONSE_STYLE:-auto}"
    case "${wake_style,,}" in
        auto|casual) export JARVIS_OVERRIDE_JARVIS_RESPONSE_STYLE="${wake_style,,}" ;;
        *) export JARVIS_OVERRIDE_JARVIS_RESPONSE_STYLE="auto" ;;
    esac

    if [ -n "${JARVIS_WAKE_QA_WORD_LIMIT:-}" ]; then
        export JARVIS_OVERRIDE_JARVIS_QA_WORD_LIMIT="$JARVIS_WAKE_QA_WORD_LIMIT"
    fi
    if [ -n "${JARVIS_WAKE_MULTI_TURN_WORD_LIMIT:-}" ]; then
        export JARVIS_OVERRIDE_JARVIS_MULTI_TURN_WORD_LIMIT="$JARVIS_WAKE_MULTI_TURN_WORD_LIMIT"
    fi
    if [ -n "${JARVIS_WAKE_STATUS_UPDATE_DEBOUNCE_MS:-}" ]; then
        export JARVIS_OVERRIDE_STATUS_UPDATE_DEBOUNCE_MS="$JARVIS_WAKE_STATUS_UPDATE_DEBOUNCE_MS"
    fi
}

normalize_control_phrase() {
    printf '%s' "$1" \
        | tr '[:upper:]' '[:lower:]' \
        | sed -E 's/^[[:space:][:punct:]]+//; s/[[:space:][:punct:]]+$//; s/[[:space:]]+/ /g'
}

run_native_questions() {
    local wake_session=false
    if [ "${1:-}" = "--wake-session" ]; then
        wake_session=true
        shift
    fi

    local followup_seconds="${JARVIS_WAKE_FOLLOWUP_SECONDS:-4}"
    if [[ "$wake_session" == true && ! "$followup_seconds" =~ ^([0-9]|10)$ ]]; then
        echo "⚠️ JARVIS_WAKE_FOLLOWUP_SECONDS must be a whole number from 0 to 10. Using 4." >&2
        followup_seconds=4
    fi

    local timestamp mic_wav transcript_file transcript control_phrase dismissal
    local result result_fd error_log speech normalized_speech ok spoken_question
    local history='[]'
    local -a history_options=() voice_options=()
    if [ "$wake_session" = true ]; then
        voice_options=(--voice-origin native)
    fi
    local followup=0
    local max_followups=2
    timestamp=$(date +"%Y-%m-%d-%H%M%S")
    mic_wav="$AUDIO_DIR/mic/mic-${timestamp}.wav"
    mkdir -p "$AUDIO_DIR/mic" "$AUDIO_DIR/logs"
    configure_wake_overrides

    if [ -n "${1:-}" ]; then
        transcript="$1"
        echo "📝 Using provided transcript: $transcript"
    else
        echo "🎤 Speak your question… (auto-stops after ${POST_SIL}s silence or ${MAX_RECORD_TIME}s max)"
        record_initial_question "$mic_wav"
        echo "📝 Transcribing…"
        if ! transcript=$(transcribe_question "$mic_wav"); then
            echo "❌ Transcription failed." >&2
            return 1
        fi
        if [ -z "$transcript" ]; then
            echo "❌ No speech detected." >&2
            return 1
        fi
        echo "🙋 You asked: $transcript"
    fi

    # Keep the workers' cleanup waits outside the conversation's mic/playback loop.
    NATIVE_ORCHESTRATOR_PIDS=()
    trap 'if [ "${#NATIVE_ORCHESTRATOR_PIDS[@]}" -gt 0 ]; then wait "${NATIVE_ORCHESTRATOR_PIDS[@]}" || true; fi' EXIT

    while true; do
        control_phrase=$(normalize_control_phrase "$transcript")
        if [ "$wake_session" = true ]; then
            dismissal=${control_phrase#hey, }
            dismissal=${dismissal#hey }
            case "$dismissal" in
                "i didn't call you"|"i didn’t call you"|"i did not call you")
                    echo "Wake dismissed. Returning to listening."
                    return 0
                    ;;
            esac
        fi
        case "$control_phrase" in
            bye|goodbye) return 0 ;;
            exit|quit|"stop listening"|"go to sleep"|sleep)
                echo "🛑 Exit command detected. Stopping wake loop."
                "$SAY_SCRIPT" "Okay, stopping wake word listening."
                return 20
                ;;
        esac

        transcript_file="$AUDIO_DIR/logs/qa-${timestamp}.txt"
        printf '%s\n' "$transcript" > "$transcript_file"
        error_log="/dev/null"
        if [ "$MODE" = "cloud" ]; then
            error_log="$AUDIO_DIR/logs/orchestrator-${timestamp}.stderr"
        fi
        echo "🧠 Processing with orchestrator..."
        exec {result_fd}< <(exec python3 "$PROJECT_ROOT/orchestrator/orchestrator_v2.py" \
            --json --voice-progress --request-source voice --reply-before-cleanup \
            "${voice_options[@]}" "${history_options[@]}" "$MODE" -- "$transcript" <<<"$history" 2>"$error_log")
        NATIVE_ORCHESTRATOR_PIDS+=("$!")
        IFS= read -r result <&"$result_fd" || true
        exec {result_fd}<&-
        if [ -z "$result" ] || ! jq -e . >/dev/null 2>&1 <<<"$result"; then
            echo "❌ Orchestrator returned invalid JSON" >&2
            if [ -s "$error_log" ]; then
                echo "   stderr (last 20 lines):" >&2
                tail -20 "$error_log" >&2
            fi
            return 1
        fi

        speech=$(jq -r '.speech // empty' <<<"$result")
        ok=$(jq -r '.ok' <<<"$result")
        if [ -z "$speech" ]; then
            echo "❌ Orchestrator returned no speech" >&2
            if [ -s "$error_log" ]; then
                tail -20 "$error_log" >&2
            fi
            return 1
        fi

        echo "🤖 Response: $speech"
        echo "🗣️ Speaking the answer..."
        normalized_speech=$(python3 "$PROJECT_ROOT/bin/tts-normalize.py" -- "$speech")
        normalized_speech="${normalized_speech:-Done. I shared the details in chat.}"
        "$SAY_SCRIPT" "$normalized_speech"
        echo "✅ Saved:"
        echo "   Your question text : $transcript_file"
        echo "   Your question audio: $mic_wav"

        if [ "$ok" != "true" ]; then
            # A rejected delivery request can be clarified in the wake session.
            if [ "$wake_session" != true ] || ! jq -e '
                .error_code == "invalid_voice_delivery" and
                .completion == "rejected" and .retry_safe == false
            ' >/dev/null <<<"$result"; then
                return 1
            fi
        fi
        if [[ "$wake_session" != true || "$followup_seconds" == 0 ||
              -n "${JARVIS_TTS_OUTPUT_FILE:-}" || "$normalized_speech" != *"?"* ]] ||
            (( followup >= max_followups )); then
            return 0
        fi

        followup=$((followup + 1))
        # Keep the initial recording name and give each continuation its own artifacts.
        timestamp="${timestamp%%-followup-*}-followup-${followup}"
        mic_wav="$AUDIO_DIR/mic/mic-${timestamp}.wav"
        spoken_question=$(python3 "$PROJECT_ROOT/bin/record-wake-followup.py" \
            "$mic_wav" "$IN_DEV" "$RATE" "$CHAN" "$MAX_RECORD_TIME" \
            "$MIC_HIGHPASS_HZ" "$PRE_SIL" "$START_THRESH" "$POST_SIL" "$STOP_THRESH" \
            --start-seconds "$followup_seconds" \
            <<<"$normalized_speech")
        [ -n "$spoken_question" ] || return 0

        history=$(jq -c --arg user "$transcript" --arg reply "$spoken_question" \
            '. + [{role:"user", content:$user[:2048]}, {role:"assistant", content:$reply[-2048:]}] | .[-8:]' <<<"$history")
        history_options=(--voice-history-stdin)
        echo "📝 Transcribing…"
        if ! transcript=$(transcribe_question "$mic_wav"); then
            echo "❌ Follow-up transcription failed." >&2
            return 1
        fi
        [ -n "${transcript//[[:space:]]/}" ] || return 0
        echo "🙋 You asked: $transcript"
    done
}
