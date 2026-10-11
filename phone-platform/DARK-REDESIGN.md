# Dark dashboard — 2026-09-20

Published the dark dashboard and client-side session analytics to the existing
Switchboard service at 192.168.0.233:8088 without restarting any service.

The workspace contains unrelated, not-yet-deployed attention, favorites and
saved-task features. The production HTML/JavaScript was built by applying only
the redesign diff to the deployed baseline. Workspace changes and the homelab
public web snapshot also contain the redesign for the next full release.

Production assets: `app-night-1.js`, `styles-night-1.css`, `favicon-night-1.svg`,
and `analytics.js`. The index was replaced atomically after asset upload. Original
assets remain available for browsers that loaded the earlier index.

Backup: `/opt/phone-platform/releases/051ba2ccd88fa5b765a1e128c6410602bd465926b56891f666d81942db6318ab/source/web-backup-20260920-081253`.
Restore that backup's index.html to the active web directory to roll back.

Validation: three analytics tests cover empty data, timestamp formats, invalid
and future timestamps, and current/prior-window boundaries. Browser checks passed
on staged and live pages: all deployed navigation, all three chart ranges,
keyboard inspection, dialog, reduced motion, login and logout, 1440px desktop
and 390px mobile, with no JavaScript errors or horizontal mobile overflow.
Service PID and activation time remained unchanged.

Analytics reflects the session inventory returned by the API, not complete call
history or audio usage. Missing creation timestamps are explicitly excluded.

Run analytics tests: `node --test tests/web/analytics.test.mjs`.
There is no Git repository in this workspace, so no branch merge was performed.
