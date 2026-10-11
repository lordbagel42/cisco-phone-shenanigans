# Experimental Codex subscription speech

Switchboard has opt-in `codex-stt` and `codex-tts` providers for its existing
buffered speech API. Calls using `PHONE_PLATFORM_SPEECH_URL` can select them per
route, without changing Asterisk or the phone's Amp/Codex task executor. They
do **not** replace the separate ElevenLabs continuous Speech Engine. Keep a
route's conversation mode set to **Legacy** when selecting these providers.

This uses Codex **0.157.1 app-server, realtime V3, WebRTC and a ChatGPT login**.
It does not use `/audio/transcriptions`, `/audio/speech`, or an OpenAI API key.
Audio and supplied speech text leave the server for OpenAI. Account eligibility,
subscription allowance and provider data policies apply; availability is
experimental, not guaranteed by having a subscription. Dashboard polling does
not start a session or spend allowance.

## Prefer Codex recognition with Piper playback

The [reference experiment](https://ampcode.com/threads/T-01a0e1d9-362d-7599-afca-c314bfc05367)
recognized “The silver kettle costs nineteen dollars” from audio and captured
audible remote speech. However, `appendSpeech` appends **speakable context** to a
conversational model, not a verbatim synthesis request. Asked to say “Amber
lanterns glow beneath seven bridges,” it instead began “The sun sets over seven
bridges as amber lanterns flicker to life…”

**Do not use `codex-tts` for approval questions, amounts, codes, safety instructions
or other exact wording.** It can omit, change or add words, even with an exact-text
prompt. It requires an explicit `allow_non_verbatim: true` acknowledgement before
enabling. Both providers start disabled; existing defaults and route choices are
preserved. The recommended first configuration is `codex-stt` plus `piper`.

## A dedicated speech-only build is required

Stock Codex is rejected. At this tag, `clientManagedHandoffs: true` controls
forwarding backing-agent output, **not** incoming delegation. Realtime can start
or steer a Codex agent without the phone service sending `turn/start`.
Prompts, a read-only sandbox and disabled shell tools alone are insufficient.

[`deploy/codex-speech-only.patch`](deploy/codex-speech-only.patch) starts
`RealtimeHandoffAdmission` in its permanently retired state. Both incoming
handoffs and transcript-tail dispatch pass through that gate. Its only other
write also sets `retired=true`. Signaling, transcripts and `appendSpeech` do not
pass through it. This build must be dedicated to speech: it intentionally disables
realtime delegation for every session. It does not secure arbitrary other Codex
RPCs; this service never submits task turns and rejects all server tool/approval
requests.

The build script pins the upstream source
[commit for 0.157.1](https://github.com/openai/codex/commit/36650394c5b38c2990ccf2a3457165ca3e9d9726),
applies the patch, checks the official full release archive's SHA-256, builds the
main binary, and preserves all bundle helpers/resources. It writes a digest-bound
`phone-speech-build.json` receipt only after a successful build/version check.
The provider hashes `bin/codex` against this receipt before each session. This is
a trusted local build receipt, **not a cryptographic provenance signature**; keep
the bundle and receipt protected from untrusted writes. Never manufacture a
receipt for a stock binary.

Build on Linux x86_64, with Python 3.11+, Git, curl, tar, a native compiler/linker,
pkg-config, OpenSSL development headers, and rustup/cargo installed. Upstream
pins Rust 1.95.0 and may download the toolchain and locked dependencies. Allow
at least 20 GiB free (more may be needed); a cold release build can take over an
hour. The replacement binary links against the build host's native runtime;
build on the intended service OS or a compatible one. From `phone-platform`:

```sh
# Choose an unused absolute directory with an existing parent.
bash deploy/build-codex-speech.sh /absolute/unused/codex-speech-build
```

This only builds local artifacts. It neither deploys nor restarts services.
Do not replace the ordinary Codex installation used for phone task sessions.

### Build with GitHub Actions instead

The private [cisco-phone-shenanigans repository](https://github.com/lordbagel42/cisco-phone-shenanigans)
contains the build files, without phone state or credentials. Run **Actions →
Build speech-only Codex → Run workflow** on `main`, or download the artifact
from a successful existing run. After unpacking the Actions artifact ZIP:

```sh
sha256sum --check SHA256SUMS
tar -xzf codex-speech-0.157.1-linux-x86_64.tar.gz
```

Keep the entire extracted `bundle` directory and use its absolute path for
`PHONE_CODEX_BUNDLE`. The main binary targets Ubuntu 22.04's native Linux x86_64
GNU runtime (glibc 2.35 or compatible), not a fully static musl runtime. The
workflow verifies the dependency pins, CLI startup and receipt hashes before
uploading the bundle. It requires no ChatGPT login and performs no deployment.
Private-repository Actions minutes and artifact storage allowances apply.

### Install on the existing phone VM

The production target is VM 233. Keep verified bundles under
`/opt/codex-speech/releases/<archive-sha>/bundle`, with
`/opt/codex-speech/current` pointing to the chosen release directory. The files
must remain root-owned, readable/executable by `codex-phone`, and not writable
by that service user. Do not replace the ordinary task-executor Codex binary.

Create `/var/lib/codex-phone/switchboard/codex-speech` as a private 0700 directory
owned by `codex-phone`. It is inside Switchboard's existing writable sandbox
path; authentication never belongs in an application release or the bundle.
Install `requirements-codex.txt` in `/opt/phone-platform/venv`, leaving the
separate `/opt/phone-voice/venv` unchanged. Deploy the reviewed application
snapshot through the targeted Pulumi `platform` phase.

Install `deploy/codex-speech.conf` as
`/etc/systemd/system/phone-platform.service.d/codex-speech.conf`. Run
`deploy/assert-idle.py` immediately before reloading systemd and restarting only
`phone-platform.service`. Verify health, dependency imports and existing route
settings. The drop-in supplies the dedicated bundle/home paths; it does not
authenticate or enable either provider. Keep existing routes unchanged until
local login and live speech checks succeed.

## Authenticate locally, then configure Switchboard

Run the following as the service's own Unix user, with a new private directory
outside source control. The owner completes normal ChatGPT login locally.
Do not copy `auth.json` from another host/user or paste tokens into the dashboard.

```sh
export PHONE_CODEX_BUNDLE=/absolute/unused/codex-speech-build/bundle
export PHONE_CODEX_HOME=/absolute/private/phone-speech-auth
install -d -m 700 "$PHONE_CODEX_HOME"
CODEX_HOME="$PHONE_CODEX_HOME" "$PHONE_CODEX_BUNDLE/bin/codex" login --device-auth
CODEX_HOME="$PHONE_CODEX_HOME" "$PHONE_CODEX_BUNDLE/bin/codex" login status
```

Use a fresh home without `config.toml` or `AGENTS.md`. The service also rejects
effective MCP, hook, plugin, custom model-provider and endpoint configuration
before starting a thread. It launches from an empty temporary workspace with an
allowlisted environment, no inherited API keys, no project docs, no dynamic tools,
no environments, read-only sandbox, and no startup context or transcript-tail
handoff. It checks `account/read.account.type == "chatgpt"`; absent and API-key
accounts are rejected. Enterprise requirements must remain respected; a
conflicting managed configuration should be resolved by its administrator, not
bypassed.

Install the optional media dependencies in Switchboard's environment:

```sh
.venv/bin/python -m pip install -r requirements.txt -r requirements-codex.txt
```

Supply `PHONE_CODEX_BUNDLE` and `PHONE_CODEX_HOME` to the **Switchboard process**,
not just the voice bridge. Service environment changes and restarts are a
separate deployment action. Local Whisper/Piper dependencies and models remain
needed if you use them for playback or fallback.

Under **Integrations**, enable **Codex recognition (experimental)**. Under
**Phone routes**, select it for recognition and leave Piper for playback. API
equivalents (authenticated existing Switchboard API):

```text
PUT /api/v1/integrations/codex-stt
{"enabled":true}

# For optional conversational-only output, after reading the warning:
PUT /api/v1/integrations/codex-tts
{"enabled":true,"config":{"voice":"cove","allow_non_verbatim":true}}
```

The existing `PUT /api/v1/routes/{id}` and `PATCH /api/v1/settings` accept the new
provider IDs. Read the current route and preserve its other fields when changing
it. Executable paths and authentication cannot be set through these endpoints.
The dashboard's **Configured** state means opted in, not authenticated or live
tested; the detail explicitly says so.

## Media and failure contract

Each request gets a new ephemeral thread, Codex process and native `aiortc` peer.
The peer supplies an active 48 kHz mono track (silence before and after input),
an ordered `oai-events` channel, and a completed SDP offer. The service applies
the app-server SDP answer and requires both connected media and an open channel.
It continually consumes the remote audio track; this replaces the browser probe's
muted playback sink. No physical microphone, speaker, browser or audio device is
required. No public STUN service is contacted by the Python peer. Outbound
WebRTC/UDP and Codex HTTPS/WebSocket access still need to work on the service host.

- **STT:** decode/resample buffered input (maximum 30 seconds) to paced PCM;
  collect only `role=user` events. Completed parts replace pending deltas, rather
  than duplicating them. Return only after input finishes and the final completed
  part settles for 1.5 seconds. Caller `prompt`/`language` hints are not forwarded
  as realtime instructions. Assistant output is discarded.
- **Speech:** send one `appendSpeech`, keep microphone input silent, collect the
  remote Opus track as 24 kHz mono PCM WAV. The phone endpoint resamples it to
  8 kHz signed 16-bit mono. Require a completed assistant transcript, detected
  non-silent audio, and a quiet audio tail. Limit input to 1,000 characters and
  captured output to 60 seconds. Separate sessions avoid request/output mixing.
- **Completion is still heuristic:** transcript-done is a part boundary, not a
  guaranteed end-of-audio signal. The quiet-tail/settling rules can still end
  early after a long pause or time out if the provider never sends a done event.
  They require live validation; they do not establish verbatim or complete speech.
  Partial-only STT, silent TTS, provider closure, and timeout fail explicitly.
- **Lifetime:** 100-second session deadline, bounded RPC/startup waits, teardown
  on cancellation/error, no automatic cloud retry. Speech failures use the normal
  API error contract. The existing voice bridge may explicitly fall back to Piper
  on 502/503/504; STT does not silently switch providers.
- Switchboard does not save the audio or log raw transcripts, SDP or backend
  errors. Codex manages its own authentication and diagnostics in its private
  home; protect that directory and review provider retention separately.

Spoken text is untrusted transcription data here. Once returned, the existing
phone route's Amp/Home Assistant operator handles it under its own permissions.
This adapter does not grant any new tools to those operators.

## Verification and remaining limits (2026-09-27, LEGION)

Run offline checks without a login, handset or cloud use:

```sh
PYTHONPATH=. .venv/bin/python -m pytest tests -q
```

The Codex tests require `requirements-codex.txt`. They exercise provider consent,
route/default validation, digest/config guards, JSONL request denial and errors,
auth discrimination, startup signaling, cancellation, role/final-part handling,
and real local WebRTC/Opus transport. The media test uses different tones in each
direction and checks the resulting 8 kHz WAV, not just connection state.

The patch applied cleanly to the pinned upstream source; source inspection
confirmed the retired gate cannot re-open. **The patched Rust binary built
successfully in [GitHub Actions run 36343879739](https://github.com/lordbagel42/cisco-phone-shenanigans/actions/runs/36343879739).**
The first run took about 74 minutes, passing dependency-pin checks, `--version`,
`app-server --help`, and receipt-hash checks before uploading the
[Linux x86_64 bundle](https://github.com/lordbagel42/cisco-phone-shenanigans/actions/runs/36343879739/artifacts/10941428327).
The downloaded artifact's GitHub digest, tarball checksum, all four receipt
hashes, and bundled patch were verified. The artifact expires on 2026-10-27.
Only build files were published to the private repository; no phone state or
credentials were uploaded. The build performed no Codex login or deployment.

**Live subscription STT/TTS, native-peer interoperability with OpenAI, real call
latency, completion behavior and Cisco handset playback remain unverified.**
After installing the bundle and logging in, first test a synthetic recording in Speech Lab,
then compare non-verbatim preview speech against its requested text. Keep Piper
for exact output. Only after those checks should an authorized deployment enable
a route and exercise an actual handset call. Installing the integration does not
establish live speech behavior.
