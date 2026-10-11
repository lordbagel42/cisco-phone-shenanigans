# Attention features — review handoff

The local review runs at http://127.0.0.1:18934/#attention. It uses isolated state
and sample connectors; its calls and task launches are simulated. Source launcher:
`/tmp/switchboard-attention-review.py`. The running phone/PBX remains unchanged.

Try answering the notification question, opening a session, scheduling and
cancelling a callback during quiet hours, and creating or launching a saved task.
Desktop and mobile views use the existing Switchboard visual design.

Implemented: unified pending-question/error inbox; exact-session notification
links; opt-in browser notifications; a Linux desktop companion; durable callback
queue with cancellation, timezone-aware quiet hours, busy handling and no retries
of uncertain deliveries; reusable task templates and a staged AGI dial adapter.
Native bridge callback-policy support is staged behind
`PHONE_PLATFORM_CALLBACK_POLICY=1`. It does not modify the running bridge.

Validation: 65 platform tests; 21 bridge policy/session tests; browser checks for
question answering, quiet-hours save, saved-task creation/launch, session deep
links, desktop/mobile overflow and JavaScript errors. AGI protocol tested with a
simulated HTTP response. Actual handset dialing needs deployment and an end-to-end
call test. The native notifier and browser notifications are optional clients;
neither is installed as an automatically starting live service by this review.

Deployment work: install the new platform source; provision the AGI and saved-task
route inside the PBX runtime; deploy the staged voice modules and enable the
callback-policy environment setting; install the desktop notifier user service.
README.md describes each component. Review first, then activate on an idle phone.
