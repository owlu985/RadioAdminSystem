# WLMC Extended API v0.1.1 — master log deployment and rollback

This is an alternative *read-only* transport for the existing master log.
RadioDJ 3.0.0.6 and the Windows plugin remain unchanged. The bridge uses the
existing private TCP 4567 listener: GET /api/v1/history only. It does not
request queue changes, repair, MySQL access from Ubuntu, or use the old REST
password. It imports all 19 fields and all song types, including IDs, PSAs,
commercials and imaging. It does not apply the kiosk's music-only filter.

## Effective configuration

The existing Flask config class reads environment defaults, then
`instance/user_config.json` overrides them. Set the following in the existing
JSON file (merge individual keys; do not replace the file):

| Setting | Example / meaning |
| --- | --- |
| RADIODJ_HISTORY_TRANSPORT | disabled, sql or bridge. Empty/unset uses RADIODJ_SQL_ENABLED exactly as before. An invalid value blocks imports and is visible in the viewer. |
| WLMC_API_HOST | 192.0.2.30 (documentation-only example; use the installed automation PC's fixed private IPv4 address) |
| RADIODJ_SQL_SOURCE | Keep the **existing** logical source for this same RadioDJ database; default radiodj-main. Do not create a second source to switch transports. |
| RADIODJ_SQL_TIMEZONE | America/New_York (required by the installed bridge) |
| RADIODJ_SQL_INITIAL_DAYS | For a source with no checkpoint only: 1 recommended for staged activation; the existing default is 7. Does not change established coverage. |
| RADIODJ_SQL_BATCH_SIZE | 100–500; bridge clamps to 1..500 |
| RADIODJ_SQL_MAX_BATCHES | 20 default; each invocation bounded. For manual testing use --max-pages 1. |
| RADIODJ_SQL_POLL_SECONDS | 60 default; minimum 30 |

WLMC_API_KEY is **process environment only**: the permanent base64-encoded
32-byte key supplied by the operator, not the RadioDJ REST password. Do not
put it in user_config.json, Git, shell history, chat, URLs, CLI arguments, or
the web form. The disabled setting prevents automatic and manual imports;
the explicit signed preview still works. The SQL setting uses only SQL and
the bridge setting uses only the bridge, even if RADIODJ_SQL_ENABLED is false.
A failed bridge request never falls back to SQL.

The v0.1.1 protocol signs requests and authenticates response bytes with HMAC,
but **HTTP does not encrypt** payloads or headers. Restrict 4567 to the
approved private station network and the RAMS host. Allow no public access.
Keep clocks synchronized. The client disables proxies and redirects, limits
responses to 16 MiB, uses bounded timeouts and retries transient connection/
signed server failures with fresh nonces. It rejects unsigned responses.

## 1. Prepare the single live Ubuntu environment

Schedule a maintenance window outside DJ recordings. Review the PR and CI
results first. Do not install the Windows plugin again. Do not use two
scheduler-owning processes. Before stopping Apache, identify the daemon user
(e.g. www-data; substitute the actual account below), actual Flask SQLite path
(or other configured database), configured DATA_ROOT and archive mount. Run
commands as the normal repository owner for Git; run Flask commands as the
existing daemon user so lock files, local spool and DB retain proper ownership.
Review `docs/wsgi_deployment.md`.

```bash
cd /opt/RadioAdminSystem
git status --short
git rev-parse HEAD   # record this exact rollback SHA
git fetch origin
sudo apache2ctl configtest
sudo systemctl stop apache2
```

Stopping Apache interrupts RAMS monitoring/recording, not RadioDJ playout.
Check that the scheduler/worker is stopped. If the Git tree is dirty, stop and
save/review local edits; do not reset them. Make a secure, timestamped backup
of the actual RAMS database and `instance/user_config.json`, the configured
local DATA_ROOT (especially pending station-log evidence and monitoring
state), and NAS archive files/manifests. For the default SQLite location only:

```bash
cd /opt/RadioAdminSystem
sudo install -d -m 700 /var/backups/rams-history
STAMP=$(date +%Y%m%d-%H%M%S)
sudo cp -a instance/user_config.json "/var/backups/rams-history/user_config.$STAMP.json"
sudo sqlite3 instance/app.db ".backup '/var/backups/rams-history/app.$STAMP.db'"
sudo sqlite3 "/var/backups/rams-history/app.$STAMP.db" 'PRAGMA integrity_check;'
```

Use the actual database path; SQLite's .backup preserves a consistent snapshot.
If another DB engine is configured, use its native backup tool. Verify backups
and owner/mode, including the NAS archive accessibility. Do not print config
secrets or copy them to Git.

After review and merge, check out the tested release/merge commit:

```bash
git switch main
git pull --ff-only origin main
source /opt/RadioAdminSystem/venv/bin/activate
python -m pip install -r requirements.txt
```

No new database columns or tables are required beyond the existing master-log
schema. If the tables are already present no migration is necessary. Otherwise
initialize the existing five station-log tables with the same runtime user:

```bash
sudo -u www-data env RAMS_WSGI_SAFE_MODE=1 RAMS_RUN_SCHEDULER_ON_STARTUP=0 \
  /opt/RadioAdminSystem/venv/bin/python -m flask --app 'app:create_app()' station-log init-db
```

This writes only missing RAMS tables, never RadioDJ. Use the configured actual
daemon user and working directory. Preserve the existing service's environment
(e.g. RAMS_DATA_ROOT) if it differs from the defaults.

## 2. Configure key and start with capture disabled

Keep Apache stopped. Use `sudoedit /opt/RadioAdminSystem/instance/user_config.json`
to set RADIODJ_HISTORY_TRANSPORT to disabled, the fixed WLMC_API_HOST and
the other appropriate settings above. Preserve the old source, SQL settings,
archive mount, coverage and existing state. Verify JSON validity without
printing the file: `python -m json.tool instance/user_config.json >/dev/null`.
Verify the runtime user can read the JSON and write RAMS database, DATA_ROOT,
and archive; don't recursively chmod/chown everything.

One systemd/Apache approach to supplying a service environment key:

```bash
sudo install -d -m 700 /etc/rams
sudo touch /etc/rams/wlmc-history.env
sudo chmod 600 /etc/rams/wlmc-history.env
sudoedit /etc/rams/wlmc-history.env
# Add a single WLMC_API_KEY=... line with the permanent key, in the editor.
sudo systemctl edit apache2
```

Add this to the drop-in (preserve any existing service configuration):

```ini
[Service]
EnvironmentFile=/etc/rams/wlmc-history.env
```

```bash
sudo systemctl daemon-reload
sudo apache2ctl configtest
```

Do not use Apache SetEnv alone for the Python process environment. Verify the
actual mod_wsgi worker receives the environment using the read-only **Test
signed bridge history** button after restart, never by dumping its
environment. If not, arrange the deployment-specific process environment
with the administrator. Do not expose the key in app.config or a web endpoint.

## 3. Dry run (no RAMS import state, no RadioDJ writes)

From a root maintenance shell, privately load the environment file and run
the management commands under the same daemon user. The file must contain
only administrator-controlled shell-compatible assignments. Do not enable
shell tracing. With Apache still stopped and transport disabled:

```bash
sudo -i
cd /opt/RadioAdminSystem
set -a
. /etc/rams/wlmc-history.env
set +a
rams_log() {
  sudo --preserve-env=WLMC_API_KEY -u www-data env \
    RAMS_WSGI_SAFE_MODE=1 RAMS_RUN_SCHEDULER_ON_STARTUP=0 \
    /opt/RadioAdminSystem/venv/bin/python -m flask --app 'app:create_app()' station-log "$@"
}
rams_log preview-bridge --limit 3
```

The preview checks the current stored checkpoint if there is one, reads two
signed pages with the same upper ID, validates the full boundary anchor,
then requests the first page again. It prints counts, cursors, oldest history,
coverage, missing fields and diagnostics, never rows or credentials. It
doesn't create import state, commit a checkpoint, import rows or call SQL.
The regular Flask startup/exit log/spool may still record that a management
command ran. If fewer than two pages are available the result explicitly
says insufficient_rows_for_two_pages; wait for new broadcasts or try --limit 1.
Do not reset or seed a cursor with the reference fixture IDs. If an anchor or
fingerprint mismatch occurs, stop and review original evidence.

If the bridge reports missing fields (especially isrc), consult the Windows
database owner before activation. A schema projection can legitimately map
missing optional columns to null, but this is degraded coverage and is
recorded as a warning. Empty table, lost anchor, ID reversal or conflicting
evidence require operator review; a filtered empty day is not an empty table.

## 4. Limited import, duplicate check, activation (writes only to RAMS)

Keep Apache stopped. Set RADIODJ_HISTORY_TRANSPORT to bridge in the existing
JSON with sudoedit. The commands below write to the RAMS application DB
and its local event spool only. Do not modify or reset the RadioDJ database.

```bash
rams_log import-history --max-pages 1
rams_log preview-bridge --limit 1
rams_log import-history --max-pages 1
```

Check reported imported count, last_id, backlog and prior coverage. The
checkpoint advances in the transaction that saves each validated page.
The second import can still add *new* records if backlog remains or new
broadcasts occurred; it is not by itself a duplicate test. The isolated
automated tests replay an identical page and assert zero duplicates. To
verify on RAMS without rewriting any cursor, reconcile a recent completed
station day twice (replace the example with the actual date and ensure it
is within the intended coverage):

```bash
rams_log import-history --day 2026-12-30
rams_log import-history --day 2026-12-30
```

Both are explicit backfills and can add late rows. The second should add
zero if the source is unchanged; day reconciliation never changes the
live checkpoint and marks a day complete only on a complete traversal.
If a live checkpoint exists, it is also verified before day reconciliation.
If budget is exhausted, review the amount of history before raising
RADIODJ_SQL_MAX_BATCHES and rerunning the day. Do not perform a mass
historical import. With an older already-archived day, retained DB rows
deduplicate normally; missing DB rows found in an earlier source CSV are
blocked for review. True late rows may create a new archive revision using
the normal archive job. If the source CSV cannot be read, importing new
rows for that archived day stops rather than risking duplicates.

```bash
unset WLMC_API_KEY
exit
sudo apache2ctl configtest
sudo systemctl start apache2
sudo systemctl status apache2 --no-pager
```

The existing single WSGI scheduler owns periodic imports, previous-day
reconciliation and archives. Verify Master Station Log shows bridge, last
successful check, checkpoint, age, oldest retained history, no error or review
flag, and backlog draining. Verify all item types and DJ logs/engineering
events. Run the connection test in the settings page; it is authenticated
and CSRF-protected, and reads a signed history page only. Confirm the existing
studio monitoring, recording, now playing, REST and NAS workflows are intact.

## Source review and SQL transition

Old SQL fingerprints use the original sorted JSON serializer (Decimal and
datetime converted with str). The bridge first compares exact/normalized
hashes, then proves the saved SQL record using that old serializer before
comparing typed values. Decimal scale and zero microseconds are equivalent,
but precision, changed metadata, and null versus empty remain distinct.
Unresolved differences block without discarding the cursor. Neither a
transport switch nor a retry changes the logical source or generation.
The next successful bridge page writes a canonical fingerprint; the updated
SQL importer recognizes that fingerprint as well.

When flagged, preview can still verify a recovered source. After explicit
administrative review and if the original anchor is accessible and equal,
`rams_log resume-bridge --confirm` clears the review flag without altering
the checkpoint or generation. This writes RAMS only. If the original anchor
was lost, compare retained source CSVs, RAMS evidence and actual history
with the database administrator; do not arbitrarily unblock or reset.
Only a verified restore/ID reuse requiring a new source generation warrants
`station-log reset-source --confirm` (existing destructive-to-cursor action,
not a transport transition). It retains old records and starts exact capture
from the current UTC time. Ambiguous DST rows are marked as before and use
the first fold; their exact airtime cannot be independently verified.

## Rollback

1. Stop Apache in a recording-safe window. Keep the current RAMS DB, event
   spool and archives; back them up again before any rollback. Do not restore
   the old database over newly submitted DJ logs or new station evidence.
2. Edit `instance/user_config.json`: set RADIODJ_HISTORY_TRANSPORT to
   disabled. This stops only capture when RAMS resumes. Do not change source,
   last_id, fingerprint, generation or coverage. If the original SQL path is
   still approved/reachable, set transport to sql *on this release* instead;
   the updated importer accepts legacy and canonical checkpoints. No automatic
   fallback. Validate after restart and check the same source and checkpoint.
3. If application code itself must roll back, retain the captured DB. First
   disable both the explicit transport and RADIODJ_SQL_ENABLED (older code
   ignores the new setting), stop the service, and switch to the recorded
   pre-release commit with a clean worktree, e.g.
   `git switch --detach PRE_DEPLOY_SHA`. Reinstall that release's requirements
   if they differ, run Apache configtest and restart. Leave old SQL ingestion
   disabled: the pre-release SQL version cannot reliably interpret canonical
   bridge fingerprints. To resume, reinstall this release or reconcile those
   fingerprints explicitly with an administrator; never delete checkpoint
   rows or overwrite evidence merely to force a switch.
4. If no service needs the WLMC key after rollback, remove only this new
   EnvironmentFile setting from the Apache drop-in and run daemon-reload.
   Protect the key file or remove it under the operator's secret-retention
   policy. No RadioDJ restart or database changes are necessary.

All development/CI tests must use fixtures or isolated RAMS databases. Do
not run them against the production DB or automation network.
