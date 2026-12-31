# RadioDJ Master Control — read-only rollout

This RAMS phase uses the existing signed WLMC Extended API v0.1.1 on the same
fixed IPv4 host and TCP port 4567 as Master Station Log. It does not change
RadioDJ, the Windows plugin, SQL credentials, legacy REST, or the history
checkpoint. There are no production control commands, POST routes, automatic
queue repair or database migrations. Monitoring is opt-in; remote actions
remain unavailable even if the reserved write flag is set.

## 1. Prepare (one live environment)

Review the PR and Ubuntu regression results before installing. Schedule a
brief RAMS maintenance window; leave RadioDJ and its plugin running. Record
the current RAMS state, confirm the existing Master Station Log is importing
and confirm the on-air stream independently. Do not deliberately interrupt
the station or simulate faults on the live system.

If deploying manually via WinSCP, you do **not** need git pull or git reset.
Instead, back up every changed existing file with its relative path preserved,
and note which new files were absent. Back up the normal RAMS configuration
and database using your existing verified backup procedure. Do not overwrite
instance data, logs, recordings, environment secrets, or the venv. The
following Ubuntu commands assume the installation is /opt/RadioAdminSystem.

Enter a root shell first, then run the next block at its new prompt:

```bash
sudo -i
```

```bash
cd /opt/RadioAdminSystem
backup="/root/rams-master-control-$(date +%Y%m%d-%H%M%S)"
mkdir -m 700 "$backup"
for f in config.py app/__init__.py app/scheduler.py app/templates/_nav.html \
         app/services/wlmc_history_bridge.py; do
    cp -a --parents "$f" "$backup/" || break
done
printf 'Rollback backup: %s\n' "$backup"
sudo apache2ctl configtest
```

Verify all five backup files exist before stopping Apache or copying anything.
If making a Git-based deployment instead, use the exact reviewed branch
commit, record the previous SHA and local changes, and do not reset a locally
modified deployment. No need to change Git ownership settings for manual copies.

## 2. Copy the reviewed files (monitoring still disabled)

Stop only the RAMS Apache service during your maintenance window; if Apache
hosts other services, coordinate their downtime first. Do not stop RadioDJ.

```bash
sudo systemctl stop apache2
```

Replace these existing files at the exact relative paths:

- `config.py`
- `app/__init__.py`
- `app/scheduler.py`
- `app/templates/_nav.html`
- `app/services/wlmc_history_bridge.py`

Add these new files (if any already exist, back them up first):

- `app/services/radiodj_master_control.py`
- `app/services/radiodj_control_protocol.py` (fixture contract only)
- `app/routes/radiodj_master_control.py`
- `app/templates/radiodj_master_control.html`
- `app/static/radiodj-master-control.js`

Save/download **Raw** files from the reviewed GitHub commit, rather than
copying code from rendered HTML or an editor that changes Windows encoding.
Both route and service have the same filename but different directories.
Use UTF-8, not Windows-1252. Preserve the existing ownership and permissions
of the corresponding files; Apache must be able to read them. Do not
recursively chown or chmod the installation. No dependencies change.

From /opt/RadioAdminSystem:

```bash
sudo -u www-data venv/bin/python - <<'PY'
from pathlib import Path
files = [
    "config.py", "app/__init__.py", "app/scheduler.py",
    "app/services/wlmc_history_bridge.py",
    "app/services/radiodj_master_control.py",
    "app/services/radiodj_control_protocol.py",
    "app/routes/radiodj_master_control.py",
    "app/templates/_nav.html", "app/templates/radiodj_master_control.html",
    "app/static/radiodj-master-control.js",
]
for name in files:
    source = Path(name).read_text(encoding="utf-8")
    if name.endswith(".py"):
        compile(source, name, "exec")
    print("OK:", name)
PY
sudo apache2ctl configtest
sudo systemctl start apache2
sudo systemctl is-active apache2
```

Check the existing dashboard, Master Station Log, recordings and studio
monitor first, then open Ops > RadioDJ Master Control (admin or a user
explicitly granted RDJ:read). With monitoring disabled, the bridge section
must show unknown/disabled, not green healthy. The current legacy
now-playing, stream and history are independent. If any check fails, roll
back before enabling.

## 3. Enable read-only monitoring

Keep the same existing WLMC_API_HOST and 32-byte base64 WLMC_API_KEY
configuration from [history deployment](wlmc_bridge_history.md).
Do **not** regenerate the key, print it, paste it into GitHub, change SQL
transport, add a second port, or expose port 4567 to the public internet.
HMAC authenticates the payload; HTTP on the private network is not encrypted.

Add these non-secret flags to the Apache systemd service environment
(the existing environment file or an Apache service drop-in; do not replace
the working history EnvironmentFile). For a drop-in use
`sudo systemctl edit apache2` and include:

```ini
[Service]
Environment="RADIODJ_MASTER_CONTROL_ENABLED=1"
Environment="RADIODJ_MASTER_CONTROL_WRITES_ENABLED=0"
Environment="RADIODJ_MASTER_CONTROL_MAINTENANCE=0"
```

Maintain one scheduler owner as in your existing RAMS deployment. If you
run the scheduler in a separate service, set the same flags in that service
as well, and restart it in the maintenance window. Refresh the service
configuration, restart Apache once, and check status:

```bash
sudo systemctl daemon-reload
sudo apache2ctl configtest
sudo systemctl restart apache2
sudo systemctl is-active apache2
```

Allow 30–60 seconds for the scheduler to collect. The browser refreshes only
RAMS's private snapshot and does not add RadioDJ requests. The scheduler
publishes sanitized, atomically written observations in its existing RAMS
DATA_ROOT/monitoring directory; all RAMS workers must share this directory.
Only the single established scheduler owner should poll. If the collector
remains unknown, check scheduler ownership, the existing host/key injection
and write permission for the monitoring directory (do not print the key).
  RADIODJ_MASTER_CONTROL_POLL_SECONDS defaults to 15 (10–30 seconds); change
  the setting through normal RAMS configuration and restart the collector.

## 4. Live acceptance (read only)

- Health reports listener response; provider is independent and
  database_tested=false is not a database failure or success. Status,
  capabilities, queue and repair reports have individual observation/receipt
  times. A failed or stale sample is unknown, never the last known good value
  presented as current. Eastern times are displayed in 12-hour form.
- Compare AutoDJ, assisted, paused, input and player handle with RadioDJ's
  console without changing any state. Player handle means present, not
  playing or audible. Compare the ordered queue, including imaging and PSAs,
  track IDs and types. Count is separate from the maximum 50 rows; differences
  between status and queue are explicitly labeled. Duplicate track IDs are
  legitimate, not item identity or grounds for removal.
- Compare current item with existing now-playing metadata; a queued item is
  not the current item. Decoded stream evidence is independently sampled,
  and current metadata does not establish audible transmission.
- Repair is read-only file evidence (not proof that a process is alive).
  Report older than 90 seconds becomes unknown; mode, state, incident and
  counts are observations, not commands.
- Check Master Station Log continues its existing import and checkpoint
  progression. The new view only reads its RAMS-local checkpoint health.
- An empty queue warning requires successive fresh, consistent status and
  queue observations with AutoDJ on for the threshold (default 60 seconds;
  RADIODJ_EMPTY_QUEUE_WARNING_SECONDS in existing RAMS configuration, clamped
  to 15–600 seconds).
  It is suppressed during assisted mode, pause, open input, scheduled/live
  show, near takeover, marathon, maintenance, or recording pause; uncertain
  context/counts produce unknown. It does not start AutoDJ or repair anything.
  Marathon records are conservatively checked against both local and UTC
  windows because the existing records are naive timestamps.
  Do not empty the live queue to test it. Offline fixtures cover warnings,
  failed authentication, disconnects, stale clocks and lockouts.
- Confirm accounts without RDJ:read receive 403. Admin inherits wildcard;
  grant RDJ:read as needed to trusted operators, not all roles by default.
  There are no write buttons, even with RDJ:write or the reserved write flag.

For maintenance, setting RADIODJ_MASTER_CONTROL_MAINTENANCE=1 suppresses the
empty-queue warning after restart. It is not a RadioDJ maintenance command.

## 5. Rollback

First disable only the new monitoring flag (set it to 0 in the same service
configuration), keep writes disabled, reload and restart the affected
RAMS service(s). The original station-log and legacy REST integrations are
unchanged. No history checkpoint or database rollback is needed to disable
this feature.

For a full code rollback, stop Apache in the maintenance window, restore the
five saved existing files from your recorded backup to their exact paths,
and remove only the five newly introduced files listed in section 2 (restore
rather than delete if they existed before). Leave the database, instance,
history config and monitoring directory intact. Run the UTF-8/Python and
Apache config checks against the restored files, then start Apache. Verify
the original dashboard, station log, and studio monitor. Do not restore an
old station-log database over fresh playback history. Do not roll back
RadioDJ or its plugin for this RAMS-only change.

## Next phase: proposed controls, not implemented

RDJ:read is the existing read-only scope. RDJ:write is a **necessary but not
sufficient** scope for future controls; operation-specific scopes below are
proposals, not assigned or exposed permissions. Do not infer write support
from a successful read request, a plugin version string, or reported routes.
Require an independently verified, signed operation contract, feature
flag off by default, explicit role permission and operation authorization,
CSRF-protected authenticated POST, reason and confirmation, a shared
operation lock, durable idempotency reservation, redacted audit (actor,
reason, previous/desired/result state, timestamps), fresh pre-/postflight
state and a single dispatch only. After an uncertain result, do not retry:
read back or require local review. Block writes with unknown/stale state,
live shows, near takeover, marathon, open input, assisted/pause,
maintenance, or an unverified off-air test environment.

| Future action | Proposed additional scope | Offline acceptance required |
| --- | --- | --- |
| Explicit AutoDJ enable/disable | RDJ:autodj | Fresh state, signed explicit desired-state operation (not toggle), postflight verification and no-op/idempotency |
| Enable/disable library track | RDJ:library | Validate ID/current state and not playing/queued; verify exact target and result |
| Add track | RDJ:library | Validate metadata/type and path, duplicate detection, no unapproved remote or arbitrary filesystem access |
| Import directory | RDJ:import | Approved Z: roots enforced on Windows, traversal/symlink/reparse-point protection, preview/confirmation, bounded batches, audit |
| Queue edits | RDJ:queue | Verify distinct queue-item identity and ordering; duplicates of track IDs must not be conflated; protect currently playing and live events |
| Rotation / event management | RDJ:rotation / RDJ:events | Verify versioned definitions, dry-run, conflict detection, exact change and restore procedure |

The fixture-only AutoDJ workflow in radiodj_control_protocol.py demonstrates
explicit desired state, permission/CSRF/feature/contract checks, fresh
preflight and strict newer postflight, intent audit and uncertain-result
handling using injected test doubles. No real adapter, route, durable audit
tables, capability registration or operation dispatch exists. RDJp and
RDJpitem are distinct legacy contracts and must each be independently
validated off-air; do not guess command semantics or reuse legacy endpoints
for remote writes. Future integration must also verify the plugin's
supported API version, command response signatures, locking and transaction
semantics before any real action is enabled.
