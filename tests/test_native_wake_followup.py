"""Native wake follow-ups use the same mic and a bounded conversation history."""

from __future__ import annotations

import io
import math
import os
import runpy
import shutil
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RECORDER = ROOT / "bin/record-wake-followup.py"


def write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}")
    path.chmod(0o755)


@pytest.mark.parametrize("mode", ["cloud", "local"])
@pytest.mark.parametrize(
    ("scenario", "captures", "last_event", "exit_status"),
    [
        ("reply", 1, "played:See you tomorrow.", 0),
        ("quiet", 1, "capture", 0),
        ("stop", 1, "played:Okay, stopping wake word listening.", 20),
        ("farewell", 1, "capture", 0),
        ("initial-farewell", 0, None, 0),
        ("initial-dismissal", 0, None, 0),
        ("initial-never-mind", 0, None, 0),
        ("initial-not-talking", 0, None, 0),
        ("dismissal", 1, "capture", 0),
        ("nevermind-followup", 1, "capture", 0),
        ("appended-request", 0, "played:Reminder cancelled.", 0),
        ("statement", 0, "played:See you tomorrow.", 0),
        ("disabled", 0, "played:Did you mean tomorrow?", 0),
        ("custom-window", 1, "played:See you tomorrow.", 0),
        ("two-replies", 2, "played:Anything else?", 0),
        ("failed-result", 0, "played:Did you mean tomorrow?", 1),
        ("delivery-clarification", 1, "played:Reminder set for the office.", 0),
        ("standalone-delivery-clarification", 0, "played:Which speaker would you like?", 1),
        ("failed-playback", 0, "playback failed", 12),
        ("standalone", 0, "played:Did you mean tomorrow?", 0),
    ],
)
def test_native_wake_session(tmp_path, mode, scenario, captures, last_event, exit_status):
    if not shutil.which("jq"):
        pytest.skip("Native Q&A requires jq")
    script_name = f"question-orchestrator{'-local' if mode == 'local' else ''}.sh"
    checkout = tmp_path / "checkout"
    script_dir = checkout / "bin"
    script_dir.mkdir(parents=True)
    (checkout / "lib").mkdir()
    for name in (script_name, "question-orchestrator-common.sh"):
        shutil.copyfile(ROOT / "bin" / name, script_dir / name)
    shutil.copyfile(ROOT / "lib/voice_dismissal.py", checkout / "lib/voice_dismissal.py")
    (checkout / "lib/config_loader.sh").write_text(
        'load_config() {\n'
        '    AUDIO_DIR="$TEST_AUDIO_DIR"\n'
        '    IN_DEV=test RATE=16000 CHAN=1 PRE_SIL=0.1 POST_SIL=2 MAX_RECORD_TIME=20\n'
        '    JARVIS_WAKE_FOLLOWUP_SECONDS="$TEST_FOLLOWUP_SECONDS"\n'
        '}\n'
    )
    say = "say-local.sh" if mode == "local" else "say.sh"
    write_executable(script_dir / say, '''
if [[ "$TEST_SCENARIO" == "failed-playback" ]]; then
    echo 'playback failed' >> "$TEST_EVENTS"
    exit 12
fi
printf 'played:%s\n' "$1" >> "$TEST_EVENTS"
''')
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    write_executable(fake_bin / "sox", 'truncate -s 30000 "${10}"\n')
    write_executable(fake_bin / "python3", '''
case "$1" in
    */stt.py)
        [[ "$2" == "--mode" && "$3" == "$TEST_MODE" && -s "$4" ]]
        if [[ "$4" != *-followup-* ]]; then
            if [[ "$TEST_SCENARIO" == "initial-farewell" ]]; then
                echo 'Bye.'
            elif [[ "$TEST_SCENARIO" == "initial-dismissal" ]]; then
                echo 'Hey, I didn’t call you.'
            elif [[ "$TEST_SCENARIO" == "initial-never-mind" ]]; then
                echo 'Hey Jarvis, never mind…'
            elif [[ "$TEST_SCENARIO" == "initial-not-talking" ]]; then
                echo 'Hey, I wasn’t talking to you.'
            elif [[ "$TEST_SCENARIO" == "appended-request" ]]; then
                echo 'Never mind, cancel my reminder.'
            else
                echo 'Remind me to water the plants.'
            fi
        elif [[ "$TEST_SCENARIO" == "stop" ]]; then
            echo 'Stop listening.'
        elif [[ "$TEST_SCENARIO" == "farewell" ]]; then
            echo 'Goodbye!'
        elif [[ "$TEST_SCENARIO" == "dismissal" ]]; then
            echo 'I did not call you.'
        elif [[ "$TEST_SCENARIO" == "nevermind-followup" ]]; then
            echo 'hey,never mind'
        elif [[ "$TEST_SCENARIO" == "delivery-clarification" ]]; then
            echo 'Office, please.'
        elif [[ "$4" == *-followup-2.wav ]]; then
            echo 'Nine.'
        else
            echo 'Yes.'
        fi
        ;;
    */voice_dismissal.py) exec "$TEST_PYTHON" "$@" ;;
    */orchestrator_v2.py)
        if [[ "$TEST_SCENARIO" != standalone* ]]; then
            [[ " $* " == *" --voice-origin native "* ]]
        fi
        case "${@: -1}" in
            'Remind me to water the plants.'|'Never mind, cancel my reminder.')
                [[ " $* " != *" --voice-history-stdin "* ]]
                ok=true
                answer='Did you mean tomorrow?'
                if [[ "$TEST_SCENARIO" == "statement" ]]; then answer='See you tomorrow.'; fi
                if [[ "$TEST_SCENARIO" == "appended-request" ]]; then answer='Reminder cancelled.'; fi
                if [[ "$TEST_SCENARIO" == "failed-result" ]]; then ok=false; fi
                if [[ "$TEST_SCENARIO" == *delivery-clarification ]]; then
                    printf '%s\n' '{"ok":false,"speech":"Which speaker would you like?","error_code":"invalid_voice_delivery","completion":"rejected","retry_safe":false}'
                else
                    jq -cn --argjson ok "$ok" --arg speech "$answer" '{ok:$ok, speech:$speech}'
                fi
                # Keep the first orchestrator in cleanup until the test releases it.
                for ((attempt=0; attempt<600; attempt++)); do
                    if [[ -e "$TEST_RELEASE" ]]; then
                        touch "$TEST_CLEANED"
                        exit 0
                    fi
                    sleep 0.01
                done
                exit 3
                ;;
            'Yes.')
                [[ " $* " == *" --voice-history-stdin "* && ! -e "$TEST_RELEASE" ]]
                jq -e '
                    . == [{role:"user",content:"Remind me to water the plants."},
                          {role:"assistant",content:"Did you mean tomorrow?"}]
                ' >/dev/null
                answer='See you tomorrow.'
                if [[ "$TEST_SCENARIO" == "two-replies" ]]; then answer='At nine?'; fi
                jq -cn --arg speech "$answer" '{ok:true, speech:$speech}'
                ;;
            'Office, please.')
                [[ " $* " == *" --voice-history-stdin "* && ! -e "$TEST_RELEASE" ]]
                jq -e '
                    . == [{role:"user",content:"Remind me to water the plants."},
                          {role:"assistant",content:"Which speaker would you like?"}]
                ' >/dev/null
                printf '{"ok":true,"speech":"Reminder set for the office."}\n'
                ;;
            'Nine.')
                [[ " $* " == *" --voice-history-stdin "* && ! -e "$TEST_RELEASE" ]]
                jq -e '
                    . == [{role:"user",content:"Remind me to water the plants."},
                          {role:"assistant",content:"Did you mean tomorrow?"},
                          {role:"user",content:"Yes."},
                          {role:"assistant",content:"At nine?"}]
                ' >/dev/null
                printf '{"ok":true,"speech":"Anything else?"}\n'
                ;;
            *) exit 2 ;;
        esac
        ;;
    */tts-normalize.py) printf '%s\n' "${@: -1}" ;;
    */record-wake-followup.py)
        [[ ! -e "$TEST_RELEASE" ]]
        [[ "${@: -2:1}" == "--start-seconds" && "${@: -1}" == "${TEST_FOLLOWUP_SECONDS:-4}" ]]
        question=$(cat)
        [[ "$(tail -n 1 "$TEST_EVENTS")" == "played:$question" ]]
        echo 'capture' >> "$TEST_EVENTS"
        if [[ "$TEST_SCENARIO" != "quiet" ]]; then
            # A short "yes" can be below the initial cloud WAV size threshold.
            truncate -s 8500 "$2"
            echo "$question"
        fi
        ;;
    *) exit 2 ;;
esac
''')
    events = tmp_path / "events"
    release = tmp_path / "release"
    cleaned = tmp_path / "cleaned"
    audio = tmp_path / "audio"
    env = dict(
        os.environ,
        PATH=f"{fake_bin}:{os.environ['PATH']}",
        TEST_AUDIO_DIR=str(audio),
        TEST_EVENTS=str(events),
        TEST_RELEASE=str(release),
        TEST_CLEANED=str(cleaned),
        TEST_SCENARIO=scenario,
        TEST_FOLLOWUP_SECONDS={"custom-window": "2", "disabled": "0"}.get(scenario, ""),
        TEST_MODE=mode,
        TEST_PYTHON=sys.executable,
    )
    env.pop("JARVIS_TTS_OUTPUT_FILE", None)
    arg = "Remind me to water the plants." if scenario.startswith("standalone") else "--wake-session"
    with subprocess.Popen(
        ["bash", str(script_dir / script_name), arg],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        observed = []
        try:
            if last_event is None:
                process.wait(timeout=4)
            else:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline and process.poll() is None:
                    observed = events.read_text().splitlines() if events.exists() else []
                    if observed and observed[-1] == last_event:
                        break
                    time.sleep(0.01)
        finally:
            release.touch()
            _, stderr = process.communicate(timeout=5)
        assert (observed[-1] if observed else None) == last_event, stderr
        assert process.returncode == exit_status, stderr
    assert cleaned.exists() is (not scenario.startswith("initial-"))
    final_events = events.read_text().splitlines() if events.exists() else []
    assert (final_events[-1] if final_events else None) == last_event
    assert final_events.count("capture") == captures
    if scenario == "reply":
        assert next((audio / "logs").glob("qa-*-followup-1.txt")).read_text().strip() == "Yes."
    if scenario == "delivery-clarification":
        assert next((audio / "logs").glob("qa-*-followup-1.txt")).read_text().strip() == "Office, please."
    if scenario in {"quiet", "farewell"}:
        assert not list((audio / "logs").glob("qa-*-followup-*.txt"))


def test_speech_that_starts_in_the_window_can_finish_after_it():
    record_pcm = runpy.run_path(str(RECORDER))["record_pcm"]
    command = [
        sys.executable, "-c",
        "import os, time; os.write(1, b'first'); time.sleep(0.9); os.write(1, b'last')",
    ]
    assert record_pcm(command, 2, 0.8) == b"firstlast"


def test_silent_recorder_expires_without_waiting_for_the_full_recording():
    record_pcm = runpy.run_path(str(RECORDER))["record_pcm"]
    assert record_pcm([sys.executable, "-c", "import time; time.sleep(5)"], 2, 0.1) == b""


@pytest.mark.parametrize(
    ("spoken", "question", "tone_seconds", "recording_limit"),
    [
        ("Did you mean tomorrow? [pause:0.4s]", "Did you mean tomorrow?", 0.2, 20),
        ("Did you mean tomorrow? I scheduled it.", "", 0.2, 20),
        ("Did you mean tomorrow?", "", 3, 1),
    ],
)
def test_recorder_question_and_recording_limit(
    tmp_path, monkeypatch, capsys, spoken, question, tone_seconds, recording_limit,
):
    if not shutil.which("sox"):
        pytest.skip("Native audio capture requires SoX")
    rate = 16_000
    source, output = tmp_path / "fixture.wav", tmp_path / "followup.wav"
    tone = [
        int(14_000 * math.sin(2 * math.pi * 440 * sample / rate))
        for sample in range(int(rate * tone_seconds))
    ]
    with wave.open(str(source), "wb") as fixture:
        fixture.setparams((1, 2, rate, 0, "NONE", ""))
        fixture.writeframes(b"\x00\x00" * (rate // 2))
        fixture.writeframes(struct.pack(f"<{len(tone)}h", *tone))
        fixture.writeframes(b"\x00\x00" * (3 * rate))

    namespace = runpy.run_path(str(RECORDER))
    recorder = namespace["record_pcm"]
    main = namespace["main"]

    def record_fixture(command, max_speech_seconds, start_seconds):
        assert command[4:7] == ["-t", "alsa", "test-device"]
        assert start_seconds == 3
        return recorder([*command[:4], "-t", "wav", str(source), *command[7:]], max_speech_seconds, start_seconds)

    monkeypatch.setitem(main.__globals__, "record_pcm", record_fixture)
    monkeypatch.setattr(sys, "stdin", io.StringIO(spoken))
    monkeypatch.setattr(sys, "argv", [
        str(RECORDER), str(output), "test-device", str(rate), "1", str(recording_limit),
        "300", "0.1", "3%", "2.0", "5%", "--start-seconds", "3",
    ])
    assert main() == 0
    assert capsys.readouterr().out.strip() == question
    assert output.exists() is bool(question)
    if question:
        with wave.open(str(output), "rb") as recorded:
            assert recorded.getframerate() == rate
            assert recorded.getnchannels() == 1
            assert 0 < recorded.getnframes() < 10_000
