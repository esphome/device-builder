"""
Static configuration for the firmware controller.

Error-pattern regexes used to flag failures even when the
subprocess exit code is 0, history-retention pool sizes, and the
queue/cleanup tunables. Pure data — no I/O, no controller state.
Imported unchanged into ``controller.py``; tests reach for
individual constants from this module directly.

Terminal job state / event sets — needed by both the firmware
controller and external callers like ``api/legacy.py`` — live in
``models/firmware.py`` next to ``JobStatus`` (exported as
``TERMINAL_JOB_STATUSES`` / ``TERMINAL_JOB_EVENTS``) so consumers
across both layers can import them through the same public
interface.
"""

from __future__ import annotations

import re

from esphome.const import __version__ as _installed_esphome_version

from ...helpers.ansi import ANSI_CSI_RE
from ...helpers.version_compat import release_line_at_least
from ...models import JobType

# Metadata key under which the firmware queue persists itself in
# ``.device-builder.json``.
_JOBS_KEY = "_firmware_jobs"

# Upload-lane worker count — how many normal network flashes run at
# once. Each flash is a full esphome subprocess tree; the cap bounds
# their combined memory on small hosts. esphome 2026.8.0 lazy-loads
# codegen and config validation out of the upload subprocess
# (esphome/esphome#17684), defers the voluptuous, bundle and stdlib
# imports off the upload fast path (esphome/esphome#18093,
# esphome/esphome#18105), stores the validated-config cache as JSON so
# a cache-hit upload never loads pyyaml (esphome/esphome#18106, ~28 MiB
# peak per flash measured after both), and lazily resolves the
# stacktrace decoder out of log sessions (esphome/esphome#18048),
# handing back ~10 MiB of host budget per open esp32 log stream, so
# that release line and later earn five more slots. The gate trusts
# every 2026.8 build to carry these changes; a dev/beta snapshot from
# before they merged briefly overclaims. OpenThread
# flashes don't count against the cap — they serialize on their own
# single-slot lane — so peak concurrency is this plus one thread flash.
_UPLOAD_SLOTS = 4
_UPLOAD_SLOTS_LEAN_SUBPROCESS = 9
_LEAN_UPLOAD_RELEASE = (2026, 8)


def max_concurrent_uploads(esphome_version: str) -> int:
    """Upload-lane slot count for *esphome_version*: 9 on 2026.8+, else 4."""
    if release_line_at_least(esphome_version, _LEAN_UPLOAD_RELEASE):
        return _UPLOAD_SLOTS_LEAN_SUBPROCESS
    return _UPLOAD_SLOTS


MAX_CONCURRENT_UPLOADS = max_concurrent_uploads(_installed_esphome_version)

# Output patterns that indicate failure even when the subprocess
# exit code is 0. Bare ``No module named`` is intentionally absent:
# PlatformIO's ``[nanopb]`` extra-script emits it harmlessly (#918);
# real tracebacks still match via ``ModuleNotFoundError``.
_ERROR_PATTERNS = [
    "ModuleNotFoundError",
    "ImportError",
    "FileNotFoundError",
    "command not found",
]

# CPython's ModuleNotFoundError prints the module name single-quoted.
# Matching the quoted form (rather than two loose substrings) avoids
# false-positive sibling matches like ``'esphome_dashboard'`` and
# ``'esphome_runtime'`` that share the prefix.
_NO_ESPHOME_MODULE_MARKER = "No module named 'esphome'"

# Progress markers we actually want to surface as job.progress. The
# original wide-open ``\d{1,3}%`` regex matched anything carrying a
# percent sign — including PlatformIO's startup "Unpacking [###] 100%"
# package-extract bar and the post-compile "RAM: 19.3%" / "Flash:
# 80.0%" memory-usage report. Both pinned the bar to non-monotonic
# garbage long before the build's actual progress signal arrived.
# Tightened to a whitelist of three known-real progress shapes:
#
#   * PlatformIO Arduino compile:    ``[ 17%] Compiling foo.cpp.o``
#     The percentage MUST start the line and live inside square
#     brackets so PIO's ESP-IDF builds (which don't emit a per-file
#     percent at all — their ninja ``[N/M]`` counter is handled
#     separately by ``_NINJA_PROGRESS_PATTERN``) and the
#     package-extract bar (no ``[NN%]`` shape) never trip it.
#   * esptool serial flash (legacy):  ``Writing at 0x10000... (45 %)``
#     We match a bare parenthesized percentage anywhere in the line:
#     ``(\s*\d{1,3}\s*%\s*\)``. In practice that is enough for the
#     older esptool output shape, and no other expected PIO/ESPHome
#     output uses parens around a bare percentage.
#   * esptool serial flash (current): ``Writing at 0x10000 [bar]  84.8% NNN/NNN bytes...``
#     Newer esptool releases dropped the parens and added an ASCII
#     progress bar plus a decimal percentage. Pinned to the
#     ``Writing at`` prefix so the wider ``\d{1,3}(?:\.\d+)?%``
#     match doesn't fire on memory-usage / unpacking / stray-percent
#     lines elsewhere in the build output. The runner sets
#     ``FORCE_COLOR=1`` / ``CLICOLOR_FORCE=1`` so esptool emits ANSI
#     escape sequences (e.g. ``\x1b[2K`` clear-line) that prefix the
#     output — DO NOT anchor with ``^\s*`` here, those escapes
#     aren't whitespace and the anchor would silently fail in
#     production while passing in plain-text tests. Capture the
#     integer part and discard the decimal — the dashboard's
#     progress bar is a single coarse 0-100 indicator.
#   * ESPHome OTA upload:            ``Uploading: [====] 100% Done...``
#     Anchored to the ``Uploading:`` prefix.
# Force ANSI colour through even when stdout isn't a TTY. The local
# subprocess path and the source-routed remote runner's local upload
# step share this — both spawn an ``esphome`` subprocess whose
# output the dashboard pipes verbatim to the firmware-tasks UI, so a
# divergence between the two would produce visually-different streams
# for jobs subscribers can't tell apart by source. Pulling the dict
# into a shared constant pins the parity at one source-of-truth.
#
# * ``PLATFORMIO_FORCE_ANSI`` covers PlatformIO's own output.
# * ``FORCE_COLOR`` / ``CLICOLOR_FORCE`` cover everything that uses
#   click (esphome itself, esptool, etc.).
# * ``PYTHONUNBUFFERED`` keeps Python subprocesses flushing progress
#   lines (especially ``\r``-terminated ones) instead of buffering
#   them until a ``\n`` arrives.
# * ``PYTHONUTF8`` / ``PYTHONIOENCODING`` force every Python in the
#   build tree (esphome, idf.py, the IDF penv tools) onto UTF-8 for
#   stdio and locale-default codecs. Without them a layer of the
#   Windows toolchain decodes esp_idf_size's UTF-8 box-drawing table
#   with the OEM codepage and the job log shows ``Γöé`` mojibake;
#   POSIX defaults to UTF-8 already, so there this only pins parity.
ESPHOME_SUBPROCESS_ENV: dict[str, str] = {
    "PLATFORMIO_FORCE_ANSI": "true",
    "FORCE_COLOR": "1",
    "CLICOLOR_FORCE": "1",
    "PYTHONUNBUFFERED": "1",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
}


_PROGRESS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*\[\s*(\d{1,3})\s*%\s*\]"),
    re.compile(r"\(\s*(\d{1,3})\s*%\s*\)"),
    re.compile(r"Writing at\b.*?(\d{1,3})(?:\.\d+)?\s*%"),
    re.compile(r"^\s*Uploading:.*?\b(\d{1,3})\s*%"),
)

# ESP-IDF / ninja per-target counter: ``[907/1424] Building C object …``.
# Kept out of ``_PROGRESS_PATTERNS`` because it carries no percentage —
# ``_ninja_progress`` derives one from the two capture groups. Anchored
# to the line start and to ninja's literal space after the ``]`` so
# mid-line ``[N/M]`` text and bare bracketed fragments never trip it;
# the start anchor tolerates ANSI CSI prefixes (``\x1b[2K`` etc.) —
# same production concern as the ``Writing at`` pattern above. The
# ``_NINJA_MIN_TOTAL`` floor drops tiny sub-steps (``[1/2] Re-running
# CMake...``); ExternalProject sub-builds of any size are kept off the
# gauge by ``_ninja_progress``'s largest-total gate.
_NINJA_MIN_TOTAL = 100
_NINJA_PROGRESS_PATTERN: re.Pattern[str] = re.compile(
    rf"^(?:{ANSI_CSI_RE.pattern})*\s*\[\s*(\d+)\s*/\s*(\d+)\s*\] "
)

# This compile-phase grammar is the authoritative copy: it stamps
# ``compile_started_at`` / ``compile_ended_at`` on the persisted job. The
# frontend mirrors these markers in ``src/util/compile-phase.ts`` only to drive
# the live per-second timer before the stamped fields land over the stream —
# keep the two in sync (word markers, bracket-percent, ninja counter, end
# banner); the frontend's ``stripAnsi`` also handles the literal ``\\033`` spelling.

# Compile-phase word markers for stamping ``compile_started_at``. ``Compiling
# <path>`` is emitted by PlatformIO for every framework (esp32-arduino, esp8266,
# libretiny, esp-idf-via-pio); ``Reading CMake configuration`` opens an esp-idf
# build (the real start, after the download); the rest cover a cached build that
# jumps straight to linking. None appear in the download phase, whose lines
# start with ``Tool Manager:`` / ``Library Manager:`` / ``Unpacking`` /
# ``Installing``.
_COMPILE_PHASE_WORD_PATTERN: re.Pattern[str] = re.compile(
    r"^\s*(?:Compiling |Archiving |Linking |Indexing |Generating |Building in "
    r"|Reading CMake configuration)"
)

# The arduino per-file gauge ``[ 17%] Compiling …`` — percent *inside* the
# brackets. Kept distinct from the download ``Unpacking [----] 0%`` bar (percent
# *outside* the brackets) and from esptool ``(45 %)`` / OTA ``Uploading … 45%``,
# none of which mean "compiling". So a stray percentage during the download
# never starts the clock — only these three compile-specific shapes do (the
# ninja ``[N/M]`` counter below is the third).
_COMPILE_BRACKET_PERCENT: re.Pattern[str] = re.compile(r"^\s*\[\s*\d{1,3}\s*%\s*\]")

# PlatformIO closes each environment with ``===== [SUCCESS] Took N seconds =====``
# (or ``[FAILED]``); marks ``compile_ended_at`` so an install's flash phase,
# which streams after, isn't counted. esp-idf's native (non-pio) build prints
# no banner — there esphome's own ``Successfully compiled program`` INFO line
# (emitted right after ninja returns) closes the span, and ninja's
# ``ninja: build stopped: subcommand failed.`` closes a failed build.
_COMPILE_END_PATTERN: re.Pattern[str] = re.compile(
    r"\[(?:SUCCESS|FAILED)\] Took |Successfully compiled program|ninja: build stopped"
)

# History retention.
#   - "Primary" = COMPILE / UPLOAD / INSTALL: dedup'd to the most
#     recent terminal job per device, then capped globally. The dedup
#     already bounds the pool to the distinct-device count, and a
#     terminal job's output lives in a sidecar (RAM/metadata hold only
#     a small record), so the cap is a high safety ceiling for large
#     fleets, not the normal limiter — it must clear a full batch.
#   - "Aux" = CLEAN / RESET_BUILD_ENV / PRUNE_BUILD_ENV: kept in a separate small pool
#     so they don't crowd out the device history.
#   - "Ephemeral" = ANALYZE_MEMORY: never written to the jobs file,
#     dropped from RAM once terminal.
# Active (queued/running) jobs are exempt from the pools.
_MAX_PRIMARY_TERMINAL_JOBS = 500
_MAX_AUX_TERMINAL_JOBS = 5
_PRIMARY_JOB_TYPES: frozenset[JobType] = frozenset(
    {JobType.COMPILE, JobType.UPLOAD, JobType.INSTALL}
)
_EPHEMERAL_JOB_TYPES: frozenset[JobType] = frozenset({JobType.ANALYZE_MEMORY})

# Job types a ``REMOTE_PENDING`` source holds in the remote dispatch pool.
_REMOTE_POOL_JOB_TYPES: frozenset[JobType] = frozenset({JobType.COMPILE, JobType.ANALYZE_MEMORY})

# Job types eligible for ``--mdns/--dns-address-cache`` forwarding.
_OTA_ADDRESS_CACHE_JOB_TYPES: frozenset[JobType] = frozenset(
    {JobType.UPLOAD, JobType.INSTALL, JobType.RENAME}
)

# Per-job output cap for retained terminal jobs. Compile output for a
# successful build runs ~3-10k lines; the head is mostly toolchain
# noise that's rarely useful once the build finished. Trim
# aggressively once the job lands in a terminal state.
_MAX_OUTPUT_LINES_RETAINED = 2000
# Soft cap on ``job.output`` while a job is *still running*. The
# post-completion trim only fires in the ``finally`` block, so a
# misbehaving build that streams gigabytes of stderr (e.g. an
# external_components fetch in a tight retry loop, an esptool stuck
# on a chatty error) used to grow ``job.output`` without bound and
# OOM the dashboard process before the subprocess ever exited. The
# cap is double the post-completion retention floor so a user
# tailing a live build sees roughly twice the kept window during
# the run before old lines start aging off — generous enough for a
# typical tail-along, tight enough to bound memory at a few MB even
# under adversarial output.
#
# Hysteresis: when the buffer crosses the upper cap we trim down to
# ``_INFLIGHT_TRIM_KEEP`` (the post-completion retention floor),
# leaving a ``cap - keep`` line gap before the next trim fires.
# Trimming exactly to the cap would re-trim on every subsequent
# appended line — each trim is an O(cap) list slice, so at 1M
# lines/sec of adversarial output that becomes billions of element
# copies per second and the runner stalls in the slice instead of
# OOMing. The gap also keeps the user-visible buffer stable for
# ``cap - keep`` lines at a time so a tail viewer doesn't see
# rapid-fire "..." trim notices on every line. Choosing
# ``keep == _MAX_OUTPUT_LINES_RETAINED`` makes the post-completion
# trim a no-op for builds that already triggered the in-flight
# trim — never a second round of context loss.
_INFLIGHT_TRIM_KEEP = _MAX_OUTPUT_LINES_RETAINED
# The in-flight trim fires at this multiple of the keep.
_INFLIGHT_HYSTERESIS = 2
# Per-type in-flight keep. analyze-memory's symbol lists run past the
# general window and the job is dropped once terminal, so the whole run
# stays in flight for a mid-way follower.
_INFLIGHT_KEEP_BY_TYPE: dict[JobType, int] = {JobType.ANALYZE_MEMORY: 20_000}
# The default in-flight cap (job types outside ``_INFLIGHT_KEEP_BY_TYPE``).
_MAX_OUTPUT_LINES_INFLIGHT = _INFLIGHT_TRIM_KEEP * _INFLIGHT_HYSTERESIS


_OUTPUT_TRIM_NOTICE_PREFIX = "... [output trimmed:"

# Error stamped on a dependent (an install's UPLOAD) when its prerequisite
# COMPILE didn't complete successfully — set at release time (cascade-cancel)
# and at restore time (prerequisite pruned/gone). Shared so the two sites
# stay in lockstep.
_PREREQUISITE_FAILED_ERROR = "prerequisite job did not complete successfully"

# Error stamped on a held OTA UPLOAD cancelled because its device went
# OFFLINE during the compile; the install is armed as a queued update
# for the wake dispatch instead of flashing a dead address.
_TARGET_OFFLINE_DEFERRED_ERROR = "device is offline; update queued for when it reconnects"
