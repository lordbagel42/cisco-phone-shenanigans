# Cisco phone shenanigans: Codex speech build

This private repository contains the Cisco phone lab, voice bridges, Slack
huddle relay, and Switchboard application. See the [project guide](../README.md)
for setup. Credentials, runtime state, recordings, downloaded speech models, and
local tooling artifacts are not published here.

This guide covers the phone app's experimental Codex speech provider build.

## Build in GitHub Actions

Run **Actions → Build speech-only Codex → Run workflow** on `main`. The workflow
has read-only repository permissions and does not deploy, log in, or publish a
release. Private-repository Actions minutes and artifact-storage allowances apply.

Download the `codex-speech-0.157.1-linux-x86_64` artifact from a successful run,
then verify and extract it:

```sh
sha256sum --check SHA256SUMS
tar -xzf codex-speech-0.157.1-linux-x86_64.tar.gz
./bundle/bin/codex --version
```

The main binary is built on Ubuntu 22.04, targeting Linux x86_64 with its GNU
runtime (glibc 2.35 or compatible). The archive keeps the official musl bundle's
helpers and resources; it is **not** an entirely static/musl build. Keep the whole
bundle together. Point the phone app's `PHONE_CODEX_BUNDLE` at its extracted
`bundle` directory. Authentication and service deployment are separate steps.

## What is patched

Upstream Codex `rust-v0.157.1` is pinned to commit
`36650394c5b38c2990ccf2a3457165ca3e9d9726`. The patch starts the realtime delegation
admission gate permanently retired, so speech input cannot start or steer a
backing Codex coding-agent turn. This is a dedicated speech binary, not a
replacement for the user's normal Codex installation.

The build checks the official bundle's checksum, preserves its embedded sandbox
helper integrity check, and records hashes for the binary, helper, patch and
resolved Cargo lockfile. Codex's release workspace versions are reconciled before
the locked build; changes to external dependency pins are rejected. CI disables
LTO and debug information to reduce memory/disk use, and records the release
profile overrides in the receipt. `phone-speech-build.json` is a build receipt,
not a signature: obtain artifacts from the intended repository and trusted run.

The upstream project is Apache-2.0 licensed; its license and notices remain in
the preserved official bundle. The patch is available in
`phone-platform/deploy/codex-speech-only.patch`.

## Speech limitations

Building successfully does not verify OpenAI subscription eligibility, realtime
WebRTC interoperability, or Cisco handset playback. The phone app requires a
dedicated local ChatGPT login; do not add account tokens to Actions secrets or
this repository. Codex's `appendSpeech` can change, add or omit words, so its
output is not suitable for approvals, amounts, codes or other exact wording.
Codex recognition with Piper playback remains the recommended first setup.
