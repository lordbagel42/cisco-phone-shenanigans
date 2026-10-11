# ChatGPT in Home Assistant

The Home Assistant instance at `http://192.168.0.200:8123` has a **ChatGPT**
conversation agent (`conversation.chatgpt`) and a **ChatGPT** Assist profile.
That profile is preferred, and extension **555** uses the ChatGPT agent.
The phone's greeting is exactly: **“Home assistant, what's up?”**

## Proxmox deployment

The active bridge runs in Proxmox LXC **213** on **optiplex** at
`http://192.168.0.213:11435`. Its system service is enabled, and both the container
and service start automatically. Home Assistant's `conversation.chatgpt` entity
and preferred **ChatGPT** Assist profile use this bridge.

Browser sign-in, deployment and the complete phone/device-control path were
verified on September 20, 2026. The Proxmox service stores its own account login
under `/var/lib/chatgpt-bridge/.codex`; no desktop account credentials were copied.
Normal browser OAuth uses a localhost callback forwarded over SSH. Device code
authentication is disabled on this account. The login survived re-provisioning
and a service restart.

The former desktop bridge service and its Home Assistant integration are
disabled, with the integration retained as **ChatGPT (desktop backup)**.
The desktop's port 11435 firewall exception has been removed.

Infrastructure and provisioning live in
`/home/raygen/homelab/pulumi-homelab/lxcs/chatgpt-bridge/`. See that directory's
README for deployment, login and service commands. Asterisk and the 555 speech
service run on Proxmox VM 233 at `192.168.0.233`, managed by the homelab
`huddle-phone` and `phone-voice` modules.

[Switchboard](../phone-platform/README.md) now provides the shared speech and
phone integration API on that VM. Change speech providers and inspect sessions
through its dashboard at `http://192.168.0.233:8088`.

## Cloud speech with the ChatGPT account

Checked September 20, 2026 using Codex 0.154.0 and the existing ChatGPT login.
Both experimental realtime v2 (text output) and v3 (audio output) were rejected
with `realtime conversation requires API key auth`. The account's advertised
Codex models accept text and images, with no audio input listed. The probes used
an isolated temporary thread with tools disabled; the live phone configuration
was not changed.

ChatGPT Voice is available within the ChatGPT app, but no working, supported
subscription-only cloud speech interface was found for this headless phone
bridge. Speech recognition therefore remains local Whisper. This is a result
for the tested client and account, not a claim that every possible app-based
workaround is impossible. See [ChatGPT Voice](https://learn.chatgpt.com/docs/features/voice)
and [Codex App Server](https://learn.chatgpt.com/docs/app-server).

## Account connection

The connection uses the dedicated service account's ChatGPT login in Codex CLI
inside the Proxmox container. It uses your account's Codex access and usage
limits. No OpenAI API key is required. VM 233 runs Asterisk, Whisper and Piper;
the workstation can be off while extension 555 is in use.

## How it works

```text
555 / Home Assistant Assist
        → Home Assistant's native Ollama conversation integration
        → authenticated adapter in Proxmox LXC 213 (TCP 11435)
        → codex exec using the container's ChatGPT login
        → structured response / proposed Assist tools
        → Home Assistant executes tools and returns their results
```

The adapter implements the small part of the Ollama HTTP protocol needed
for conversations. The model is listed as `chatgpt:latest`; the underlying
Codex model is currently `gpt-6-astra`. Change `CHATGPT_BRIDGE_MODEL` in the
Pulumi-managed service definition to choose another model available to the account.

Home Assistant supplies the conversation history, available tools, and
exposed entities. It validates and executes device actions. The adapter
validates tool names against those supplied in each request. Each generation
runs in an empty temporary directory with Codex's read-only sandbox, without
shell, browser, app, plugin, image, or agent tools. It does not load the user's
Codex configuration or project instructions. Temporary response files are
removed when the request finishes, and Codex runs in ephemeral mode.

The adapter accepts connections only from Home Assistant (`192.168.0.200`),
the phone computer (`192.168.0.105`) and the container itself. It requires a
generated bearer token stored in encrypted Pulumi configuration and installed
at `/var/lib/chatgpt-bridge/token` with mode 600. A private recovery copy remains
in `voice/state/chatgpt-bridge/token` on the phone computer. The Ollama integration's
API Key field contains this token, which authenticates the adapter and is
unrelated to OpenAI API keys. There is no public reverse-proxy route.

## Service and settings

Run inside Proxmox LXC 213:

```bash
systemctl status home-assistant-chatgpt.service
journalctl -u home-assistant-chatgpt.service -f
systemctl restart home-assistant-chatgpt.service
runuser -u chatgpt-bridge -- /usr/local/bin/codex login status
```

The service is enabled for automatic startup. If ChatGPT authentication
expires, use the normal browser sign-in and SSH callback forwarding described
in the homelab deployment README. Account limits and upstream
failures are reported as errors; the adapter does not automatically retry
requests. Typical responses take several seconds, with device tools requiring
an additional model request. The phone's Home Assistant timeout is 120 seconds.

In Home Assistant, manage the **ChatGPT** agent under **Settings → Devices &
services → Ollama**, and the **ChatGPT** profile under **Settings → Voice
assistants**. Device access follows **Voice assistants → Expose → Assist**.
The Assist profile prefers local handling of recognized device commands;
555 sends requests directly to the configured conversation agent.

To recreate the integration, add Ollama with URL `http://192.168.0.213:11435`
and the private local bridge token. Add a conversation subentry named ChatGPT,
select `chatgpt:latest`, and enable the Assist API under Control Home Assistant.
Use `conversation.chatgpt` in the phone's private `home-assistant.json` file.

To switch 555 back to the built-in Home Assistant agent, remove `agent_id`
from `voice/home-assistant.json`. That takes effect on the next call. The
original **Home Assistant** Assist profile remains available for selection.

## Verification

```bash
python3 -m unittest discover -s voice/tests -p test_chatgpt_gateway.py -v
voice/.venv/bin/python -m unittest discover -s voice/tests -p 'test_home_assistant*.py' -v
```

Live verification included a device-state query through the Proxmox bridge,
followed by a complete AudioSocket call through the running 555 speech service.
The call received the greeting, recognized “Turn on the Wall Lights,” controlled
the device through Home Assistant and ChatGPT, and spoke “The wall lights are on.”
The already-on light kept its brightness, effect and color. Pulumi provisioning,
service startup, account authentication and the native Home Assistant tool loop
all completed successfully.

References: [Codex authentication](https://developers.openai.com/codex/auth/),
[Codex non-interactive mode](https://developers.openai.com/codex/noninteractive/),
and [Home Assistant's Ollama integration](https://www.home-assistant.io/integrations/ollama/).
