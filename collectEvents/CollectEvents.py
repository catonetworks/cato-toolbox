#!/usr/bin/env python3
"""
Cato eventsFeed collector.

CollectEvents.py fetches event records from the Cato GraphQL API, normalizes
them, and optionally deduplicates them with SQLite. It emits events to the
terminal, disk, a webhook, raw TCP, syslog, or Microsoft Sentinel.
"""

from __future__ import annotations

import argparse
import base64
import csv
import errno
import gzip
import hashlib
import hmac
import http.client
import json
import os
import re
import select
import signal
import socket
import sqlite3
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, Lock, Thread, current_thread, main_thread
from typing import Any, Callable, Iterable, Iterator, TextIO

__version__ = "1.3"

DISCLAIMER = (
    "CollectEvents.py is provided for demonstration purposes only.\n"
    "The organization deploying it is responsible for testing and validating it in its own environment before use.\n"
    "The script is provided as is, without warranty of any kind, express or implied."
)

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
CONSOLE_LOCK = Lock()
DEFAULT_API_URL = "https://api.catonetworks.com/api/v1/graphql2"
DEFAULT_MAX_PAGES = 10
DEFAULT_POLL_INTERVAL = 60
DEFAULT_ERROR_RETRY = 180
OUTPUT_CONNECT_TIMEOUT = 5
UDP_PROBE_TIMEOUT = 1
SENTINEL_URL = "https://{customer_id}.ods.opinsights.azure.com/api/logs?api-version=2016-04-01"
LEGACY_STATE_DB = Path.home() / ".collectEvents" / "collect_events.sqlite3"
DEFAULT_OUTPUT_MODE = "terminal"
DEFAULT_HASH_RETENTION_DAYS = 7
DEFAULT_OUTPUT_DIRECTORY = BASE_DIR / "logs"
DEFAULT_OUTPUT_FILE_NAME = "cato_events"
DEFAULT_OUTPUT_FILE_JSON = DEFAULT_OUTPUT_DIRECTORY / f"{DEFAULT_OUTPUT_FILE_NAME}.json"
DEFAULT_OUTPUT_FILE_CSV = DEFAULT_OUTPUT_DIRECTORY / f"{DEFAULT_OUTPUT_FILE_NAME}.csv"
SYSLOG_FACILITY_NAMES = {
    "kern": 0,
    "user": 1,
    "mail": 2,
    "daemon": 3,
    "auth": 4,
    "syslog": 5,
    "lpr": 6,
    "news": 7,
    "uucp": 8,
    "cron": 9,
    "authpriv": 10,
    "ftp": 11,
    "ntp": 12,
    "security": 13,
    "console": 14,
    "solaris-cron": 15,
    "local0": 16,
    "local1": 17,
    "local2": 18,
    "local3": 19,
    "local4": 20,
    "local5": 21,
    "local6": 22,
    "local7": 23,
}
SYSLOG_FACILITY_DISPLAY = {value: name for name, value in SYSLOG_FACILITY_NAMES.items()}
DEFAULT_SYSLOG_FACILITY_NAME = "local4"
DEFAULT_SYSLOG_FACILITY = SYSLOG_FACILITY_NAMES[DEFAULT_SYSLOG_FACILITY_NAME]
DEFAULT_SYSLOG_LEVEL = 6
DEFAULT_SYSLOG_PORT = 514
DEFAULT_SENTINEL_LOG_TYPE = "CatoEvents"
CONFIG_LABELS = {
    "STATE_DB": "State database path",
    "CONTINUOUS": "Continuous interval",
    "HASH_RETENTION_DAYS": "Hash retention days",
    "MAX_OUTPUT_FILES": "Maximum output files",
    "OUTPUT_RETENTION_DAYS": "Output retention days",
    "WEBHOOK_BATCH_SIZE": "Webhook batch size",
    "TCP_PORT": "TCP port",
    "SYSLOG_PORT": "Syslog port",
    "SYSLOG_FACILITY": "Syslog facility",
    "SYSLOG_LEVEL": "Syslog level",
}


GRAPHQL_QUERY = """
query eventsFeed($filters: [EventFeedFieldFilterInput!]) {{
  eventsFeed(
    accountIDs: [{account_id}]
{marker_argument}    filters: $filters
  ) {{
    marker
    fetchedCount
    accounts {{
      id
      errorString
      records {{
        time
        fieldsMap
      }}
    }}
  }}
}}
""".strip()

GRAPHQL_CHECK_QUERY = """
query CheckEventsFeed($filters: [EventFeedFieldFilterInput!]) {{
  eventsFeed(accountIDs: [{account_id}], filters: $filters) {{
    accounts {{
      id
      errorString
    }}
  }}
}}
""".strip()


class CollectEventsError(RuntimeError):
    """Base exception for expected collector failures."""


class ConfigurationError(CollectEventsError):
    """Raised when runtime configuration is incomplete or invalid."""


class RetryableCollectionError(CollectEventsError):
    """Raised when an unavailable service can be checked again later."""


class OutputError(RetryableCollectionError):
    """Raised when an output target rejects or cannot receive records."""


class FatalCollectionError(CollectEventsError):
    """Raised when a failure must stop collection."""


@dataclass(frozen=True)
class HashRow:
    hash_value: str
    inserted_at_utc: str
    event_timestamp: str
    account_id: str


@dataclass
class FetchResult:
    records: list[tuple[str, dict[str, Any]]]
    marker: str
    raw_count: int
    page_limit_reached: bool = False


@dataclass
class ProcessedRun:
    records: list[dict[str, Any]]
    staged_hashes: list[HashRow]
    marker: str
    save_marker: bool
    raw_count: int
    duplicate_count: int


@dataclass
class OutputResult:
    emitted_count: int
    error_count: int = 0
    failed_indexes: tuple[int, ...] = ()


@dataclass
class Config:
    api_key: str | None
    account_id: str | None
    api_url: str
    collection_instance: int
    filters: list[dict[str, Any]]
    explicit_marker: str | None
    ignore_marker: bool
    deduplication: bool
    state_db: Path
    state_db_reset: bool
    lock_file: Path
    force_unlock: bool
    hash_retention_days: int
    skip_db_maintenance: bool
    max_pages: int | None
    max_records: int | None
    verbose: int
    output_mode: str
    output_file: Path | None
    file_format: str | None
    pretty_json: bool
    append_collection_timestamp: bool
    max_output_files: int | None
    output_retention_days: int | None
    webhook_url: str | None
    webhook_mode: str
    webhook_batch_size: int | None
    sentinel_customer_id: str | None
    sentinel_shared_key: str | None
    sentinel_log_type: str
    tcp_host: str | None
    tcp_port: int | None
    tcp_tls: bool
    syslog_host: str | None
    syslog_port: int | None
    syslog_protocol: str
    syslog_facility: int
    syslog_level: int
    syslog_stop_on_error: bool
    sample_event: bool
    continuous_interval: int | None
    error_retry: int


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_console(message: str, stream: Any) -> None:
    with CONSOLE_LOCK:
        print(message, file=stream)


def log(config: Config, message: str, *, level: int = 1) -> None:
    if config.verbose >= level:
        stream = sys.stdout if level == 1 else sys.stderr
        write_console(f"{utc_now()} {message}", stream)


def load_env_file(path: Path = ENV_FILE) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def parse_bool(value: str, name: str) -> bool:
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"{name} must be true or false")


def resolve_path(value: str | Path | None, default: Path | None = None) -> Path | None:
    if value is None:
        return default
    path = Path(value)
    if path.is_absolute():
        return path
    return BASE_DIR / path


def parse_positive_int(value: str, name: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"{name} must be an integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"{name} must be greater than zero")
    return parsed


def env_positive_int(name: str, default: int | None = None) -> int | None:
    label = CONFIG_LABELS.get(name, name)
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{label} must be an integer") from exc
    if parsed <= 0:
        raise ConfigurationError(f"{label} must be greater than zero")
    return parsed


def env_continuous_interval() -> int | None:
    value = os.environ.get("CONTINUOUS", "").strip().lower()
    if value in {"true", "yes", "on"}:
        return DEFAULT_POLL_INTERVAL
    if value in {"", "0", "false", "no", "off"}:
        return None
    return env_positive_int("CONTINUOUS")


def parse_int_range(value: str, name: str, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"{name} must be an integer") from exc
    if parsed < minimum or parsed > maximum:
        raise argparse.ArgumentTypeError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def env_int_range(name: str, default: int, minimum: int, maximum: int) -> int:
    label = CONFIG_LABELS.get(name, name)
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{label} must be an integer") from exc
    if parsed < minimum or parsed > maximum:
        raise ConfigurationError(f"{label} must be between {minimum} and {maximum}")
    return parsed


def parse_syslog_facility(value: str) -> int:
    normalized = str(value).strip().lower()
    if normalized in SYSLOG_FACILITY_NAMES:
        return SYSLOG_FACILITY_NAMES[normalized]
    try:
        parsed = int(normalized)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "--syslog-facility must be a facility name such as local4 or a number from 0 to 23"
        ) from exc
    if parsed < 0 or parsed > 23:
        raise argparse.ArgumentTypeError("--syslog-facility must be between 0 and 23")
    return parsed


def env_syslog_facility(name: str, default: str = DEFAULT_SYSLOG_FACILITY_NAME) -> int:
    label = CONFIG_LABELS.get(name, name)
    value = os.environ.get(name, default)
    try:
        return parse_syslog_facility(value)
    except argparse.ArgumentTypeError as exc:
        message = str(exc).replace("--syslog-facility", label)
        raise ConfigurationError(message) from exc


def syslog_facility_display(facility: int) -> str:
    return SYSLOG_FACILITY_DISPLAY.get(facility, str(facility))


def parse_filters(
    *,
    event_types: list[str] | None = None,
    event_sub_types: list[str] | None = None,
) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    for field_name, option, entries in (
        ("event_type", "--event-type", event_types),
        ("event_sub_type", "--event-sub-type", event_sub_types),
    ):
        if not entries:
            continue
        values = [value.strip() for entry in entries for value in entry.split(",")]
        if not all(values):
            raise ConfigurationError(f"{option} requires nonempty event values")
        filters.append({
            "fieldName": field_name,
            "operator": "is" if len(values) == 1 else "in",
            "values": values,
        })
    return filters


def help_default(text: str, default_text: str) -> str:
    return f"{text} (default: {default_text})"


def default_display(value: Any, fallback: str = "none", secret: bool = False) -> str:
    if value is None or value == "":
        return fallback
    if secret:
        return "set, hidden"
    return str(value)


def output_extension(file_format: str) -> str:
    if file_format == "csv":
        return ".csv"
    return ".json"


def validate_output_file_name(file_name: str) -> None:
    candidate = Path(file_name)
    if candidate.is_absolute() or candidate.name != file_name:
        raise ConfigurationError("--output-file-name must be a file name, not a path")


def output_file_name_with_extension(file_name: str, file_format: str) -> str:
    validate_output_file_name(file_name)
    candidate = Path(file_name)
    if candidate.suffix.lower() in {".json", ".csv"}:
        base_name = candidate.stem
    else:
        base_name = candidate.name
    return f"{base_name}{output_extension(file_format)}"


def resolve_output_file_path(
    output_mode: str,
    file_format: str | None,
    output_file: str | None,
    output_directory: str | None,
    output_file_name: str | None,
) -> Path | None:
    if output_mode not in {"json", "csv"}:
        return None
    if output_file:
        return resolve_path(output_file)

    disk_format = (file_format or output_mode).lower()
    directory = resolve_path(output_directory or DEFAULT_OUTPUT_DIRECTORY)
    if directory is None:
        raise ConfigurationError("--output-directory could not be resolved")

    file_name = output_file_name or DEFAULT_OUTPUT_FILE_NAME
    return directory / output_file_name_with_extension(file_name, disk_format)


class WideHelpFormatter(argparse.HelpFormatter):
    def __init__(self, prog: str):
        super().__init__(prog, max_help_position=64, width=220)


def build_parser() -> argparse.ArgumentParser:
    api_key_default = os.environ.get("CATO_API_KEY")
    account_id_default = os.environ.get("CATO_ACCOUNT_ID")
    api_url_default = os.environ.get("CATO_API_URL", DEFAULT_API_URL)
    marker_default = os.environ.get("CATO_MARKER")
    verbose_value = os.environ.get("VERBOSE", "").strip()
    verbose_default = int(verbose_value) if verbose_value in {"2", "3"} else int(env_bool("VERBOSE"))
    state_db_default = os.environ.get("STATE_DB") or None
    state_db_reset_default = env_bool("STATE_DB_RESET")
    lock_file_default = os.environ.get("RUN_LOCK_FILE")
    hash_retention_days_default = env_positive_int("HASH_RETENTION_DAYS", DEFAULT_HASH_RETENTION_DAYS)
    output_default = os.environ.get("OUTPUT_MODE", DEFAULT_OUTPUT_MODE).lower()
    output_file_default = os.environ.get("OUTPUT_FILE")
    output_directory_default = os.environ.get("OUTPUT_DIRECTORY", str(DEFAULT_OUTPUT_DIRECTORY))
    output_file_name_default = os.environ.get("OUTPUT_FILE_NAME")
    file_format_default = os.environ.get("FILE_FORMAT")
    pretty_json_default = env_bool("PRETTY_JSON")
    append_collection_timestamp_default = env_bool("APPEND_COLLECTION_TIMESTAMP", True)
    max_output_files_default = env_positive_int("MAX_OUTPUT_FILES")
    output_retention_days_default = env_positive_int("OUTPUT_RETENTION_DAYS")
    webhook_url_default = os.environ.get("WEBHOOK_URL")
    webhook_mode_default = os.environ.get("WEBHOOK_MODE", "batch-json").lower()
    webhook_batch_size_default = env_positive_int("WEBHOOK_BATCH_SIZE")
    sentinel_customer_id_default = os.environ.get("SENTINEL_CUSTOMER_ID")
    sentinel_shared_key_default = os.environ.get("SENTINEL_SHARED_KEY")
    sentinel_log_type_default = os.environ.get("SENTINEL_LOG_TYPE", DEFAULT_SENTINEL_LOG_TYPE)
    tcp_host_default = os.environ.get("TCP_HOST")
    tcp_port_default = env_positive_int("TCP_PORT")
    syslog_host_default = os.environ.get("SYSLOG_HOST")
    syslog_port_default = env_positive_int("SYSLOG_PORT", DEFAULT_SYSLOG_PORT)
    syslog_protocol_default = os.environ.get("SYSLOG_PROTOCOL", "udp").lower()
    syslog_facility_default = env_syslog_facility("SYSLOG_FACILITY")
    syslog_level_default = env_int_range("SYSLOG_LEVEL", DEFAULT_SYSLOG_LEVEL, 0, 7)
    syslog_stop_on_error_default = env_bool("SYSLOG_STOP_ON_ERROR")

    parser = argparse.ArgumentParser(
        prog="CollectEvents.py",
        description="Cato eventsFeed collector with optional SQLite deduplication.",
        formatter_class=WideHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Print the collector version and exit.",
    )
    parser.add_argument(
        "--api-key",
        default=api_key_default,
        help=help_default("Cato API key", default_display(api_key_default, "required unless --sample-event", secret=True)),
    )
    parser.add_argument(
        "--account-id",
        default=account_id_default,
        help=help_default("Cato account ID", default_display(account_id_default, "required unless --sample-event")),
    )
    parser.add_argument(
        "--collection-instance",
        type=lambda value: parse_int_range(value, "--collection-instance", 0, 10),
        default=os.environ.get("COLLECTION_INSTANCE") or 0,
        metavar="0-10",
        help="Collection instance for this account (default: 0).",
    )
    parser.add_argument(
        "--api-url",
        default=api_url_default,
        help=help_default("Cato GraphQL API URL", default_display(api_url_default)),
    )
    parser.add_argument(
        "--event-type",
        action="append",
        dest="event_types",
        metavar="VALUE",
        help="Filter by event type. Repeat the option or supply comma-separated values.",
    )
    parser.add_argument(
        "--event-sub-type",
        action="append",
        dest="event_sub_types",
        metavar="VALUE",
        help="Filter by event subtype. Repeat the option or supply comma-separated values.",
    )
    parser.add_argument(
        "--marker",
        default=marker_default,
        help=help_default("Initial marker value for this run", default_display(marker_default, "stored marker or current queue position")),
    )
    parser.add_argument(
        "--ignore-marker",
        action="store_true",
        default=env_bool("IGNORE_MARKER"),
        help=help_default("Start without a marker, follow markers returned by Cato, and skip saving the marker", str(env_bool("IGNORE_MARKER")).lower()),
    )
    parser.add_argument(
        "--deduplication",
        action="store_true",
        default=env_bool("DEDUPLICATION"),
        help="Enable event hash deduplication in SQLite (default: off).",
    )

    parser.add_argument(
        "--state-db",
        default=state_db_default,
        help=help_default("SQLite state database path", default_display(state_db_default, "per account and instance")),
    )
    parser.add_argument(
        "--state-db-reset",
        action="store_true",
        default=state_db_reset_default,
        help=help_default("Clear the SQLite state database before starting", str(state_db_reset_default).lower()),
    )
    parser.add_argument(
        "--lock-file",
        default=lock_file_default,
        help=help_default("Run lock file path", default_display(lock_file_default, "state DB path plus .lock")),
    )
    parser.add_argument(
        "--force-unlock",
        action="store_true",
        default=env_bool("FORCE_UNLOCK"),
        help=help_default("Remove an existing lock file before starting", str(env_bool("FORCE_UNLOCK")).lower()),
    )
    parser.add_argument(
        "--hash-retention-days",
        type=lambda value: parse_positive_int(value, "--hash-retention-days"),
        default=hash_retention_days_default,
        help=help_default("With deduplication enabled, delete hashes older than this many days", default_display(hash_retention_days_default)),
    )
    parser.add_argument(
        "--skip-db-maintenance",
        action="store_true",
        default=env_bool("SKIP_DB_MAINTENANCE"),
        help=help_default("Skip deleting expired hashes when deduplication is enabled", str(env_bool("SKIP_DB_MAINTENANCE")).lower()),
    )
    parser.add_argument(
        "--max-pages",
        type=lambda value: parse_positive_int(value, "--max-pages"),
        default=os.environ.get("MAX_PAGES") or None,
        help=f"Maximum API pages per batch in single and continuous modes (default: {DEFAULT_MAX_PAGES}).",
    )
    parser.add_argument(
        "--max-records",
        type=lambda value: parse_positive_int(value, "--max-records"),
        default=os.environ.get("MAX_RECORDS") or None,
        help=help_default("Stop after this many fetched raw records; marker is not saved", "none"),
    )
    parser.add_argument(
        "--verbose",
        nargs="?",
        const=1,
        type=int,
        choices=range(4),
        metavar="LEVEL",
        default=verbose_default,
        help=help_default("0 quiet, 1 progress, 2 Cato API request and response summaries, 3 full payloads", str(verbose_default)),
    )
    parser.add_argument(
        "--sample-event",
        action="store_true",
        default=env_bool("SAMPLE_EVENT"),
        help=help_default("Run the pipeline with one local sample event and no Cato API call", str(env_bool("SAMPLE_EVENT")).lower()),
    )
    parser.add_argument(
        "--run-checks",
        action="store_true",
        default=env_bool("RUN_CHECKS"),
        help="Report startup checks and exit without collecting events or updating saved state.",
    )
    parser.add_argument(
        "--continuous",
        nargs="?",
        const=DEFAULT_POLL_INTERVAL,
        type=lambda value: parse_positive_int(value, "--continuous"),
        default=env_continuous_interval(),
        metavar="SECONDS",
        help="Repeat collection until stopped. Wait SECONDS between cycles (default: 60 when enabled).",
    )
    parser.add_argument(
        "--error-retry",
        type=lambda value: parse_positive_int(value, "--error-retry"),
        default=os.environ.get("ERROR_RETRY") or DEFAULT_ERROR_RETRY,
        metavar="SECONDS",
        help=f"Seconds to wait after a recoverable error in continuous mode (default: {DEFAULT_ERROR_RETRY}).",
    )

    parser.add_argument(
        "--output",
        choices=("terminal", "json", "csv", "webhook", "tcp", "syslog", "sentinel"),
        default=output_default,
        help=help_default("Output target", default_display(output_default)),
    )
    parser.add_argument(
        "--output-file",
        default=output_file_default,
        help=help_default("Full output file path for json or csv modes; overrides output directory and output file name", default_display(output_file_default, "none")),
    )
    parser.add_argument(
        "--output-directory",
        default=output_directory_default,
        help=help_default("Output directory for json or csv modes", default_display(output_directory_default)),
    )
    parser.add_argument(
        "--output-file-name",
        default=output_file_name_default,
        help=help_default("Output file base name for json or csv modes; .json or .csv is appended automatically", default_display(output_file_name_default, "per account and instance")),
    )
    parser.add_argument(
        "--file-format",
        choices=("json", "csv"),
        default=file_format_default,
        help=help_default("Disk format", default_display(file_format_default, "selected disk output mode")),
    )
    parser.add_argument(
        "--pretty-json",
        action="store_true",
        default=pretty_json_default,
        help=help_default("Write human-readable indented JSON for disk JSON output", str(pretty_json_default).lower()),
    )
    parser.add_argument(
        "--append-collection-timestamp",
        type=lambda value: parse_bool(value, "--append-collection-timestamp"),
        metavar="true|false",
        default=append_collection_timestamp_default,
        help=help_default("Append the collection UTC date/time to disk output file names", str(append_collection_timestamp_default).lower()),
    )
    parser.add_argument(
        "--max-output-files",
        type=lambda value: parse_positive_int(value, "--max-output-files"),
        default=max_output_files_default,
        help=help_default("Keep only the newest N disk output files for this output file name", default_display(max_output_files_default)),
    )
    parser.add_argument(
        "--output-retention-days",
        type=lambda value: parse_positive_int(value, "--output-retention-days"),
        default=output_retention_days_default,
        help=help_default("Delete disk output files for this output file name older than this many days", default_display(output_retention_days_default)),
    )

    parser.add_argument(
        "--webhook-url",
        default=webhook_url_default,
        help=help_default("Webhook URL", default_display(webhook_url_default, "required for webhook output", secret=True)),
    )
    parser.add_argument(
        "--webhook-mode",
        choices=("batch-json", "batch-ndjson", "per-event"),
        default=webhook_mode_default,
        help=help_default("Webhook payload mode", default_display(webhook_mode_default)),
    )
    parser.add_argument(
        "--webhook-batch-size",
        type=lambda value: parse_positive_int(value, "--webhook-batch-size"),
        default=webhook_batch_size_default,
        help=help_default("Records per HTTP request for batch-json and batch-ndjson webhook modes", default_display(webhook_batch_size_default, "all records")),
    )
    parser.add_argument(
        "--sentinel-customer-id",
        default=sentinel_customer_id_default,
        help=help_default("Microsoft Sentinel workspace/customer ID", default_display(sentinel_customer_id_default, "required for sentinel output")),
    )
    parser.add_argument(
        "--sentinel-shared-key",
        default=sentinel_shared_key_default,
        help=help_default("Microsoft Sentinel shared key", default_display(sentinel_shared_key_default, "required for sentinel output", secret=True)),
    )
    parser.add_argument(
        "--sentinel-log-type",
        default=sentinel_log_type_default,
        help=help_default("Microsoft Sentinel custom log type", default_display(sentinel_log_type_default)),
    )

    parser.add_argument(
        "--tcp-host",
        default=tcp_host_default,
        help=help_default("Raw TCP output host", default_display(tcp_host_default, "required for tcp output")),
    )
    parser.add_argument(
        "--tcp-port",
        type=int,
        default=tcp_port_default,
        help=help_default("Raw TCP output port", default_display(tcp_port_default, "required for tcp output")),
    )
    parser.add_argument(
        "--tcp-tls",
        action="store_true",
        default=env_bool("TCP_TLS"),
        help=help_default("Wrap raw TCP output with TLS", str(env_bool("TCP_TLS")).lower()),
    )

    parser.add_argument(
        "--syslog-host",
        default=syslog_host_default,
        help=help_default("Syslog host", default_display(syslog_host_default, "required for syslog output")),
    )
    parser.add_argument(
        "--syslog-port",
        type=int,
        default=syslog_port_default,
        help=help_default("Syslog port", default_display(syslog_port_default)),
    )
    parser.add_argument(
        "--syslog-protocol",
        choices=("udp", "tcp"),
        default=syslog_protocol_default,
        help=help_default("Syslog transport", default_display(syslog_protocol_default)),
    )
    parser.add_argument(
        "--syslog-facility",
        type=parse_syslog_facility,
        default=syslog_facility_default,
        help=help_default("Syslog facility name or number", syslog_facility_display(syslog_facility_default)),
    )
    parser.add_argument(
        "--syslog-level",
        type=lambda value: parse_int_range(value, "--syslog-level", 0, 7),
        default=syslog_level_default,
        help=help_default("Syslog severity level, where 6 is informational", default_display(syslog_level_default)),
    )
    parser.add_argument(
        "--syslog-stop-on-error",
        action="store_true",
        default=syslog_stop_on_error_default,
        help=help_default("Stop the UDP syslog batch after the first send error", str(syslog_stop_on_error_default).lower()),
    )
    return parser


def config_from_args(args: argparse.Namespace) -> Config:
    account_name = "sample_only"
    if args.account_id and not args.sample_event:
        account_name = args.account_id
        if not re.fullmatch(r"[a-z0-9-]{1,64}", account_name):
            account_name = "id_" + hashlib.sha256(account_name.encode("utf-8")).hexdigest()[:24]
    name_suffix = f"{account_name}_{args.collection_instance}"
    state_db = resolve_path(args.state_db) or LEGACY_STATE_DB.with_name(f"collect_events_{name_suffix}.sqlite3")
    lock_file = resolve_path(args.lock_file) if args.lock_file else state_db.with_suffix(state_db.suffix + ".lock")

    output_file = resolve_output_file_path(
        args.output.lower(),
        args.file_format.lower() if args.file_format else None,
        args.output_file,
        args.output_directory,
        args.output_file_name or f"{DEFAULT_OUTPUT_FILE_NAME}_{name_suffix}",
    )

    event_type = os.environ.get("EVENT_TYPE", "").strip()
    event_sub_type = os.environ.get("EVENT_SUB_TYPE", "").strip()
    filters = parse_filters(
        event_types=args.event_types or ([event_type] if event_type else None),
        event_sub_types=args.event_sub_types or ([event_sub_type] if event_sub_type else None),
    )
    config = Config(
        api_key=args.api_key,
        account_id=args.account_id,
        api_url=args.api_url,
        collection_instance=args.collection_instance,
        filters=filters,
        explicit_marker=args.marker,
        ignore_marker=args.ignore_marker,
        deduplication=args.deduplication,
        state_db=state_db,
        state_db_reset=args.state_db_reset,
        lock_file=lock_file,
        force_unlock=args.force_unlock,
        hash_retention_days=args.hash_retention_days,
        skip_db_maintenance=args.skip_db_maintenance,
        max_pages=args.max_pages,
        max_records=args.max_records,
        verbose=args.verbose,
        output_mode=args.output.lower(),
        output_file=output_file,
        file_format=args.file_format.lower() if args.file_format else None,
        pretty_json=args.pretty_json,
        append_collection_timestamp=args.append_collection_timestamp,
        max_output_files=args.max_output_files,
        output_retention_days=args.output_retention_days,
        webhook_url=args.webhook_url,
        webhook_mode=args.webhook_mode.lower(),
        webhook_batch_size=args.webhook_batch_size,
        sentinel_customer_id=args.sentinel_customer_id,
        sentinel_shared_key=args.sentinel_shared_key,
        sentinel_log_type=args.sentinel_log_type,
        tcp_host=args.tcp_host,
        tcp_port=args.tcp_port,
        tcp_tls=args.tcp_tls,
        syslog_host=args.syslog_host,
        syslog_port=args.syslog_port,
        syslog_protocol=args.syslog_protocol.lower(),
        syslog_facility=args.syslog_facility,
        syslog_level=args.syslog_level,
        syslog_stop_on_error=args.syslog_stop_on_error,
        sample_event=args.sample_event,
        continuous_interval=args.continuous,
        error_retry=args.error_retry,
    )
    validate_config(config, require_cma_credentials=not args.run_checks)
    return config


def validate_config(config: Config, *, require_cma_credentials: bool = True) -> None:
    if config.output_mode not in {"terminal", "json", "csv", "webhook", "tcp", "syslog", "sentinel"}:
        raise ConfigurationError("Output mode must be one of: terminal, json, csv, webhook, tcp, syslog, sentinel")
    if config.file_format is not None and config.file_format not in {"json", "csv"}:
        raise ConfigurationError("File format must be one of: json, csv")
    if config.webhook_mode not in {"batch-json", "batch-ndjson", "per-event"}:
        raise ConfigurationError("Webhook mode must be one of: batch-json, batch-ndjson, per-event")
    if config.syslog_protocol not in {"udp", "tcp"}:
        raise ConfigurationError("Syslog protocol must be one of: udp, tcp")
    if config.syslog_facility < 0 or config.syslog_facility > 23:
        raise ConfigurationError("Syslog facility must be between 0 and 23")
    if config.syslog_level < 0 or config.syslog_level > 7:
        raise ConfigurationError("Syslog level must be between 0 and 7")

    missing: list[str] = []
    if require_cma_credentials and not config.sample_event:
        if not config.api_key:
            missing.append("Cato API key (--api-key)")
        if not config.account_id:
            missing.append("Cato account ID (--account-id)")
    if config.output_mode in {"json", "csv"} and config.output_file is None:
        missing.append("disk output file (--output-file)")
    if config.output_mode == "webhook" and not config.webhook_url:
        missing.append("webhook URL (--webhook-url)")
    if config.output_mode == "sentinel":
        if not config.sentinel_customer_id:
            missing.append("Microsoft Sentinel customer ID (--sentinel-customer-id)")
        if not config.sentinel_shared_key:
            missing.append("Microsoft Sentinel shared key (--sentinel-shared-key)")
        if not config.sentinel_log_type:
            missing.append("Microsoft Sentinel log type (--sentinel-log-type)")
    if config.output_mode == "tcp":
        if not config.tcp_host:
            missing.append("TCP host (--tcp-host)")
        if config.tcp_port is None:
            missing.append("TCP port (--tcp-port)")
    if config.output_mode == "syslog":
        if not config.syslog_host:
            missing.append("syslog host (--syslog-host)")
        if config.syslog_port is None:
            missing.append("syslog port (--syslog-port)")

    if missing:
        raise ConfigurationError("Missing required values: " + "; ".join(missing))

    if config.output_mode == "tcp":
        validate_port(config.tcp_port, "TCP")
    if config.output_mode == "syslog":
        validate_port(config.syslog_port, "Syslog")


def validate_port(port: int, name: str) -> None:
    if port <= 0 or port > 65535:
        raise ConfigurationError(f"{name} port must be between 1 and 65535")


class RunLock:
    def __init__(self, path: Path, force_unlock: bool = False):
        self.path = path
        self.force_unlock = force_unlock
        self.fd: int | None = None

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.force_unlock and self.path.exists():
            self.path.unlink()
        try:
            self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise CollectEventsError(
                f"Another CollectEvents.py run appears active; lock file exists at {self.path}. "
                "Use --force-unlock only after verifying no run is active."
            ) from exc

        try:
            payload = {
                "pid": os.getpid(),
                "started_at_utc": utc_now(),
            }
            os.write(self.fd, json.dumps(payload, indent=2).encode("utf-8"))
            os.fsync(self.fd)
        except BaseException:
            self._release()
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._release()

    def _release(self) -> None:
        if self.fd is None:
            return
        try:
            os.close(self.fd)
        finally:
            self.fd = None
            self.path.unlink(missing_ok=True)


class StateStore:
    def __init__(self, path: Path):
        self.path = path

    def migrate_legacy(self, config: Config) -> None:
        if self.path.exists() or not LEGACY_STATE_DB.is_file():
            return
        try:
            uri = LEGACY_STATE_DB.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as source:
                # Keep the ownership check and backup on the same SQLite snapshot.
                source.execute("BEGIN")
                if not source.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'event_feed_state'"
                ).fetchone():
                    return
                state = dict(source.execute("SELECT key, value FROM event_feed_state"))
                if (
                    not state.get("marker")
                    or state.get("account_id") != config.account_id
                    or state.get("api_url") not in (None, "", config.api_url)
                ):
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=self.path.parent) as directory:
                    staged = Path(directory) / self.path.name
                    if config.deduplication:
                        with closing(sqlite3.connect(staged)) as target:
                            source.backup(target)
                    else:
                        staging_store = StateStore(staged)
                        staging_store.initialize()
                        staging_store.commit_success([], state["marker"], config, save_marker=True)
                    staged.replace(self.path)
        except (OSError, sqlite3.Error) as exc:
            raise CollectEventsError(f"Could not migrate the saved state from {LEGACY_STATE_DB}: {exc}") from exc
        log(config, f"Copied existing collector state from {LEGACY_STATE_DB}")

    def reset(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for candidate in (
            self.path,
            Path(str(self.path) + "-wal"),
            Path(str(self.path) + "-shm"),
            Path(str(self.path) + "-journal"),
        ):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(self.connect()) as conn, conn:
                yield conn
        except (sqlite3.Error, OSError) as exc:
            raise FatalCollectionError(f"State database operation failed for {self.path}: {exc}") from exc

    def initialize(self, *, deduplication: bool = False) -> None:
        with self.session() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_feed_state (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """
            )
            if not deduplication:
                return
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_hashes (
                    hash TEXT PRIMARY KEY,
                    inserted_at_utc TEXT NOT NULL,
                    event_timestamp TEXT,
                    account_id TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_event_hashes_inserted_at ON event_hashes(inserted_at_utc)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_event_hashes_account_time ON event_hashes(account_id, event_timestamp)"
            )

    def maintain(self, retention_days: int) -> int:
        cutoff = (
            datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=retention_days)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.session() as conn:
            cursor = conn.execute(
                "DELETE FROM event_hashes WHERE inserted_at_utc < ?",
                (cutoff,),
            )
            return cursor.rowcount

    def get_state(self) -> dict[str, str]:
        with self.session() as conn:
            rows = conn.execute("SELECT key, value FROM event_feed_state").fetchall()
        return {key: value for key, value in rows}

    def load_marker(self, config: Config) -> str | None:
        state = self.get_state()
        marker = state.get("marker")
        if not marker:
            return None

        state_account_id = state.get("account_id")
        state_api_url = state.get("api_url")
        if state_account_id and config.account_id and state_account_id != config.account_id:
            return None
        if state_api_url and state_api_url != config.api_url:
            return None
        return marker

    def existing_hashes(self, hashes: Iterable[str]) -> set[str]:
        hash_list = list(dict.fromkeys(hashes))
        if not hash_list:
            return set()

        existing: set[str] = set()
        with self.session() as conn:
            for start in range(0, len(hash_list), 900):
                chunk = hash_list[start : start + 900]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT hash FROM event_hashes WHERE hash IN ({placeholders})",
                    chunk,
                ).fetchall()
                existing.update(row[0] for row in rows)
        return existing

    def commit_success(self, hashes: list[HashRow], marker: str, config: Config, save_marker: bool) -> None:
        with self.session() as conn:
            if hashes:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO event_hashes(hash, inserted_at_utc, event_timestamp, account_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (row.hash_value, row.inserted_at_utc, row.event_timestamp, row.account_id)
                        for row in hashes
                    ],
                )
            if save_marker and marker:
                state_values = {
                    "marker": marker,
                    "account_id": config.account_id or "",
                    "api_url": config.api_url,
                    "updated_at_utc": utc_now(),
                }
                conn.executemany(
                    """
                    INSERT INTO event_feed_state(key, value) VALUES(?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    state_values.items(),
                )


def flat_fields_to_dict(flat_fields: Any) -> dict[str, Any]:
    flat_fields_dict: dict[str, Any] = {}
    if isinstance(flat_fields, dict):
        return flat_fields
    if not isinstance(flat_fields, list):
        return flat_fields_dict

    for field in flat_fields:
        if isinstance(field, (list, tuple)) and len(field) >= 2:
            flat_fields_dict[str(field[0])] = field[1]
        elif isinstance(field, dict):
            field_name = field.get("name") or field.get("fieldName") or field.get("key")
            field_value = field.get("value")
            if field_name is not None:
                flat_fields_dict[str(field_name)] = field_value
    return flat_fields_dict


def normalize_event_record(record: dict[str, Any], account_id: str | None) -> dict[str, Any]:
    event_data: dict[str, Any] = {}
    fields_map = record.get("fieldsMap")
    flat_fields = record.get("flatFields")

    if isinstance(fields_map, dict):
        event_data.update(fields_map)
    else:
        event_data.update(flat_fields_to_dict(flat_fields))

    event_time = record.get("time")
    if event_time:
        event_data["event_timestamp"] = event_time

    if account_id and "account_id" not in event_data:
        event_data["account_id"] = account_id

    return dict(
        sorted(
            event_data.items(),
            key=lambda item: item[0] == "event_timestamp",
            reverse=True,
        )
    )


def record_identity(event_record: dict[str, Any]) -> str:
    serialized = json.dumps(
        event_record,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def event_sort_key(record: dict[str, Any]) -> tuple[str, str]:
    timestamp = str(record.get("event_timestamp") or "")
    return timestamp, record_identity(record)


def prepare_records(
    raw_records: list[tuple[str, dict[str, Any]]],
    store: StateStore,
    fallback_account_id: str | None,
    *,
    deduplication: bool = False,
) -> tuple[list[dict[str, Any]], list[HashRow], int]:
    normalized = [
        normalize_event_record(record, account_id or fallback_account_id)
        for account_id, record in raw_records
    ]
    if not deduplication:
        normalized.sort(key=lambda record: str(record.get("event_timestamp") or ""))
        return normalized, [], 0

    normalized.sort(key=event_sort_key)

    hashes = [record_identity(record) for record in normalized]
    existing = store.existing_hashes(hashes)
    seen_this_run: set[str] = set()
    accepted: list[dict[str, Any]] = []
    staged_hashes: list[HashRow] = []
    duplicate_count = 0
    inserted_at = utc_now()

    for event_record, hash_value in zip(normalized, hashes):
        if hash_value in existing or hash_value in seen_this_run:
            duplicate_count += 1
            continue
        seen_this_run.add(hash_value)
        accepted.append(event_record)
        staged_hashes.append(
            HashRow(
                hash_value=hash_value,
                inserted_at_utc=inserted_at,
                event_timestamp=str(event_record.get("event_timestamp") or ""),
                account_id=str(event_record.get("account_id") or fallback_account_id or ""),
            )
        )

    return accepted, staged_hashes, duplicate_count


class CatoApiClient:
    def __init__(self, config: Config, shutdown: Shutdown, pending_delivery: Future[bool] | None = None):
        self.config = config
        self.shutdown = shutdown
        self.pending_delivery = pending_delivery

    def post_graphql(self, marker: str | None, *, check_only: bool = False) -> dict[str, Any]:
        account_id = self.config.account_id or ""
        # The legacy feed sends numeric account IDs as GraphQL integer literals.
        account_literal = account_id if re.fullmatch(r"0|[1-9][0-9]*", account_id) else json.dumps(account_id)
        template = GRAPHQL_CHECK_QUERY if check_only else GRAPHQL_QUERY
        query = template.format(
            account_id=account_literal,
            marker_argument=f"    marker: {json.dumps(marker)}\n" if marker is not None else "",
        )
        headers = {
            "x-api-key": self.config.api_key or "",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": "CollectEvents.py",
        }
        filters = [] if check_only else self.config.filters
        operation = "CheckEventsFeed" if check_only else "eventsFeed"
        payload = {"query": query, "variables": {"filters": filters}}
        request_data = json.dumps(payload).encode("utf-8")

        retry_count = 0
        while True:
            self.shutdown.check()
            if self.pending_delivery is not None and self.pending_delivery.done():
                self.pending_delivery.result()
            try:
                request = urllib.request.Request(
                    self.config.api_url,
                    data=request_data,
                    headers=headers,
                    method="POST",
                )
                if self.config.verbose >= 2:
                    url = urllib.parse.urlsplit(request.full_url)
                    endpoint = urllib.parse.urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", ""))
                    log(
                        self.config,
                        f"Cato API request: POST {endpoint} operation={operation} "
                        f"accountIDs=[{account_literal}] marker={marker!r} filters={json.dumps(filters)}",
                        level=2,
                    )
                if self.config.verbose >= 3:
                    log(self.config, f"Cato API request payload:\n{request_data.decode('utf-8')}", level=3)
                with urllib.request.urlopen(request, timeout=OUTPUT_CONNECT_TIMEOUT if check_only else 60) as response:
                    result = json.loads(self._read_response(response))
            except urllib.error.HTTPError as exc:
                with exc:
                    if self.config.verbose >= 3:
                        try:
                            self._read_response(exc)
                        except (OSError, EOFError, http.client.HTTPException, zlib.error) as read_error:
                            log(self.config, f"Could not read Cato API error response: {read_error}", level=3)
                    else:
                        log(self.config, f"Cato API response: HTTP {exc.code}", level=2)
                if check_only:
                    if exc.code == 429 or 500 <= exc.code < 600:
                        raise RetryableCollectionError(f"Cato API returned HTTP {exc.code}") from exc
                    raise CollectEventsError(f"Cato API returned HTTP {exc.code}") from exc
                retry_count = self._sleep_or_raise_http(exc, retry_count)
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if check_only:
                    raise RetryableCollectionError(f"Cato API request failed: {exc}") from exc
                retry_count = self._sleep_or_raise_error(exc, retry_count)
                continue
            except json.JSONDecodeError as exc:
                raise CollectEventsError(f"Cato API returned invalid JSON: {exc}") from exc

            if not isinstance(result, dict):
                raise CollectEventsError("Cato API returned an invalid GraphQL response")
            if self._is_rate_limit_payload(result):
                if check_only:
                    raise RetryableCollectionError("Cato API returned a rate limit response")
                retry_count = self._sleep_or_raise_message("Cato API rate limit response", retry_count, delay=5)
                continue
            if result.get("errors"):
                raise CollectEventsError(
                    "Cato API returned errors: " + json.dumps(result["errors"], indent=2)
                )
            return result

    def _read_response(self, response: http.client.HTTPResponse | urllib.error.HTTPError) -> str:
        body = response.read()
        log(self.config, f"Cato API response: HTTP {response.status}, {len(body)} bytes", level=2)
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            body = gzip.decompress(body)
        text = body.decode("utf-8", "replace")
        if self.config.verbose >= 3:
            log(self.config, f"Cato API response payload:\n{text}", level=3)
        return text

    def _sleep_or_raise_http(self, exc: urllib.error.HTTPError, retry_count: int) -> int:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_count >= 10:
            raise CollectEventsError(f"Cato API HTTP error retry limit exceeded: {exc.code}") from exc
        try:
            delay = float(retry_after) if retry_after is not None else min(2**retry_count, 30)
        except ValueError:
            delay = min(2**retry_count, 30)
        log(self.config, f"Cato API HTTP {exc.code}; retrying in {delay:.1f}s")
        self.shutdown.wait(delay)
        return retry_count + 1

    def _sleep_or_raise_error(self, exc: BaseException, retry_count: int) -> int:
        if retry_count >= 10:
            raise CollectEventsError(f"Cato API retry limit exceeded: {exc}") from exc
        delay = min(2**retry_count, 30)
        log(self.config, f"Cato API request failed: {exc}; retrying in {delay:.1f}s")
        self.shutdown.wait(delay)
        return retry_count + 1

    def _sleep_or_raise_message(self, message: str, retry_count: int, delay: float) -> int:
        if retry_count >= 10:
            raise CollectEventsError(f"{message}; retry limit exceeded")
        log(self.config, f"{message}; retrying in {delay:.1f}s")
        self.shutdown.wait(delay)
        return retry_count + 1

    @staticmethod
    def _is_rate_limit_payload(result: dict[str, Any]) -> bool:
        errors = result.get("errors")
        if not isinstance(errors, list):
            return False
        return any("rate limit" in str(error).lower() for error in errors)


def extract_raw_records(events_feed: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    accounts = events_feed.get("accounts")
    if accounts is None:
        return []
    if not isinstance(accounts, list):
        raise CollectEventsError("Cato API returned invalid eventsFeed accounts")

    raw_records: list[tuple[str, dict[str, Any]]] = []
    for account in accounts:
        if not isinstance(account, dict):
            raise CollectEventsError("Cato API returned an invalid eventsFeed account")
        account_id = str(account.get("id") or "")
        if account.get("errorString"):
            raise CollectEventsError(f"Cato eventsFeed failed for account {account_id}: {account['errorString']}")
        records = account.get("records")
        if records is None:
            continue
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise CollectEventsError(f"Cato API returned invalid event records for account {account_id}")
        raw_records.extend((account_id, record) for record in records)
    return raw_records


def sample_raw_records() -> list[tuple[str, dict[str, Any]]]:
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    account_id = "910427"
    client_ip = "10.42.8.17"
    resolver_ip = "198.51.100.53"
    resolver_domain = "resolver1.example.net"
    event_id = "a09e40b73c21df"
    return [
        (
            account_id,
            {
                "time": timestamp,
                "fieldsMap": {
                    "ISP_name": "Example Transit",
                    "account_id": account_id,
                    "account_name": "Example Labs",
                    "action": "Allow",
                    "app_stack": "TCP, DNS",
                    "application_id": "dns",
                    "application_name": "DNS",
                    "application_risk": "2",
                    "application_type": "System",
                    "cato_app": "dns",
                    "client_ip": client_ip,
                    "configured_host_name": "workstation-17.example.test",
                    "connection_origin": "Site",
                    "dest_country": "Ireland",
                    "dest_country_code": "IE",
                    "dest_domain": resolver_domain,
                    "dest_ip": resolver_ip,
                    "dest_port": "53",
                    "device_categories": "Workstation",
                    "device_id": "ac902bcf14e8357690de2241",
                    "device_manufacturer": "Example Hardware",
                    "device_model": "Example Desktop 400",
                    "device_name": "WORKSTATION-17",
                    "device_os_type": "Windows",
                    "device_type": "Desktop",
                    "dns_query": "portal.example.com",
                    "dns_record_type": "AAAA",
                    "domain_name": resolver_domain,
                    "event_count": "1",
                    "event_id": event_id,
                    "event_sub_type": "Internet Firewall",
                    "event_type": "Security",
                    "flow_id": "7364932851046720183",
                    "host_ip": client_ip,
                    "host_mac": "02:76:40:1a:8e:17",
                    "internalId": event_id,
                    "ip_protocol": "TCP",
                    "is_cloud_app": "false",
                    "is_sanctioned_app": "false",
                    "network_rule": "Branch DNS Routing",
                    "os_type": "OS_WINDOWS",
                    "pop_name": "Toronto",
                    "public_ip": "203.0.113.44",
                    "qos_priority": "20",
                    "rule_id": "5281407296381104752",
                    "rule_name": "Allow Branch DNS",
                    "server_ip": resolver_ip,
                    "socket_description": "Example Labs branch gateway",
                    "socket_serial": "2609900421",
                    "socket_version": "29.0.28042",
                    "src_city": "Toronto",
                    "src_country": "Canada",
                    "src_country_code": "CA",
                    "src_endpoint_type": "Site",
                    "src_ip": client_ip,
                    "src_is_site_or_vpn": "Site",
                    "src_isp_ip": "192.0.2.28",
                    "src_port": "49526",
                    "src_site_connection_type": "SOCKET_X1500",
                    "src_site_id": "74031",
                    "src_site_name": "Example Labs Toronto Branch",
                    "static_host": "true",
                    "subnet_name": "Branch Workstations",
                    "time": str(int(now.timestamp() * 1000)),
                    "time_str": timestamp,
                    "traffic_direction": "OUTBOUND",
                },
            },
        )
    ]


def fetch_raw_records(
    config: Config, start_marker: str | None, shutdown: Shutdown, *, pending_delivery: Future[bool] | None = None,
) -> FetchResult:
    shutdown.check()
    if config.sample_event:
        records = sample_raw_records()
        return FetchResult(records=records, marker=start_marker or "", raw_count=len(records))

    client = CatoApiClient(config, shutdown, pending_delivery)
    marker = start_marker
    if marker is None and not config.ignore_marker:
        marker = ""
    seen_markers = {marker}
    pages_fetched = 0
    max_pages = config.max_pages if config.max_pages is not None else DEFAULT_MAX_PAGES
    page_limit_reached = False
    all_raw_records: list[tuple[str, dict[str, Any]]] = []

    while pages_fetched < max_pages:
        page = pages_fetched + 1
        log(config, f"Fetching API page {page}")
        payload = client.post_graphql(marker)
        shutdown.check()
        data = payload.get("data")
        events_feed = data.get("eventsFeed") if isinstance(data, dict) else None
        if not isinstance(events_feed, dict):
            raise CollectEventsError("Unexpected Cato API response: missing data.eventsFeed")

        next_marker = events_feed.get("marker")
        records = extract_raw_records(events_feed)
        fetched_count = events_feed.get("fetchedCount", len(records))
        if next_marker is not None and not isinstance(next_marker, str):
            raise CollectEventsError("Cato eventsFeed returned an invalid marker")
        if not records and isinstance(fetched_count, int) and fetched_count > 0:
            raise CollectEventsError(f"Cato eventsFeed reported {fetched_count} events without returning any records")
        if records and not next_marker:
            raise CollectEventsError("Cato eventsFeed returned records without a marker")
        if next_marker and next_marker != marker and next_marker in seen_markers:
            raise CollectEventsError("Cato eventsFeed returned a marker from an earlier page")

        if config.max_records is not None:
            remaining = config.max_records - len(all_raw_records)
            records = records[:remaining]
        all_raw_records.extend(records)
        pages_fetched += 1
        log(
            config,
            f"Fetched page {page}: fetched={fetched_count} queued={len(records)} marker={next_marker!r}",
        )

        # A blank marker means the queue is empty. Keep the last usable position for the next run.
        if not next_marker or next_marker == marker:
            break
        marker = next_marker
        if fetched_count == 0 and not records:
            break
        if config.max_records is not None and len(all_raw_records) >= config.max_records:
            break
        seen_markers.add(marker)
    else:
        page_limit_reached = True

    return FetchResult(
        records=all_raw_records,
        marker=marker or "",
        raw_count=len(all_raw_records),
        page_limit_reached=page_limit_reached,
    )


def build_processed_run(config: Config, store: StateStore, fetch_result: FetchResult) -> ProcessedRun:
    accepted, staged_hashes, duplicate_count = prepare_records(
        fetch_result.records,
        store,
        config.account_id,
        deduplication=config.deduplication,
    )
    save_marker = (
        not config.sample_event
        and not config.ignore_marker
        and config.max_records is None
    )
    log(
        config,
        f"Processed records: accepted={len(accepted)} duplicates={duplicate_count} raw={fetch_result.raw_count}",
    )
    return ProcessedRun(
        records=accepted,
        staged_hashes=staged_hashes,
        marker=fetch_result.marker,
        save_marker=save_marker,
        raw_count=fetch_result.raw_count,
        duplicate_count=duplicate_count,
    )


def commit_output_result(
    config: Config,
    store: StateStore,
    processed_run: ProcessedRun,
    output_result: OutputResult,
) -> bool:
    failed_indexes = set(output_result.failed_indexes)
    successful_hashes = [
        row
        for index, row in enumerate(processed_run.staged_hashes)
        if index not in failed_indexes
    ]
    save_marker = processed_run.save_marker and output_result.error_count == 0
    store.commit_success(successful_hashes, processed_run.marker, config, save_marker)
    return save_marker


def check_output_destination(config: Config) -> str:
    mode = config.output_mode
    if mode in {"json", "csv"}:
        base_path = require_path(config.output_file, "output file")
        path = output_path_for_run(base_path, config.append_collection_timestamp)
        check_file_destination(path)
        return f"Read/write access verified for {path}"
    elif mode == "webhook":
        return check_http_destination(require_value(config.webhook_url, "webhook URL"), "Webhook")
    elif mode == "sentinel":
        customer_id = require_value(config.sentinel_customer_id, "Microsoft Sentinel customer ID")
        return check_http_destination(SENTINEL_URL.format(customer_id=customer_id), "Microsoft Sentinel")
    elif mode == "tcp":
        host = require_value(config.tcp_host, "TCP host")
        port = require_port(config.tcp_port, "TCP port")
        return check_socket_destination(host, port, "TCP", use_tls=config.tcp_tls)
    elif mode == "syslog":
        host = require_value(config.syslog_host, "Syslog host")
        port = require_port(config.syslog_port, "Syslog port")
        return check_socket_destination(host, port, "Syslog", udp=config.syslog_protocol == "udp")
    return "Terminal output selected"


def check_socket_destination(host: str, port: int, label: str, *, udp: bool = False, use_tls: bool = False) -> str:
    try:
        if udp:
            # Match the IPv4 socket used by the syslog exporter.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.settimeout(UDP_PROBE_TIMEOUT)
                probe.connect((host, port))
                probe.send(b"")
                try:
                    probe.recv(65535)
                except TimeoutError:
                    # Syslog receivers are normally silent. A reported socket error still fails the check.
                    return f"{host}:{port} UDP probe sent. No reply or socket error received"
            return f"{host}:{port} responded to the UDP probe"
        else:
            with socket.create_connection((host, port), timeout=OUTPUT_CONNECT_TIMEOUT) as probe:
                if use_tls:
                    with ssl.create_default_context().wrap_socket(probe, server_hostname=host):
                        pass
    except OSError as exc:
        transport = "UDP" if udp else "TCP"
        raise OutputError(f"{label} port check failed for {host}:{port} ({transport}): {exc}") from exc
    protocol = "TCP with TLS" if use_tls else "TCP"
    return f"{host}:{port} reachable over {protocol}"


def check_http_destination(url: str, label: str) -> str:
    try:
        target = urllib.parse.urlsplit(url)
        host = target.hostname
        port = target.port
    except ValueError as exc:
        raise ConfigurationError(f"{label} output URL has an invalid host or port") from exc
    if not host or target.scheme not in {"http", "https"}:
        raise ConfigurationError(f"{label} output requires an HTTP or HTTPS URL with a host")
    explicit_port = port is not None
    if port is None:
        port = 443 if target.scheme == "https" else 80
    validate_port(port, f"{label} output port")

    url_host = f"[{host}]" if ":" in host else host
    authority = f"{url_host}:{port}"
    proxies = urllib.request.getproxies()
    if not proxies.get(target.scheme) or urllib.request.proxy_bypass(target.netloc):
        return check_socket_destination(host, port, label)

    # The HTTP exporter uses urllib's configured proxies. Probe the same route without posting events.
    origin = authority if explicit_port else url_host
    request = urllib.request.Request(f"{target.scheme}://{origin}/", method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=OUTPUT_CONNECT_TIMEOUT) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code in {407, 502, 503, 504}:
                raise OutputError(f"{label} startup check failed for {authority}: HTTP {exc.code}") from exc
            status = exc.code
    except (OSError, http.client.HTTPException) as exc:
        raise OutputError(f"{label} startup check failed for {authority}: {exc}") from exc
    return f"{authority} responded through the HTTP proxy (HTTP {status})"


def check_file_destination(path: Path) -> None:
    try:
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with os.scandir(path.parent) as entries:
            next(entries, None)
        with NamedTemporaryFile(dir=path.parent, prefix=".collect-events-") as probe:
            probe.write(b"\n")
            probe.flush()
            os.fsync(probe.fileno())
            probe.seek(0)
            probe.read(1)
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise FatalCollectionError(f"Output path is not a regular file: {path}")
        with path.open("r+b") as target:
            target.read(1)
    except OSError as exc:
        raise FatalCollectionError(f"Cannot read and write the output location {path}: {exc}") from exc


def check_cma_api(config: Config, shutdown: Shutdown) -> str:
    payload = CatoApiClient(config, shutdown).post_graphql(None, check_only=True)
    data = payload.get("data")
    feed = data.get("eventsFeed") if isinstance(data, dict) else None
    if not isinstance(feed, dict) or "accounts" not in feed:
        raise CollectEventsError("Unexpected Cato API response to the eventsFeed check")
    extract_raw_records(feed)  # Validate the account status and surface any per-account error.
    return f"eventsFeed query succeeded for account {config.account_id} without requesting records"


def run_startup_checks(config: Config, shutdown: Shutdown, *, report: bool) -> bool:
    def run_check(label: str, check: Callable[[], str]) -> bool:
        shutdown.check()
        try:
            detail = check()
        except (CollectEventsError, OSError, EOFError, http.client.HTTPException, zlib.error) as exc:
            detail = " ".join(str(exc).split())
            if config.api_key:
                detail = detail.replace(config.api_key, "[redacted]")
            if not report:
                if isinstance(exc, CollectEventsError):
                    raise type(exc)(f"{label}: {detail}") from exc
                raise CollectEventsError(f"{label}: {detail}") from exc
            write_console(f"FAIL {label} | {detail}", sys.stdout)
            return False
        if report:
            write_console(f"PASS {label} | {detail}", sys.stdout)
        return True

    output_ok = run_check(f"Output ({config.output_mode})", lambda: check_output_destination(config))
    if config.sample_event:
        if report:
            write_console("SKIP CMA port | Sample mode", sys.stdout)
            write_console("SKIP CMA eventsFeed API | Sample mode", sys.stdout)
        return output_ok

    port_ok = run_check("CMA port", lambda: check_http_destination(config.api_url, "CMA"))
    if not port_ok:
        write_console("SKIP CMA eventsFeed API | CMA port check failed", sys.stdout)
        return False
    if report and (not config.api_key or not config.account_id):
        write_console("SKIP CMA eventsFeed API | Requires a Cato API key and account ID", sys.stdout)
        return output_ok
    api_ok = run_check("CMA eventsFeed API", lambda: check_cma_api(config, shutdown))
    return output_ok and api_ok


def emit_records(config: Config, records: list[dict[str, Any]]) -> OutputResult:
    if config.output_mode == "terminal":
        write_terminal(records)
        return OutputResult(emitted_count=len(records))
    if config.output_mode in {"json", "csv"}:
        file_format = config.file_format or config.output_mode
        base_path = require_path(config.output_file, "output file")
        output_path = output_path_for_run(base_path, config.append_collection_timestamp)
        try:
            if file_format == "json":
                write_json_file(output_path, records, pretty=config.pretty_json)
            else:
                write_csv_file(output_path, records)
            cleanup_output_files(
                base_path,
                output_path,
                max_files=config.max_output_files,
                retention_days=config.output_retention_days,
            )
        except OSError as exc:
            raise FatalCollectionError(f"File output failed for {output_path}: {exc}") from exc
        log(config, f"Disk output path: {output_path}")
        return OutputResult(emitted_count=len(records))
    if config.output_mode == "webhook":
        post_to_webhook(
            require_value(config.webhook_url, "webhook URL"),
            records,
            config.webhook_mode,
            config.webhook_batch_size,
        )
        return OutputResult(emitted_count=len(records))
    if config.output_mode == "sentinel":
        post_to_sentinel(
            require_value(config.sentinel_customer_id, "Microsoft Sentinel customer ID"),
            require_value(config.sentinel_shared_key, "Microsoft Sentinel shared key"),
            records,
            config.sentinel_log_type,
        )
        return OutputResult(emitted_count=len(records))
    if config.output_mode == "tcp":
        send_to_tcp(
            require_value(config.tcp_host, "TCP host"),
            require_port(config.tcp_port, "TCP port"),
            records,
            config.tcp_tls,
        )
        return OutputResult(emitted_count=len(records))
    if config.output_mode == "syslog":
        return send_to_syslog(
            require_value(config.syslog_host, "syslog host"),
            require_port(config.syslog_port, "syslog port"),
            records,
            config.syslog_protocol,
            config.syslog_level,
            config.syslog_facility,
            config.syslog_stop_on_error,
        )
    raise ConfigurationError(f"Unsupported output mode: {config.output_mode}")


def require_path(path: Path | None, name: str) -> Path:
    if path is None:
        raise ConfigurationError(f"Missing required {name}")
    return path


def require_value(value: str | None, name: str) -> str:
    if not value:
        raise ConfigurationError(f"Missing required {name}")
    return value


def require_port(value: int | None, name: str) -> int:
    if value is None:
        raise ConfigurationError(f"Missing required {name}")
    validate_port(value, name)
    return value


def json_line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def filename_timestamp(now: datetime | None = None) -> str:
    timestamp = now or datetime.now(timezone.utc)
    return timestamp.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y%m%dT%H%M%SZ")


def append_timestamp_to_path(path: Path, timestamp: str | None = None) -> Path:
    stamp = timestamp or filename_timestamp()
    if path.suffix:
        return path.with_name(f"{path.stem}_{stamp}{path.suffix}")
    return path.with_name(f"{path.name}_{stamp}")


def output_path_for_run(path: Path, append_collection_timestamp: bool) -> Path:
    if not append_collection_timestamp:
        return path
    return append_timestamp_to_path(path)


def output_file_family(base_path: Path) -> list[Path]:
    parent = base_path.parent
    if not parent.exists():
        return []

    suffix = re.escape(base_path.suffix)
    if base_path.suffix:
        pattern = f"{base_path.stem}*{base_path.suffix}"
        timestamped_name = re.compile(
            rf"^{re.escape(base_path.stem)}_\d{{8}}T\d{{6}}Z{suffix}$"
        )
    else:
        pattern = f"{base_path.name}*"
        timestamped_name = re.compile(
            rf"^{re.escape(base_path.name)}_\d{{8}}T\d{{6}}Z$"
        )

    files: list[Path] = []
    for candidate in parent.glob(pattern):
        if not candidate.is_file():
            continue
        if candidate.name == base_path.name or timestamped_name.match(candidate.name):
            files.append(candidate)
    return files


def same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left.absolute() == right.absolute()


def cleanup_output_files(
    base_path: Path,
    current_path: Path,
    max_files: int | None = None,
    retention_days: int | None = None,
    now: datetime | None = None,
) -> int:
    if max_files is None and retention_days is None:
        return 0

    deleted = 0
    cutoff_timestamp: float | None = None
    if retention_days is not None:
        current_time = now or datetime.now(timezone.utc)
        cutoff_timestamp = (
            current_time.astimezone(timezone.utc) - timedelta(days=retention_days)
        ).timestamp()

    for candidate in output_file_family(base_path):
        if same_path(candidate, current_path):
            continue
        if cutoff_timestamp is not None and candidate.stat().st_mtime < cutoff_timestamp:
            candidate.unlink()
            deleted += 1

    if max_files is None:
        return deleted

    remaining = sorted(
        output_file_family(base_path),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    keep: set[Path] = {path for path in remaining if same_path(path, current_path)}
    for candidate in remaining:
        if candidate in keep:
            continue
        if len(keep) < max_files:
            keep.add(candidate)
            continue
        candidate.unlink()
        deleted += 1

    return deleted


def write_terminal(records: list[dict[str, Any]], stream: Any | None = None) -> None:
    output = stream or sys.stdout
    for record in records:
        write_console(json_line(record), output)
    with CONSOLE_LOCK:
        output.flush()


@contextmanager
def append_output_file(path: Path, *, newline: str | None = None) -> Iterator[TextIO]:
    original = None
    try:
        with path.open("a", encoding="utf-8", newline=newline) as handle:
            original = os.fstat(handle.fileno())
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        if original is not None:
            try:
                with path.open("r+b") as handle:
                    if not os.path.samestat(original, os.fstat(handle.fileno())):
                        raise OSError("the output file was replaced")
                    handle.truncate(original.st_size)
                    os.fsync(handle.fileno())
            except OSError as restore_error:
                raise FatalCollectionError(
                    f"File output failed for {path}: {exc}. Could not restore the previous file size: {restore_error}"
                ) from exc
        raise


def write_json_file(path: Path, records: list[dict[str, Any]], pretty: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with append_output_file(path) as handle:
        for record in records:
            if pretty:
                handle.write(json.dumps(record, ensure_ascii=False, indent=2))
            else:
                handle.write(json_line(record))
            handle.write("\n")


def csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def csv_columns(records: list[dict[str, Any]]) -> list[str]:
    columns: list[str] = []
    seen: set[str] = set()
    for record in records:
        for key in record.keys():
            if key not in seen:
                seen.add(key)
                columns.append(key)
    return columns


def write_csv_file(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not records:
        if not path.exists():
            path.touch()
        return

    existing_header = read_csv_header(path)
    columns = existing_header or csv_columns(records)
    write_header = not existing_header

    with append_output_file(path, newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        for record in records:
            writer.writerow({column: csv_cell(record.get(column)) for column in columns})


def read_csv_header(path: Path) -> list[str] | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return None
    return header or None


def iter_record_batches(
    records: list[dict[str, Any]],
    batch_size: int | None,
) -> Iterator[list[dict[str, Any]]]:
    if batch_size is None:
        yield records
        return
    for start in range(0, len(records), batch_size):
        yield records[start : start + batch_size]


def post_to_webhook(
    url: str,
    records: list[dict[str, Any]],
    mode: str,
    batch_size: int | None = None,
) -> None:
    if not records:
        return
    if mode == "batch-json":
        for batch in iter_record_batches(records, batch_size):
            body = json.dumps(batch, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            send_http_request(request)
        return
    if mode == "batch-ndjson":
        for batch in iter_record_batches(records, batch_size):
            body = ("\n".join(json_line(record) for record in batch) + ("\n" if batch else "")).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/x-ndjson"},
                method="POST",
            )
            send_http_request(request)
        return
    if mode == "per-event":
        for record in records:
            request = urllib.request.Request(
                url,
                data=json_line(record).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            send_http_request(request)
        return
    raise ConfigurationError(f"Unsupported webhook mode: {mode}")


def build_sentinel_signature(
    customer_id: str,
    shared_key: str,
    date: str,
    content_length: int,
) -> str:
    x_headers = "x-ms-date:" + date
    string_to_hash = f"POST\n{content_length}\napplication/json\n{x_headers}\n/api/logs"
    bytes_to_hash = string_to_hash.encode("utf-8")
    try:
        decoded_key = base64.b64decode(shared_key)
    except Exception as exc:
        raise ConfigurationError("Microsoft Sentinel shared key must be valid base64") from exc
    encoded_hash = base64.b64encode(
        hmac.new(decoded_key, bytes_to_hash, digestmod=hashlib.sha256).digest()
    ).decode()
    return f"SharedKey {customer_id}:{encoded_hash}"


def sentinel_headers(
    customer_id: str,
    shared_key: str,
    body: bytes,
    log_type: str,
    rfc1123date: str | None = None,
) -> dict[str, str]:
    date = rfc1123date or datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return {
        "content-type": "application/json",
        "Authorization": build_sentinel_signature(customer_id, shared_key, date, len(body)),
        "Log-Type": log_type,
        "Time-generated-field": "event_timestamp",
        "x-ms-date": date,
    }


def post_to_sentinel(
    customer_id: str,
    shared_key: str,
    records: list[dict[str, Any]],
    log_type: str = DEFAULT_SENTINEL_LOG_TYPE,
) -> None:
    if not records:
        return
    body = json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        url=SENTINEL_URL.format(customer_id=customer_id),
        data=body,
        headers=sentinel_headers(customer_id, shared_key, body, log_type),
        method="POST",
    )
    send_http_request(request)


def send_http_request(request: urllib.request.Request) -> None:
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status < 200 or response.status > 299:
                raise OutputError(f"HTTP output returned status {response.status}")
    except urllib.error.HTTPError as exc:
        raise OutputError(f"HTTP output returned status {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OutputError(f"HTTP output failed: {exc}") from exc


def send_to_tcp(host: str, port: int, records: list[dict[str, Any]], use_tls: bool) -> None:
    if not records:
        return
    sock = socket.create_connection((host, port), timeout=30)
    if use_tls:
        context = ssl.create_default_context()
        sock = context.wrap_socket(sock, server_hostname=host)
    try:
        for record in records:
            sock.sendall((json_line(record) + "\n").encode("utf-8"))
    except OSError as exc:
        raise OutputError(f"TCP output failed: {exc}") from exc
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        sock.close()


def syslog_priority(severity: int, facility: int = DEFAULT_SYSLOG_FACILITY) -> int:
    if facility < 0 or facility > 23:
        raise ConfigurationError("Syslog facility must be between 0 and 23")
    if severity < 0 or severity > 7:
        raise ConfigurationError("Syslog severity level must be between 0 and 7")
    return facility * 8 + severity


def syslog_message(
    record: dict[str, Any],
    hostname: str | None = None,
    severity: int = DEFAULT_SYSLOG_LEVEL,
    facility: int = DEFAULT_SYSLOG_FACILITY,
) -> str:
    host = hostname or socket.gethostname()
    timestamp = datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"<{syslog_priority(severity, facility)}>1 {timestamp} {host} CollectEvents - - - {json_line(record)}"


def send_to_syslog(
    host: str,
    port: int,
    records: list[dict[str, Any]],
    protocol: str,
    severity: int = DEFAULT_SYSLOG_LEVEL,
    facility: int = DEFAULT_SYSLOG_FACILITY,
    stop_on_error: bool = False,
) -> OutputResult:
    if not records:
        return OutputResult(emitted_count=0)

    emitted_count = 0
    failed_indexes: list[int] = []

    if protocol == "udp":
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for index, record in enumerate(records):
                try:
                    send_syslog_event(sock, (host, port), record, protocol, severity, facility)
                    emitted_count += 1
                except OutputError:
                    if stop_on_error:
                        raise
                    failed_indexes.append(index)
        return OutputResult(
            emitted_count=emitted_count,
            error_count=len(failed_indexes),
            failed_indexes=tuple(failed_indexes),
        )
    if protocol == "tcp":
        try:
            with socket.create_connection((host, port), timeout=30) as sock:
                for record in records:
                    send_syslog_event(sock, (host, port), record, protocol, severity, facility)
                sock.shutdown(socket.SHUT_WR)
        except (OSError, OutputError) as exc:
            raise OutputError(f"TCP syslog delivery to {host}:{port} failed: {exc}") from exc
        return OutputResult(emitted_count=len(records))
    raise ConfigurationError(f"Unsupported syslog protocol: {protocol}")


def send_syslog_event(
    sock: socket.socket,
    destination: tuple[str, int],
    record: dict[str, Any],
    protocol: str,
    severity: int = DEFAULT_SYSLOG_LEVEL,
    facility: int = DEFAULT_SYSLOG_FACILITY,
) -> None:
    message = syslog_message(record, severity=severity, facility=facility).encode("utf-8")
    try:
        if protocol == "udp":
            sock.sendto(message, destination)
            return
        if protocol == "tcp":
            sock.sendall(message + b"\n")
            return
    except OSError as exc:
        if protocol == "udp" and is_datagram_too_large(exc):
            raise OutputError(
                "Syslog UDP message is too large for one datagram "
                f"({len(message)} bytes). Use --syslog-protocol tcp or reduce the event payload."
            ) from exc
        raise OutputError(f"Syslog output failed: {exc}") from exc
    raise ConfigurationError(f"Unsupported syslog protocol: {protocol}")


def is_datagram_too_large(exc: OSError) -> bool:
    return exc.errno == errno.EMSGSIZE or getattr(exc, "winerror", None) == 10040


class StopRequested(Exception):
    def __init__(self, signum: int):
        self.signum = signum


class Shutdown:
    def __init__(self) -> None:
        self.signum: int | None = None
        self._wake_reader, self._wake_writer = socket.socketpair()
        self._wake_writer.setblocking(False)

    def close(self) -> None:
        with self._wake_reader, self._wake_writer:
            pass

    def request(self, signum: int) -> None:
        if self.signum is not None:
            return
        self.signum = signum
        # Wake the wait without taking a lock or raising from the signal handler.
        self._wake_writer.send(b"\0")

    def check(self) -> None:
        if self.signum is not None:
            raise StopRequested(self.signum)

    def wait(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            # Windows console signals may be dispatched by Python only after select returns.
            timeout = min(remaining, 0.25) if os.name == "nt" else remaining
            select.select([self._wake_reader], [], [], timeout)


@contextmanager
def shutdown_listeners(shutdown: Shutdown) -> Iterator[None]:
    previous = {}

    def handle_signal(signum: int, _frame: object) -> None:
        shutdown.request(signum)

    try:
        if current_thread() is main_thread():
            signals = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGBREAK"):
                signals.append(signal.SIGBREAK)
            for signum in signals:
                previous[signum] = signal.signal(signum, handle_signal)
        listener = windows_session_listener(shutdown) if os.name == "nt" else nullcontext()
        with listener:
            yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def windows_session_listener(shutdown: Shutdown) -> Iterator[None]:
    """Listen for Windows desktop shutdown on a hidden top-level window."""
    import ctypes
    from ctypes import wintypes as win

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    result_type = ctypes.c_ssize_t
    window_proc = ctypes.WINFUNCTYPE(result_type, win.HWND, win.UINT, win.WPARAM, win.LPARAM)
    console_proc = ctypes.WINFUNCTYPE(win.BOOL, win.DWORD)
    wm_destroy, wm_close, wm_queryendsession, wm_endsession = 2, 0x10, 0x11, 0x16
    console_close_events = {2, 5, 6}  # Console close, logoff, and shutdown.
    ready = Event()
    finished = Event()
    windows: list[int] = []

    class WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", win.UINT), ("lpfnWndProc", window_proc),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", win.HINSTANCE), ("hIcon", win.HICON),
            ("hCursor", win.HANDLE), ("hbrBackground", win.HBRUSH),
            ("lpszMenuName", win.LPCWSTR), ("lpszClassName", win.LPCWSTR),
        ]

    user32.DefWindowProcW.argtypes = (win.HWND, win.UINT, win.WPARAM, win.LPARAM)
    user32.DefWindowProcW.restype = result_type
    user32.RegisterClassW.argtypes = (ctypes.POINTER(WindowClass),)
    user32.RegisterClassW.restype = win.ATOM
    user32.UnregisterClassW.argtypes = (win.LPCWSTR, win.HINSTANCE)
    user32.PostMessageW.argtypes = (win.HWND, win.UINT, win.WPARAM, win.LPARAM)
    user32.CreateWindowExW.argtypes = (
        win.DWORD, win.LPCWSTR, win.LPCWSTR, win.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        win.HWND, win.HMENU, win.HINSTANCE, win.LPVOID,
    )
    user32.CreateWindowExW.restype = win.HWND
    user32.GetMessageW.argtypes = (ctypes.POINTER(win.MSG), win.HWND, win.UINT, win.UINT)
    user32.TranslateMessage.argtypes = (ctypes.POINTER(win.MSG),)
    user32.DispatchMessageW.argtypes = (ctypes.POINTER(win.MSG),)
    user32.DispatchMessageW.restype = result_type
    kernel32.SetConsoleCtrlHandler.argtypes = (console_proc, win.BOOL)
    kernel32.SetConsoleCtrlHandler.restype = win.BOOL

    @console_proc
    def handle_console(event):
        if event not in console_close_events:
            return False
        shutdown.request(signal.SIGTERM)
        finished.wait()
        return True

    @window_proc
    def handle_message(hwnd, message, wparam, lparam):
        if message == wm_queryendsession:
            return 1
        if message == wm_endsession and wparam:
            shutdown.request(signal.SIGTERM)
            finished.wait()
            return 0
        if message == wm_destroy:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def listen() -> None:
        window_class = WindowClass(
            lpfnWndProc=handle_message, lpszClassName=f"CatoCollectEventsShutdown-{os.getpid()}",
        )
        registered = user32.RegisterClassW(ctypes.byref(window_class))
        try:
            hwnd = None
            if registered:
                hwnd = user32.CreateWindowExW(
                    0, window_class.lpszClassName, "", 0, 0, 0, 0, 0, None, None, None, None,
                )
            if hwnd:
                windows.append(hwnd)
            ready.set()
            if hwnd:
                message = win.MSG()
                while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(message))
                    user32.DispatchMessageW(ctypes.byref(message))
        finally:
            ready.set()
            if registered:
                user32.UnregisterClassW(window_class.lpszClassName, None)

    listener = Thread(target=listen, name="collect-events-shutdown", daemon=True)
    listener.start()
    console_registered = kernel32.SetConsoleCtrlHandler(handle_console, True)
    try:
        ready.wait()
        if not windows and not console_registered:
            print("Could not register Windows shutdown notifications. Ctrl+C remains available.", file=sys.stderr)
        yield
    finally:
        finished.set()
        if windows:
            user32.PostMessageW(windows[0], wm_close, 0, 0)
        listener.join()
        if console_registered:
            kernel32.SetConsoleCtrlHandler(handle_console, False)


def start_marker_for_run(config: Config, store: StateStore) -> str | None:
    if config.ignore_marker:
        return None
    if config.explicit_marker is not None:
        return config.explicit_marker
    return store.load_marker(config)


def process_batch(config: Config, store: StateStore, fetch_result: FetchResult) -> bool:
    if config.deduplication and not config.skip_db_maintenance:
        deleted = store.maintain(config.hash_retention_days)
        log(
            config,
            f"Database maintenance removed {deleted} hashes older than {config.hash_retention_days} days",
        )
    processed_run = build_processed_run(config, store, fetch_result)
    output_result = (
        emit_records(config, processed_run.records) if fetch_result.raw_count else OutputResult(emitted_count=0)
    )
    save_marker = commit_output_result(config, store, processed_run, output_result)
    write_console(
        "Completed run: raw={} emitted={} duplicates={} output_errors={} marker_saved={}".format(
            processed_run.raw_count,
            output_result.emitted_count,
            processed_run.duplicate_count,
            output_result.error_count,
            "yes" if save_marker and processed_run.marker else "no",
        ),
        sys.stderr if config.output_mode == "terminal" else sys.stdout,
    )
    return output_result.error_count == 0


def wait_after_error(config: Config, shutdown: Shutdown, error: BaseException) -> None:
    shutdown.check()
    write_console(f"ERROR: {error}", sys.stderr)
    write_console(f"Retrying in {config.error_retry} seconds.", sys.stderr)
    shutdown.wait(config.error_retry)


def run_continuously(
    config: Config, store: StateStore, marker: str | None, interval: int, shutdown: Shutdown,
) -> None:
    batch: FetchResult | None = None
    has_polled = False
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="collect-events-export") as exporter:
        while True:
            try:
                shutdown.check()
                if batch is None:
                    if has_polled and config.output_mode == "syslog" and config.syslog_protocol == "tcp":
                        check_output_destination(config)
                    has_polled = True
                    batch = fetch_raw_records(config, marker, shutdown)
                next_marker = batch.marker or marker
                # A record limit can cut through a page, so keep the previous marker in that case.
                if config.max_records is not None and batch.raw_count >= config.max_records:
                    next_marker = marker
                shutdown.check()
                delivery = exporter.submit(process_batch, config, store, batch)
                can_prefetch = batch.page_limit_reached
                batch = None
                prefetch_error: CollectEventsError | OSError | None = None

                if can_prefetch:
                    try:
                        batch = fetch_raw_records(config, next_marker, shutdown, pending_delivery=delivery)
                    except (ConfigurationError, FatalCollectionError):
                        raise
                    except (CollectEventsError, OSError) as exc:
                        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                            raise
                        prefetch_error = exc

                # A prefetched batch can only be exported once the preceding batch commits.
                if not delivery.result():
                    raise OutputError("Output delivery was incomplete")
                marker = next_marker
                if prefetch_error is not None:
                    raise prefetch_error
            except (ConfigurationError, FatalCollectionError):
                raise
            except (CollectEventsError, OSError) as exc:
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    raise
                batch = None
                wait_after_error(config, shutdown, exc)
                continue

            if batch is None:
                log(config, f"Waiting {interval} seconds before the next collection cycle")
                shutdown.wait(interval)


def main(argv: list[str] | None = None) -> int:
    write_console(DISCLAIMER, sys.stderr)
    load_env_file()
    try:
        parser = build_parser()
        cli_args = sys.argv[1:] if argv is None else argv
        args = parser.parse_args(cli_args)
        if env_bool("COLLECT_EVENTS_HELP"):
            parser.print_help()
            return 0
        if env_bool("COLLECT_EVENTS_VERSION"):
            write_console(f"{parser.prog} {__version__}", sys.stdout)
            return 0
        try:
            config = config_from_args(args)
        except ConfigurationError as exc:
            if args.run_checks:
                write_console(f"FAIL Configuration | {exc}", sys.stdout)
                return 2
            if not cli_args:
                parser.print_help()
            raise
        with closing(Shutdown()) as shutdown, shutdown_listeners(shutdown):
            if args.run_checks:
                passed = run_startup_checks(config, shutdown, report=True)
                shutdown.check()
                return 0 if passed else 1
            while True:
                try:
                    run_startup_checks(config, shutdown, report=False)
                    break
                except RetryableCollectionError as exc:
                    if config.continuous_interval is None:
                        raise
                    wait_after_error(config, shutdown, exc)
            store = StateStore(config.state_db)
            with RunLock(config.lock_file, config.force_unlock):
                shutdown.check()
                if config.state_db_reset:
                    store.reset()
                    log(config, f"State database reset: {config.state_db}")
                elif args.state_db is None and config.collection_instance == 0 and not config.sample_event:
                    store.migrate_legacy(config)
                store.initialize(deduplication=config.deduplication)
                marker = start_marker_for_run(config, store)
                if config.continuous_interval is None:
                    batch = fetch_raw_records(config, marker, shutdown)
                    shutdown.check()
                    process_batch(config, store, batch)
                else:
                    run_continuously(config, store, marker, config.continuous_interval, shutdown)
        shutdown.check()
        return 0
    except ConfigurationError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except (CollectEventsError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except StopRequested as exc:
        print("Collection stopped.", file=sys.stderr)
        return 0 if exc.signum == signal.SIGTERM else 128 + exc.signum
    except KeyboardInterrupt:
        print("Collection stopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
