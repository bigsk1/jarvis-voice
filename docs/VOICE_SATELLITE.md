# Voice satellite (Echo Show running TECHO5)

An old Echo Show in another room can be a second Jarvis microphone and speaker.
The Echo runs [TECHO5](https://github.com/HuskerMinion/techo5), which replaces
Fire OS and detects "Hey Jarvis" on the device. Jarvis answers with the same
speech providers, voice, tools, and response style as the wake listener on the
Jarvis host. Home Assistant is not needed.

This is optional and off by default. Nothing starts unless
`JARVIS_SATELLITE_ENABLED=true` is set.

## How a turn works

1. The Echo hears "Hey Jarvis" and records the request.
2. It streams the recording to the Jarvis host, which transcribes it with
   `bin/stt.py` (the mode's `STT_PROVIDER`).
3. It sends the text to the host's chat endpoint. Jarvis runs it as a voice turn
   through the orchestrator, with `JARVIS_WAKE_RESPONSE_STYLE` and the wake word
   limits applied.
4. It sends the reply to the host for speech. `say.sh` or `say-local.sh`
   generates it with the mode's `TTS_PROVIDER`, and the Echo plays it.

The service runs in the mode the wake listener was started in: `./jarvis`
serves the satellite in cloud mode, `./jarvis-local` in local mode. It stops
when the wake listener stops.

Native wake and Echo requests give the model voice context before it chooses
tools. The guidance accounts for accidental activation and recorded background
speech, and allows clear short follow-ups. The transcript remains the user
message.

To dismiss the current voice turn, say **never mind**, **I didn't call you**,
or **I wasn't talking to you** as a standalone phrase. Jarvis also recognizes
**nevermind**, **I did not call you**, and **I was not talking to you**. The Echo
replies “Okay.” and skips the chat model, tools, and Reflection queue for that
utterance. The native listener returns to listening. You can start the
dismissal with “Hey,” “Jarvis,” or “Hey Jarvis,” and Jarvis accepts dropped
apostrophes in transcripts. Any request already underway continues. See
[voice evidence in Reflections](INTELLIGENCE_LAYER.md#voice-evidence-in-reflections)
for voice turns that do reach the model.

## Set up the Echo

Follow TECHO5's [getting started guide](https://github.com/HuskerMinion/techo5/blob/main/docs/getting-started.md).
The install unlocks the bootloader and erases Fire OS. It can brick the device.
Supported models are the Echo Show 5 (1st and 2nd gen) and the Echo Show 8
(1st gen); the Show 8 2nd gen has its own install.

The USB cable is used only to install. Afterwards the Echo reaches the Jarvis
host over Wi-Fi. It does not need the internet for voice: a firewall rule that
allows only the Jarvis host is enough. Give the Echo a fixed address. TECHO5
uses the internet only for update checks, network time, radio, and weather. With
the internet blocked, set **Network → Time server** on its setup page to a time
server on your network so its clock stays right.

## Enable the service

Add these to the mode file of each wake mode you use (`config/cloud.env`,
`config/local.env`):

```bash
JARVIS_SATELLITE_ENABLED=true
JARVIS_SATELLITE_KEY=<long random key>
JARVIS_SATELLITE_HOST=<this host's LAN address>
JARVIS_SATELLITE_ALLOWED_IPS=<the Echo's address>
```

`JARVIS_SATELLITE_CHAT_PORT` (default `8879`) and
`JARVIS_SATELLITE_SPEECH_PORT` (default `10300`) change the ports. Restart the
wake listener. It prints a `Satellite ready` line with the addresses in use.

Only this host and the addresses in `JARVIS_SATELLITE_ALLOWED_IPS` are served.
The speech protocol has no key of its own, so that list is what keeps other
devices on the network from using your speech providers. The chat endpoint also
requires the key.

## Firewall rules

Allow these TCP connections between the Echo's fixed address and the Jarvis
host's LAN address (`JARVIS_SATELLITE_HOST`). Use the configured port if you
changed a default.

| Feature | Source | Destination | Destination port |
| --- | --- | --- | --- |
| Wake word chat | Echo | Jarvis host | `8879` |
| Wake word speech (STT and TTS) | Echo | Jarvis host | `10300` |
| Scheduled Echo playback command | Jarvis host | Echo | `6053` |
| Scheduled Echo audio fetch | Echo | Jarvis host | `10401` |

On UniFi, allow each required direction across VLANs before the applicable deny
rule. The Echo can stay blocked from the internet. The last two rules are
required only for scheduled results and reminders that speak on the Echo.

On the Jarvis host, allow incoming TCP `8879`, `10300`, and, for scheduled
playback, `10401` from the Echo address in UFW. For example, replace these
documentation addresses with the Echo and Jarvis host addresses:

```bash
sudo ufw allow in proto tcp from 192.0.2.7 to 198.51.100.8 port 10401
```

TCP `6053` is on the Echo. If UFW also restricts outbound traffic from Jarvis,
allow outgoing TCP `6053` to the Echo address.

## Point the Echo at Jarvis

Open the Echo's setup page (`http://<echo address>:8181/setup`), then **Voice →
Voice assistant**:

| Field | Value |
| --- | --- |
| Answered by | Speech and a chat model, directly |
| Speech to text | `<host address>:10300` |
| Text to speech | `<host address>:10300` |
| Voice | leave empty |
| Chat model endpoint | `http://<host address>:8879/v1` |
| Key | the value of `JARVIS_SATELLITE_KEY` |

Set the wake word to **Hey Jarvis** on the device (swipe down, **Sound**,
**Wake word**).

## Connect a remote Echo over Tailscale

Join Jarvis and the Echo to the same tailnet using [TECHO5's Tailscale setup](https://github.com/HuskerMinion/techo5/blob/main/docs/tailscale.md).
Use the Jarvis host's Tailscale address in the Echo's chat, speech-to-text, and
text-to-speech fields. Keep `JARVIS_SATELLITE_HOST` on the host's LAN address and
set `JARVIS_SATELLITE_EXTRA_HOSTS` to the host's Tailscale address. Both settings
use explicit IP addresses when extra listeners are configured. Extra hosts take
a comma-separated list. If an extra address is unavailable at startup, the
primary listener still starts. Restart the wake listener when that address is
available again.

Add the Echo's Tailscale IP to `JARVIS_SATELLITE_ALLOWED_IPS`. Allow TCP `8879`
and `10300` from the Echo to Jarvis in the tailnet policy and check that the host
firewall permits the connections. For scheduled playback, also allow TCP `6053`
from Jarvis to the Echo and TCP `10401` from the Echo to Jarvis, or use the
configured announcement port.

## Scheduled voice delivery

Register each Echo in the mode env to send scheduled results and reminders
back to the same device. The object key is a stable speaker ID. The name
is what you can say to choose that speaker. `key_file` is the installer
backup's ESPHome encryption key file.

`JARVIS_NATIVE_SPEAKER_NAME` is a spoken room or speaker name. Blank uses
`office`. `OUT_DEV` still selects the hardware for native playback.

```bash
JARVIS_NATIVE_SPEAKER_NAME=office
JARVIS_ECHO_SPEAKERS='{"living_room":{"name":"living room","address":"192.0.2.7","key_file":"/path/to/home-assistant.key"}}'
JARVIS_VOICE_ANNOUNCEMENT_PORT=10401
```

In this example, a reminder requested on the Echo plays on that Echo. An Echo
that can use voice chat without a speaker registration defaults to the host
speaker for scheduled speech. Asking to hear a result in the office selects the
host's speaker. Saying "no speech" keeps the completed result in run history
or its normal artifact destination.
[Decisions](DECISIONS.md) can assist with interpreting delivery requests when
enabled.

Echo playback uses the device's encrypted ESPHome connection. Follow the
[firewall rules](#firewall-rules) for the playback command and audio fetch.
Jarvis opens the audio listener for a single fetch and closes it afterward.
Run the scheduler on the host that owns the configured callback address. An
audio fetch confirms delivery to the device.

Each speaker can set an optional `callback_host` to a concrete Jarvis IP
address. When omitted, the audio listener uses `JARVIS_SATELLITE_HOST`. For a
remote Echo, set `address` to the Echo's Tailscale IP and `callback_host` to
Jarvis's Tailscale IP. Keep the same speaker ID when moving it so existing
reminders and scheduled tasks keep their destination.

If the Echo misses a recurring reminder, Jarvis records that occurrence as
unspoken and keeps the next occurrence scheduled.

## Set a default location for each Echo

An entry in `JARVIS_ECHO_SPEAKERS` can include `"location": "Salem, Oregon"`
and an optional `postal_code`. Jarvis identifies the registered speaker from
the connection and uses that city for location-dependent requests such as
“What's the weather here?” An explicitly requested location still takes
precedence. Jarvis uses the configured location even if you are testing the
remote device at home. The setting does not change the host time zone.

If you configure the city alone, the speaker has no default postal code.
Tools that need an exact code can ask for one. Native voice, Web, and CLI use
the mode defaults. New tasks scheduled by the Echo save its location at
creation, independently of which speaker plays the finished result.

## Limits

- Jarvis answers every request with its own tools. A timer or reminder set by
  voice is a Jarvis reminder and uses the saved speaker. TECHO5's built-in
  timers, alarms, and voice volume control require its chat model to call them.
- The Echo can play scheduled results and reminders when its announcement
  destination is configured. Spoken progress updates are off for satellite turns.
- TECHO5 waits up to 60 seconds on the chat request. The bridge sends the
  completed answer while Jarvis finishes cleaning up its MCP connections.
  If the answer is still pending at 55 seconds, the Echo asks whether to check
  again while the original turn continues. Say **yes** or ask **check my last
  request** later. Each Echo can retrieve its most recent delayed reply from
  bridge memory until another delayed turn replaces it or the bridge restarts.
  Checking never runs the original request again.
- A request and its reply are limited to about 90 seconds of recording and
  about two and a half minutes of speech.
- The wake listener on the host and the Echo do not coordinate. If both hear
  "Hey Jarvis" in the same room, both answer and a command runs twice. Keep them
  in different rooms.
- TECHO5 can reopen the mic after a question. It sends its recent conversation
  with each request made within five minutes of the last exchange, including
  requests started with the wake word. Jarvis uses up to four complete user
  and assistant exchanges from that Echo as plain text. This works with
  `AUTO_CONTEXT_ENABLED=false`.

## Troubleshooting

On the Jarvis host, follow satellite requests from the repository directory with
`tail -F logs/satellite-requests.jsonl`. The same events appear in the wake
listener's terminal or tmux pane. The file rotates at 1 MiB and keeps two older
files. An entry includes the operation, mode, source and destination addresses
and ports, outcome, duration, UTC timestamp, and HTTP status for chat. Chat
outcomes distinguish `timeout` when the Echo's reply window expires, `pending`
when a status check is still waiting, `worker_error`, and `invalid_reply`.
API keys, headers, text, and audio are excluded.

To compare a UniFi event with the bridge log, match the source port and
destination port around the event time. Each entry is written when the bridge
finishes handling the request. Traffic dropped before it reaches the bridge
does not appear here.

- **No `Satellite ready` line:** check that the mode has the bridge enabled and
  a satellite key set. Check the wake terminal for startup errors such as a
  port already being in use. Both listeners must start before the line appears.
- **The Echo says it cannot reach a server:** check the host address is listed
  in `Satellite ready`, that the Echo's address is in
  `JARVIS_SATELLITE_ALLOWED_IPS`, and that no firewall blocks the two ports.
- **Speech fails only on the Echo:** test the same mode on the host with
  `./bin/say.sh "test"` (or `say-local.sh`) and `bin/stt.py --mode <mode> <wav>`.
  The satellite uses exactly those commands.
