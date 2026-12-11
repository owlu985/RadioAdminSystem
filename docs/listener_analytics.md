# Listener analytics

Open **Dashboard → Listener analytics and CSV reports**. Home opens on the last seven station-local calendar dates, including today. Choose **Date range** for inclusive endpoints, or use the day, month, year and year-to-date presets.

- **Home** shows mean and peak concurrent connections, first-seen sessions, connected age, the live panel and the trend. Use the arrows on a focused chart, touch a point or move the pointer to inspect a value. Switch between line and bar charts, mean and peak, or another breakdown without rerunning the report.
- **Shows** opens individual programming histories. Select a title or follow its link in the programming table. A show average covers its observed airtime. Missing airings have no observations.
- **Custom reports** combines programming, client, network, country, and state/province filters. Choose a grouping to limit the tables and CSV. Country uses a two-letter code and subdivisions include the country, such as US-VT or CA-ON.
- **Compare periods** aligns daily values against the preceding equal-length period. Choose a baseline start for another comparison. Both periods use the same filters. The table and CSV include absolute and percentage changes. Missing measurements and percentages against a zero baseline are blank in CSV. Sample counts help identify partial coverage, especially for today.
- **Live listeners** polls every 60 seconds while open. Each anonymous row shows a player, network, approximate country and region, and connected duration. A status-only response supplies a total. When crawler filtering needs unavailable details, the panel explains the limitation. A failed poll replaces the live display with an unavailable state.

Crawler exclusion uses the recognized Icecast user-agent categories. It can be changed without deleting history. Total-only samples and older samples that cannot support the requested combination are omitted from the affected metric. The page reports coverage, including separate session coverage. Detailed observations with no matching connections count as zero. Totals and means refer to connections, not unique people.

## Enabling country and state/province on Ubuntu

1. Install the repository requirements in the RAMS Python environment. The local reader is `maxminddb`.
2. Obtain the **GeoLite2 City** binary database from MaxMind and extract `GeoLite2-City.mmdb`. Place it at `instance/analytics/GeoLite2-City.mmdb` under RAMS, readable by both Apache and the scheduler. Alternatively set `RAMS_ICECAST_GEOIP_DATABASE` to an absolute file path in both service environments. Restart the services after installing dependencies or changing the environment. Replace the database periodically. Each Icecast poll opens the current file.
3. With a detailed Icecast endpoint configured, open **Live listeners**. Public addresses with lookup coverage can now show a country and first-level subdivision. Internal, unmatched and unavailable locations display **Unknown**. Historical geography begins with new detailed samples. Earlier counts cannot be geolocated retroactively.

RAMS looks up addresses locally while processing the Icecast response. It saves counts grouped by player, network, country and region. Analytics stores no raw or hashed listener IPs, full user agents, city names or coordinates. Icecast and proxy access logs have their own settings. The IP can belong to a relay or VPN. See [MaxMind's City and Country database reference](https://dev.maxmind.com/geoip/docs/databases/city-and-country/).

## Icecast settings

Set **Icecast Listeners URL** to the authenticated Icecast endpoint ending in `/admin/listclients?mount=/stream`, enter the configured mount and credentials, and select an analytics interval in minutes. The existing default is 15 minutes. A shorter interval captures more brief connections. The dashboard reuses a live count for 30 seconds per web worker. Historical reports read stored samples. The live panel and main dashboard share the short-lived Icecast snapshot.

**Ignored IPs** excludes exact addresses from detailed samples. To exclude the station recorder or stream probe, add its address as seen by Icecast. FFmpeg / Lavf can also represent legitimate relays. RAMS classifies `172.16.0.0/16` and `192.168.0.0/16` as internal. The source IP can belong to a proxy. The reported user agent determines the client label.

## Reading the report

- **Mean concurrent** averages the connection counts in the selected samples. **Peak** is the highest observed count. Client and network averages include zeroes for samples where the category was absent.
- **First-seen connections** counts identified Icecast sessions when first observed. A reconnect can create a new session for the same person. Connections that both start and finish between polls can be missed.
- **Mean connected age** uses Icecast's connected seconds at each observation. Long-running connections can contribute to several samples.
- **Programming** attributes samples to the scheduled show at collection time, accounting for approved uncovered absences and the global recording pause. **Mode** also identifies detected dead air. A scheduled title alone cannot confirm who was in the studio.
- A status-only response supplies the total. Client, network and session summaries use detailed responses. A failed poll creates a gap, and a successful poll with zero listeners records a zero.

The indexed SQLite database sits beside the existing history file at `<ICECAST_ANALYTICS_FILE>.sqlite3`, by default `instance/analytics/icecast_listener_history.jsonl.sqlite3`. Use local writable storage for the database and its SQLite journal files. RAMS imports available JSONL counts once. Existing history has no client or network fields. `ICECAST_ANALYTICS_RETENTION_DAYS` controls the rolling history window (default 365 days, 0 keeps all). Full prior-year comparisons require retention long enough to cover both years. Reports retain aggregate labels and counts. Only the current detailed snapshot's connection IDs and inferred start times are retained for recognizing continuing connections.

## Investigating Code 08

In the master station log, expand the source on a Code 08 row for its reason, consecutive failures and last check/success timestamps. A fresh probe failure records its stage in the stream probe job health entry. Examples include an HTTP status, capture timeout, FFmpeg exit code, short audio sample, or decode error. Two consecutive failed probes raise Code 08. A missing or overdue probe heartbeat raises it independently. A successful decoded sample clears it. Silence in a successfully decoded stream still follows Code 02.


Peak connections defaults to the highest simultaneous count in any usable sample.
Mean concurrent is the sum of simultaneous connection counts divided by the
number of usable samples. Valid zero-count samples count toward the denominator.
An FFmpeg / Lavf user agent can come from a listener, recorder, relay, or monitor.
The crawler filter leaves it in the report unless the client identifies as a crawler.
