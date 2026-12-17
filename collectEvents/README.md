# Cato Collect Events

`CollectEvents.py` collects networking, security, and other events from the Cato GraphQL `eventsFeed` API. It normalizes records and saves the queue marker after successful delivery. Event deduplication is optional.

## Disclaimer

CollectEvents.py is provided for demonstration purposes only. The organization deploying it is responsible for testing and validating it in its own environment before use. The script is provided as is, without warranty of any kind, express or implied.

## Run the collector

For live collection, configure the [Data Pull (Event Feed API) integration](https://knowledge.catonetworks.com/docs/cato-api-eventsfeed) for the account.

Run the standalone script directly with Python 3.10 or newer. It uses only the Python standard library. These examples run from the `CollectEvents` directory.

```bash
python CollectEvents.py --sample-event
python CollectEvents.py --help
python CollectEvents.py --version
```

`--sample-event` generates a synthetic Internet Firewall event for a DNS query, with fictional identifiers and reserved IP addresses.

A single run fetches up to 10 API pages by default. After successful export, it saves its marker when marker saving is enabled.

 The collector reads settings from the environment and from a `.env` file beside `CollectEvents.py`. CLI values override environment defaults, and existing environment variables take precedence over `.env`.

```dotenv
CATO_API_KEY=<cato-api-key>
CATO_ACCOUNT_ID=<account-id>
```

```bash
python CollectEvents.py --event-type Security --event-sub-type 'Internet Firewall' --output json
```

### Continuous collection

Use `--continuous` to run collection on a continual loop. The collector fetches up to 10 API pages per batch by default and will fetch one batch ahead while a worker processes and exports the previous batch. Once the collector catches up, it waits 60 seconds before checking again. Use `--max-pages` to change the batch size or pass a positive number of seconds to `--continuous` to change the interval. Press Ctrl+C to stop collection and let any active export finish.

```bash
python CollectEvents.py --continuous 30
```

Batches are exported in order. After a recoverable error, the collector discards any prefetched batch and retries from the last successful marker. Use `--error-retry SECONDS` to set the retry delay, which defaults to 180 seconds. File output and SQLite write failures stop the process. An explicit `--marker` sets the starting position for the first cycle. If `--max-records` is reached, the next cycle retries from that cycle's starting marker because a page may have been cut short.

Ctrl+C, SIGTERM, and Windows shutdown notifications stop new collection and let an active export finish. The collector saves the marker after successful delivery and re-fetches any pending batch on restart. If the operating system ends the process before the export finishes, collection resumes from the last saved marker.

### Run multiple collectors

Start one process per account and instance. Each uses its own marker and lock, plus a separate hash history if deduplication is enabled. `--collection-instance` accepts 0 through 10 and defaults to 0. Use a different instance number to run another collector against the same account, for example to collect a different set of event types.

```bash
python CollectEvents.py --account-id 123 --continuous
python CollectEvents.py --account-id 456 --continuous
python CollectEvents.py --account-id 123 --collection-instance 1 --continuous
```

Run each command in its own terminal with an API key for that account. The default database is `~/.collectEvents/collect_events_<account-id>_<instance>.sqlite3`. The default lock uses that same path with `.lock` appended. If you set `--state-db`, `STATE_DB`, `--lock-file`, or `RUN_LOCK_FILE`, use a distinct path for each concurrent collector.

On first use, instance 0 can copy the saved marker from the previous default `collect_events.sqlite3` when the account and API endpoint match. It also copies the hash history if `--deduplication` is enabled on that first run. Stop the old collector before switching to the new version. Other instances start with their own queue position unless you supply a marker.

### Markers

The feed uses a queue marker to resume collection. Any page with `fetched=0 queued=0` ends the cycle, including the first page and pages returned with a filter. When marker saving is enabled, the collector saves the new marker or keeps the last usable marker if Cato returns a blank one. A single run then exits. Continuous mode waits for the configured interval before checking again. Use `--marker` or `CATO_MARKER` to supply a starting position, including a marker saved by the legacy `eventsFeed.py` script in `config.txt`. [Cato API changelog](https://knowledge.catonetworks.com/v1/docs/cato-api-potentially-breaking-changes-and-eol)

Use `--ignore-marker` to omit the marker from the first request, even when `--marker` or `CATO_MARKER` is set. The collector follows the markers returned by Cato in memory as it fetches subsequent pages and batches. It leaves the saved marker in the database in place. The `--max-records` and `--sample-event` flags also leave the stored marker in place. Use `--state-db` or `STATE_DB` to select a different SQLite file.

### Filters

Use `--event-type` and `--event-sub-type` to filter the feed. Repeat a switch or supply a comma-separated list to match any of its values. When no filters are configured, the collector sends an empty filter list. The event timestamp is emitted as `event_timestamp`, with the other fields supplied by Cato.

## State database and event deduplication

By default, the collector uses SQLite for the saved queue marker. The marker tells Cato where to resume collection. Repeated events returned by Cato or replayed after a retry can be exported again.

> **Enable `--deduplication` only when event deduplication is a hard requirement.** Hashing each event and reading and writing the hash history adds CPU work, disk I/O, and storage.

```bash
python CollectEvents.py --continuous --deduplication
```

### How hash-based deduplication works

1. The collector normalizes each record and computes a SHA-256 hash of the entire normalized record, including its timestamp and account ID. Field order does not affect the hash. A change to a field value produces a different hash.
2. Before export, the collector skips records whose hashes are already in SQLite, along with repeats within the current batch.
3. The collector saves hashes for events the output reports as successful. Each entry includes the event timestamp, the account ID, and when the hash was saved. When the batch succeeds and marker saving is enabled, SQLite commits the marker and hashes together.

A database write failure stops collection. If the output completed before the database write failed, restarting from the last committed marker can replay that batch. [SQLite commit durability](https://www.sqlite.org/pragma.html#pragma_synchronous)

### Hash maintenance

With `--deduplication` enabled, the collector prunes hashes saved more than 7 days ago before processing each batch. This age is measured from when the hash was saved. Set `--hash-retention-days N` or `HASH_RETENTION_DAYS` to change the period. Once a hash expires, a repeat of that event can be exported again.

Use `--skip-db-maintenance` with `--deduplication` to keep hash matching and skip pruning.

## Outputs

| Mode | Setting |
| --- | --- |
| `terminal` | Default. Writes one JSON object per line. |
| `json` or `csv` | The default filename prefix is `logs/cato_events_<account-id>_<instance>`. Supply a distinct path per collector when using `--output-file`. |
| `webhook` | Use `--webhook-url` with batch JSON, batch NDJSON, or per-event delivery. |
| `tcp` | Use `--tcp-host` and `--tcp-port`. Add `--tcp-tls` for TLS. |
| `syslog` | Use `--syslog-host`. The defaults are UDP and port 514. |
| `sentinel` | Use `--sentinel-customer-id` and `--sentinel-shared-key`. The default log type is `CatoEvents`. |

Relative paths resolve from the directory containing `CollectEvents.py`. Use an absolute path to select a location elsewhere.

## System Checks

Before a single or continuous run starts collecting, it checks the configured output, the CMA API port, and the account's `eventsFeed` access. Continuous mode waits for the error retry interval when a startup service is temporarily unavailable. The startup API query selects account status without requesting event records. For JSON and CSV the collector checks directory access with a temporary file and opens any existing target for reading and writing. Port checks through an HTTP proxy use a HEAD request.

Use `--run-checks` to print a PASS, FAIL, or SKIP result for each check and exit without exporting events or touching the state database. The command exits with a nonzero status if a check fails. If the Cato API key or account ID is missing, the output and CMA port checks still run and the authenticated API check is skipped. With `--sample-event`, the CMA checks are skipped.

UDP syslog uses an empty probe and reports a failed port check if the operating system returns a connection error. A silent UDP destination can be reachable or filtering traffic. Use TCP syslog when you need a confirmed port check. [Microsoft Winsock documentation](https://learn.microsoft.com/windows/win32/api/winsock/nf-winsock-recv)

TCP syslog stops the batch if a connection or send fails. A single run exits with an error. In continuous mode the collector waits for the error retry interval, checks the port, and retries from the last successful marker. It also checks the port before regular polling cycles, including when the feed is idle. TCP syslog provides transport acknowledgments and has no application-level confirmation that the server stored the event. [RFC 6587](https://www.rfc-editor.org/rfc/rfc6587.html#section-3)

The collector syncs JSON and CSV output before saving its marker. On a failed append, it attempts to restore the file to its previous size and exits.

## Option reference

The tables show built-in defaults and the matching keys for the environment or `.env`. Boolean variables accept `1`, `true`, `yes`, and `on` to enable a setting. Set a boolean variable to `false` to disable it.

### Account and event selection

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--api-key KEY` | `CATO_API_KEY` | Required for live collection | Authenticates the Cato GraphQL request. |
| `--account-id ID` | `CATO_ACCOUNT_ID` | Required for live collection | Selects the Cato account to collect from. |
| `--api-url URL` | `CATO_API_URL` | `https://api.catonetworks.com/api/v1/graphql2` | Sets the GraphQL endpoint used for the startup checks and event collection. |
| `--event-type VALUE` | `EVENT_TYPE` | All event types | Selects event types such as `Security`. Accepts repeated CLI flags or comma-separated values. |
| `--event-sub-type VALUE` | `EVENT_SUB_TYPE` | All event subtypes | Selects event subtypes such as `Internet Firewall`. Accepts repeated CLI flags or comma-separated values. Quote CLI values containing spaces. |

### Run mode and collection limits

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `-h`, `--help` | `COLLECT_EVENTS_HELP` | Off | Prints command help and exits. |
| `--version` | `COLLECT_EVENTS_VERSION` | Off | Prints the collector version and exits. |
| `--run-checks` | `RUN_CHECKS` | Off | Reports output and CMA startup checks, then exits. Skips the authenticated CMA check when the account ID or API key is unavailable. |
| `--sample-event` | `SAMPLE_EVENT` | Off | Generates one synthetic DNS firewall event per cycle and sends it to the selected output. Skips Cato API calls and leaves the saved marker alone. |
| `--continuous [SECONDS]` | `CONTINUOUS` | Single run | Polls repeatedly. Bare `--continuous` or `CONTINUOUS=true` selects 60 seconds. A positive integer sets the interval in seconds. `CONTINUOUS=false` or `0` selects a single run. |
| `--error-retry SECONDS` | `ERROR_RETRY` | `180` seconds | Sets the delay after a recoverable error in continuous mode. Takes a positive integer. |
| `--max-pages N` | `MAX_PAGES` | 10 pages per batch in both modes | Overrides the page limit. Both modes save the marker after successful export when marker saving is enabled. A single run stops after one batch. Continuous mode can start the next batch immediately. |
| `--max-records N` | `MAX_RECORDS` | Unlimited | Caps raw fetched records per batch before deduplication. Setting it skips saving the marker. In continuous mode, reaching the cap retries from the starting marker for that batch. |

### Markers, database, and lock

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--collection-instance N` | `COLLECTION_INSTANCE` | `0` | Selects an instance from 0 through 10. Each instance has its own default database, lock, and disk output filename for the account. |
| `--marker VALUE` | `CATO_MARKER` | Saved marker, or the current queue position on first use | Supplies the starting marker for this invocation. |
| `--ignore-marker` | `IGNORE_MARKER` | Off | Omits the marker from the first request and takes precedence over `--marker`. Follows subsequent markers in memory and leaves the saved marker in place. |
| `--deduplication` | `DEDUPLICATION` | Off | Enables hash-based deduplication and maintenance. Saved hashes track which events were exported successfully. |
| `--state-db PATH` | `STATE_DB` | `~/.collectEvents/collect_events_<account-id>_<instance>.sqlite3` | Overrides the SQLite file that holds the marker and deduplication history. |
| `--state-db-reset` | `STATE_DB_RESET` | Off | Deletes the selected database and SQLite sidecar files before collection. This clears its saved marker and hash history. |
| `--lock-file PATH` | `RUN_LOCK_FILE` | State database path plus `.lock` | Overrides the run lock that prevents two processes from using the same collection state at the same time. |
| `--force-unlock` | `FORCE_UNLOCK` | Off | Removes an existing lock before acquiring a new one. Use only after confirming that no collector owns the lock. |
| `--hash-retention-days N` | `HASH_RETENTION_DAYS` | `7` days | With deduplication enabled, deletes hashes inserted more than N days ago. Takes a positive integer. |
| `--skip-db-maintenance` | `SKIP_DB_MAINTENANCE` | Off | Skips hash pruning when deduplication is enabled. |

### Output selection and disk files

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--output MODE` | `OUTPUT_MODE` | `terminal` | Selects one of `terminal`, `json`, `csv`, `webhook`, `tcp`, `syslog`, or `sentinel`. |
| `--output-file PATH` | `OUTPUT_FILE` | Built from the output directory and filename | Sets the disk output path and overrides `--output-directory` and `--output-file-name`. The timestamp setting still applies. |
| `--output-directory DIR` | `OUTPUT_DIRECTORY` | `logs` beside the script | Sets the directory for JSON or CSV output when a full output path is omitted. |
| `--output-file-name NAME` | `OUTPUT_FILE_NAME` | `cato_events_<account-id>_<instance>` | Sets the base filename without a directory. The script adds or adjusts the `.json` or `.csv` extension. |
| `--file-format FORMAT` | `FILE_FORMAT` | Selected disk output mode | Sets the actual disk format to `json` or `csv`. Applies to JSON and CSV output. A path supplied with `--output-file` keeps its extension. |
| `--pretty-json` | `PRETTY_JSON` | Off | Indents each event in JSON file output. The default writes one compact JSON object per line. |
| `--append-collection-timestamp true\|false` | `APPEND_COLLECTION_TIMESTAMP` | `true` | Adds a UTC suffix such as `_20261217T104208Z` before the extension. Use `false` to append batches to a fixed filename. |
| `--max-output-files N` | `MAX_OUTPUT_FILES` | Unlimited | Retains up to N files for the configured output filename. Keeps the current file and removes the oldest matching files first. |
| `--output-retention-days N` | `OUTPUT_RETENTION_DAYS` | Unlimited | Removes matching disk files older than N days by modification time. Keeps the current output file. |

### Webhook output

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--webhook-url URL` | `WEBHOOK_URL` | Required for webhook output | Sets the HTTP or HTTPS endpoint for POST requests. |
| `--webhook-mode MODE` | `WEBHOOK_MODE` | `batch-json` | Uses `batch-json` for JSON arrays, `batch-ndjson` for one JSON event per line, or `per-event` for one HTTP request per event. |
| `--webhook-batch-size N` | `WEBHOOK_BATCH_SIZE` | All events in the collection batch | Caps records per request for `batch-json` and `batch-ndjson`. Takes a positive integer. |

### Raw TCP output

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--tcp-host HOST` | `TCP_HOST` | Required for TCP output | Sets the raw TCP destination. |
| `--tcp-port PORT` | `TCP_PORT` | Required for TCP output | Sets the destination port from 1 through 65535. |
| `--tcp-tls` | `TCP_TLS` | Off | Wraps the raw TCP connection in TLS and validates the server certificate. |

Raw TCP sends one UTF-8 JSON event per line.

### Syslog output

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--syslog-host HOST` | `SYSLOG_HOST` | Required for syslog output | Sets the syslog destination. |
| `--syslog-port PORT` | `SYSLOG_PORT` | `514` | Sets the destination port from 1 through 65535. |
| `--syslog-protocol PROTOCOL` | `SYSLOG_PROTOCOL` | `udp` | Chooses `udp` or `tcp`. |
| `--syslog-facility FACILITY` | `SYSLOG_FACILITY` | `local4` | Sets the facility by name or by number from 0 through 23. |
| `--syslog-level LEVEL` | `SYSLOG_LEVEL` | `6` (informational) | Sets syslog severity from 0 through 7. |
| `--syslog-stop-on-error` | `SYSLOG_STOP_ON_ERROR` | Off | Stops the UDP syslog batch at its first send error. TCP syslog already stops the batch when a connection or send fails. |

### Microsoft Sentinel output

| Option | Environment | Default | What it does |
| --- | --- | --- | --- |
| `--sentinel-customer-id ID` | `SENTINEL_CUSTOMER_ID` | Required for Sentinel output | Sets the Log Analytics workspace ID used to build the destination URL. |
| `--sentinel-shared-key KEY` | `SENTINEL_SHARED_KEY` | Required for Sentinel output | Supplies the base64 workspace shared key used to sign ingestion requests. |
| `--sentinel-log-type NAME` | `SENTINEL_LOG_TYPE` | `CatoEvents` | Sets the custom log type sent with each request. |

### Verbosity

`--verbose [LEVEL]` uses `VERBOSE` as its environment default. Bare `--verbose` selects level 1.

| Option | Detail |
| --- | --- |
| `--verbose 0` | Default. Output and run summary. |
| `--verbose 1` | Progress on stdout, including database maintenance, pagination, and retries. |
| `--verbose 2` | Also logs Cato API request details and HTTP response summaries to stderr. |
| `--verbose 3` | Also logs the full Cato API request and response bodies to stderr. |

Set `VERBOSE=0`, `1`, `2`, or `3` in the environment or `.env`. `VERBOSE=true` also selects level 1. Level 3 includes raw event data. API credentials sent in request headers are excluded from the diagnostic output.


