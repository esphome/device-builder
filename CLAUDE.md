# Notes for Claude

A short orientation file for an LLM working in this repo. Skim before
making changes; keep edits consistent with what's described here. Read
[README.md](README.md) for the user-facing intro and
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the deep dive.

## What this project is

Backend for the new ESPHome Device Builder dashboard — a WebSocket API
server that replaces the legacy `esphome dashboard`. Single multiplexed
`/ws` endpoint, persistent firmware-job queue, mDNS + ping device
discovery, schema-driven component catalog, curated board catalog.
Frontend is a separate repo (`esphome/device-builder-frontend`) and
ships prebuilt inside our wheel.

**Issues filed here are often frontend bugs.** Users file every
dashboard bug against this backend repo, but the Visual Editor,
component-catalog rendering, and YAML-form UI all live in the
`esphome/device-builder-frontend` SPA. When triaging, check whether the
symptom is UI / editor behaviour before assuming a backend fix, and
trace both sides: the backend can parse and emit correctly while the
frontend's rendering or value-sync drops the data. A frontend fix is a
PR against `esphome/device-builder-frontend` (base `main`) that links
`fixes <this repo's issue URL>` cross-repo. Example: issue #1005 (dotted
`logger.logs` map keys lost in the Visual Editor) was a frontend
`data-field-key` round-trip bug, not a backend one.

Base functions are in late beta; remote / offload functions are in early
beta. Expect undocumented breaking changes until stable. Targeted to
land as an opt-in preview toggle in the official ESPHome container and
Home Assistant add-on.

## Code style

- **Docstrings: terse, default to single-line.** A docstring is the
  function's *contract*, not its narrative. Almost every docstring
  should be one line — `"""Summary."""`. Multi-line is the exception,
  justified only by genuinely non-obvious caller-visible behaviour the
  signature and parameter names don't convey. When multi-line is needed,
  put content on the line after `"""`:

  ```python
  def merge_component_yaml(...) -> str:
      """
      Render *component* and merge it into *existing* YAML.

      Platform-style components append under the existing ``<domain>:``.
      """
  ```

  Default target for new code: three lines between the `"""` markers.
  Longer is acceptable when the contract genuinely needs it (non-obvious
  priority orders, security-relevant fallbacks, an empirical anchor like
  an issue number proving a value matters, load-bearing ordering).

  **Never put in docstrings or comments:** rationale / motivation /
  "why we used to do X" (that's the PR/commit); issue-number cross-refs
  ("closes #N"); prose restatement of the function body; test docstrings
  retelling the production story (name what the test pins, in one
  sentence); "same shape as X / mirrors Y" framing.

  **The most-repeated review nit in this repo** is a fresh docstring
  that states the contract and then keeps going: a second sentence or
  paragraph of why the code exists, what breaks without it, or which
  CI job catches the regression. Write the one-line contract and stop;
  the justification goes in the PR body. Before committing, reread
  every new docstring and delete everything after the contract.

- **Comments**: same bar. Default to none. Add one only when the *why*
  is non-obvious: a hidden constraint, subtle invariant, bug workaround,
  surprising behaviour. **Don't remove existing comments** unless the
  code they describe is gone.

- **Don't pad commits, docstrings, or comments with cross-references**
  to old codepaths or issue numbers unless a future reader needs the
  link.

- **Method order**: public API at the top, private helpers
  (`_underscore_prefixed`) at the bottom. Same for module-level
  functions in scripts.

- **Line length**: 100 (ruff). `target-version = "py312"`.

- **Imports**: ruff/isort sorted. `from __future__ import annotations`
  at the top of every module.

- **File size: 800-line soft cap.** When a Python module reaches ~800
  lines, plan a split before adding more. The cap exists because large
  modules degrade LLM context budget, slow human review, and accumulate
  invisible cross-concern coupling.

  The split pattern: replace `controllers/X.py` with a `controllers/X/`
  package containing `controller.py` (main class + public API) plus
  per-concern submodules (`controllers/X/foo.py`). `__init__.py`
  re-exports the controller class so existing
  `from .controllers.X import XController` callers keep working. See
  `controllers/devices/`, `controllers/firmware/`,
  `controllers/remote_build/` for the canonical shape.

  **State dataclass convention.** Group mutable *domain* state —
  anything a sibling module reads or writes — into a typed `XxxState`
  dataclass in `controllers/X/_state.py`; the controller owns
  `self.state: XxxState`; siblings reach through `controller.state.X`.
  Canonical: `OffloaderState`, `DevicesState`, `ReceiverState`.
  Controller-internal handles no sibling touches (`_unsub_job_completed`,
  `_pairings_store`, base infra like `_db` / `_listeners` / `_tasks`)
  stay on the controller even when reassigned across `start()` /
  `stop()`. The cut is cross-module data, not reassignment. Design with
  `XxxState` from PR 1 of a split — adding it later forces a cleanup arc
  (#795, #797). When `start()` / `stop()` repopulates a `state.X`
  dict/set something captured a bound method of (`.add`, `.__contains__`),
  use in-place `.clear()` + `.update(...)` rather than reassignment, or
  the captured method points at the original empty container forever
  (the `DevicesController.state.ignored_devices` loader hit this; #797
  added the regression test).

  Existing over-800 modules (worst was 5176 lines) are grandfathered.
  The split rule is scoped to invasive changes:

  * **Small bugfix for a patch release**: ship the fix, skip the split.
    The cap is soft; readability isn't worth a delayed patch.
  * **Invasive change** (new feature, significant refactor, structural
    touch): **split first** as a behavior-free refactor PR, then layer
    the change on top in a follow-up PR — each reviewable as one concern.

  A drive-by split inside an unrelated bugfix is scope creep.
  Opportunistic refactor PRs targeting the largest offenders are welcome
  as their own PRs. A PR touching a module *already over* 800 lines
  should not make it worse. New top-level modules start under the cap.

  **Exception: pytest conftests.** Conftest is the single import surface
  for shared fixtures/factories; it's intentionally a grab-bag, edits
  touch one fixture at a time, and splitting per-helper buys nothing. The
  800-line cap does not apply. When hoisting a duplicated helper, prefer
  the *narrowest* conftest covering every caller; only widen to
  `tests/conftest.py` when callers span the whole suite. Canonical
  subdirectory conftests: `tests/controllers/devices/conftest.py`,
  `tests/controllers/firmware/conftest.py`, `tests/e2e/conftest.py`.

## Commit / PR conventions

- **No `Co-Authored-By: Claude` trailer.** Project preference.
- Imperative-mood subject line ("Add X", not "Added X").
- Every PR needs **exactly one** label from: `breaking-change`,
  `new-feature`, `enhancement`, `bugfix`, `refactor`, `docs`,
  `maintenance`, `ci`, `dependencies`. CI enforces this via
  `.github/workflows/pr-labels.yaml`. Template is in
  `.github/PULL_REQUEST_TEMPLATE.md`; the `pr-workflow` skill walks
  through it — branch off `origin/main`, tick exactly one
  Types-of-changes box, pass the body via `--body-file` so the
  template's backticks aren't shell-escaped.
- Pre-commit runs ruff (lint + format), codespell, yaml/json/python
  checks. Failures auto-fix where possible, then re-stage.

## Workflow conventions

- GitHub Actions are written with version tags (`uses: actions/checkout@v7.0.1`);
  the commit SHAs live in `.github/workflows/actions.lock`, managed by
  `gh actions-lock` and checked by the `verify-lockfile` workflow. After
  adding or changing any `uses:`, run `gh actions-lock` and commit the
  regenerated lockfile. Org policy.
- Release flow lives in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#ci--release-pipeline).
- **CI runs the test matrix on Windows too.** PowerShell is the default
  shell on `windows-latest` and **does not accept bash-style `\` line
  continuations** ("Missing expression after unary operator '--'"). Keep
  cross-platform CI commands on a single line, or use PowerShell-
  compatible backtick continuations.

## Empirical browser testing

When a change needs the live dashboard (UI behaviour, WS round-trip
shape, end-to-end flows), pair this backend with its companion frontend
dev server. Tests verify correctness; the browser verifies what the user
sees.

1. Backend on `:6052` in dev mode:
   `.venv/bin/python -m esphome_device_builder --dev configs`. `--dev`
   serves `index.html` with `Cache-Control: no-cache` so a rebuilt
   bundle isn't masked by a stale SPA shell.
2. Frontend dev server in a checkout of `esphome/device-builder-frontend`
   (default port 5173): `npm run dev`. It proxies `/ws` to
   `http://localhost:6052`, so the backend above answers. HMR is on. If
   5173 is taken, pass `PORT=5174 npm run dev` — configure the *frontend*
   port; the backend stays on 6052 and the proxy still works.

**Run both in the background** (`Bash` with `run_in_background: true`
under Claude Code). **Wait for both before telling the user the URL**:
poll `lsof -iTCP:6052 -sTCP:LISTEN` and
`lsof -iTCP:<frontend-port> -sTCP:LISTEN`; once both LISTEN, point at
`http://localhost:<frontend-port>/`. **Cleanup**:
`lsof -iTCP:6052 -iTCP:<frontend-port> -sTCP:LISTEN -t | xargs kill`.

**Alternative: production-shape testing.** `npm run build` in the
frontend checkout writes to the `esphome_device_builder_frontend`
site-packages dir the backend reads via `_get_frontend_dir`; no proxy,
browse to `http://localhost:6052/`. Use dev-server for fast iteration,
built path to verify the bundle the user actually receives.

### Driving the browser headlessly (CDP + puppeteer)

Full walkthrough (bringing up both servers, shadow-DOM helpers, the create
wizard, the recommended-add flow, save + validate):
[docs/how_to_drive_editor.md](docs/how_to_drive_editor.md). The non-obvious
bits to keep in mind:

`npm i puppeteer` (downloads its own browser, no OS-specific path) and
drive the dashboard with `headless:true`. The non-obvious bits:

- Deep-link an editor at `/device/<configuration>.yaml`; drop repro
  configs in `configs/` (gitignored).
- The SPA is Lit + Web Awesome, so everything is in **shadow DOM** that
  ordinary selectors miss: walk shadow roots to find nodes. Drive a
  `wa-select` by setting `.value` to a `wa-option`'s `value` and
  dispatching `change` + `input` (`{bubbles: true, composed: true}`); a
  dependent select populates only after the one it depends on fires.
- To prove a backend command without fighting the wizard DOM, open a
  `WebSocket` to `/ws` in `page.evaluate` and send the frame the frontend
  does (`{command, message_id, args}`, shape in the frontend repo's
  `src/api/esphome-api.ts`); gate the send on the first server frame
  (`server_version`); replies are `{result}` or `{error_code, details}`.
- For a before/after, run the backend on pre-fix code without touching
  your branch: `git show origin/main:<path> > <path>`, restart, then
  `git checkout HEAD -- <path>`.

## Comparison with the legacy esphome dashboard

The legacy Tornado dashboard (`esphome/dashboard/` upstream) is the
upstream-canonical reference for shared concerns (mDNS source dispatch,
build-info hashes, StorageJSON layout, `CORE` lifecycle, `address_cache`
semantics). Functional parity is essentially achieved as of 2026-05; the
one intentional decline is the HA Supervisor `/auth` POST flow (our HA
add-on path is ingress-only by design; issue #85, in
`device_builder.py`'s `_warn_front_door_open`, gated on the
`DashboardSettings.front_door_open` property in
`controllers/config/settings.py`). Before declaring a new feature complete, check
the open issue list filtered to "legacy parity".

**Lessons about the comparison itself:** the legacy code is
upstream-canonical for shared concerns — when we diverge, that should be
an intentional choice flagged in code comments, not an oversight. The
new dashboard's *cleaner* shape can hide gaps the legacy mess was
solving (Wi-Fi vs Ethernet adoption, WS heartbeat, reverse-proxy origin
allowlist, per-device build-dir cleanup on delete); audit additions
against legacy behaviour before assuming the simpler version suffices.

## Architecture conventions worth knowing

- **WS-first API.** Real-time updates are the default — clients
  `subscribe_events` once and get pushes. REST is only kept for HA
  backward compat in `api/legacy.py`.
- **Automation condition gates and `choose` branches are catalog-driven.**
  The parser (`controllers/automations/_decompose.py`) reads every gate
  spelling: `condition:` is the AND list, `all:` / `any:` become one
  combinator `ConditionNode`, and a single catalogued condition id written
  directly under a `has_condition_gate` action is the gate. The emitter
  writes `condition:` unless the lone combinator's key is in the entry's
  `condition_gate_keys` (bundle-derived; only `if` takes `all` / `any`).
  A `has_branches` action (`choose`) carries `ActionNode.branches`
  (`{conditions, actions}` per choice) with its `else` list in
  `children`; the sync derives the flag from a list-bodied action whose
  item schema pairs an `if` condition with a `then` action list, never
  from the id. A bare string action item (`- script.stop`) is that action
  with an empty body. A script item's `on_*` keys (`on_stop`) are not its
  `trigger_params`: they are `component_on` automations of the script
  instance, and `_upsert_script` carries the existing ones over verbatim.
- **Stateful lists ship through subscribe_events, not a `list_*` WS
  command.** Any per-session list whose contents mutate over a connected
  client's lifetime (devices, importable devices, offloader pairings,
  receiver peers, …) must reach the frontend via the snapshot-plus-events
  pattern. The shape that *doesn't* belong on new code is list-then-poll
  ("client calls `list_X` on mount, re-calls after every mutation"),
  which has three recurring failure modes we've hit:
  * **Read-vs-write races** — a snapshot read concurrent with a write
    returns whichever side won the lock, then disagrees with the next
    event; frontend state ping-pongs until reload. `remote_build/list_peers`
    had this (#514).
  * **Cross-tab desync** — a second tab's mutation never reaches the
    first unless it re-polls.
  * **Round-trip overhead** — every mutation pays a follow-up list-fetch
    the events were already going to deliver.

  Do this instead:
  1. Hold the list as a **RAM-canonical dict** on the controller, keyed
     on what the wire commands key on (`dashboard_id` for receiver peers,
     `(hostname, port)` for offloader pairings, the YAML filename stem
     for devices). Mutations update RAM immediately and schedule a
     debounced disk write through a per-file `helpers.storage.Store`
     (mirror `RemoteBuildController._approved_peers` / `_peers_store`).
     Projections and post-mutation responses read straight off the dict.
     RAM loads from the Store at `controller.start()`; disk is just
     persistence.
  2. Seed the **first paint** through `subscribe_events`'s
     `initial_state` push — the `_send_initial` inner helper in
     `DeviceBuilder._cmd_subscribe_events`, passed as `send_initial=` to
     `helpers.event_bus.stream_events`. Add a sync `*_snapshot()` method
     on the controller (e.g. `pairings_snapshot()`, `peers_snapshot()`)
     and stitch `initial["<key>"] = [s.to_dict() for s in
     controller.<key>_snapshot()]`. Snapshot reads MUST be sync — the
     subscribe handler runs in the WS dispatch hot path; an executor hop
     on every connect slows cold-load on large fleets.
  3. Fire **per-mutation bus events** with TypedDict payloads carrying
     every field a subscriber needs to build the row from the event
     alone — no follow-up snapshot read (see
     `RemoteBuildPairRequestReceivedData`'s `paired_at`, #514). Frontend
     mutates its local list from the event.
  4. Emit one event per state transition. `subscribe_events` attaches the
     bus listener *before* awaiting `_send_initial`, so events fired
     during the snapshot await buffer behind initial_state and arrive in
     order; subscribers can rely on "initial_state first, then live
     updates".

  Don't add `list_*` commands for new state surfaces. Existing carve-outs:
  `remote_build/list_hosts` (transient mDNS browse, not stateful) and
  `devices/list_archived` (cold archive listing, read-once). `labels/list`
  is the snapshot-fetch-then-events holdover — new code lands through
  `initial_state`, not by copying it.
- **Single/bulk command pairs share one per-item core function.** Every
  `X` / `X_bulk` verb keeps its per-item behavior in a single callable
  both handlers invoke (`factories.enqueue_install_or_defer` /
  `enqueue_compile` for firmware, `archive.archive_single` /
  `delete_single` passed to `run_bulk_per_device` for devices). The bulk
  handler adds only bulk-scoped concerns: batched boundary validation
  (one executor task via `_validate_configurations_boundary`),
  ordering (`_configuration_order`), and the per-item error policy —
  itself shared, not copy-pasted (`bulk._run_bulk` skips per-item errors
  and re-raises fleet-wide `NO_COMPATIBLE_PEER`; devices'
  `run_bulk_per_device` collects `{configuration, success, error}`
  rows). Never inline the per-item body in a bulk loop — that's how
  `install_bulk` missed the offline deferral (#1928). New pairs ship
  with parity coverage: the inventory guards in
  `tests/test_single_bulk_parity.py` plus per-verb scenarios beside
  each controller suite.
- **Event payloads use TypedDict, not dataclass.** Mirrors HA core's
  `Event[_DataT]` / `EventStateChangedData` pattern. Each event-specific
  shape gets a `TypedDict` next to the controller that fires it (e.g.
  `RemoteBuildPairRequestReceivedData` in `models/remote_build.py`,
  `JobLifecycleData` / `JobOutputData` / `JobProgressData` in
  `models/firmware.py`, `DeviceEventData` / `DeviceStateChangedData` /
  `DeviceReachabilityData` in `models/devices.py`). Fire with TypedDict-
  call syntax so mypy validates: `bus.fire(EventType.X,
  SomeEventData(field=value))`. `Event` and `EventBus.fire` are generic
  on `DataT`, so a typed payload flows without `cast()`. Subscribers
  narrow at the callback signature: `def _on_x(event:
  Event[SomeEventData])`. `add_listener` is intentionally non-generic
  (type-erased bucket, `Any` bridges variance) — it enforces the correct
  pairing but doesn't reject the wrong one; mismatches live in review.
  `tests/test_event_payload_contracts.py` pins each TypedDict against its
  emitter and walks `models.*` to assert coverage. New events ship with a
  TypedDict from day one and a row in `_PAYLOAD_FACTORIES`. Full
  rationale in `docs/ARCHITECTURE.md` "Event bus → Typing event payloads".
- **Persistent firmware queue — three concurrent lanes.** A CPU/compile
  lane (one job at a time), a network/upload lane (up to
  `MAX_CONCURRENT_UPLOADS` flashes at once — 4, or 9 with esphome
  2026.8+ whose upload subprocess is slimmer and whose log sessions
  defer the platform import (esphome/esphome#17684, esphome/esphome#18093,
  esphome/esphome#18105, esphome/esphome#18106, esphome/esphome#18048);
  the cap bounds subprocess-tree memory), and a single-slot thread
  upload lane, all
  running concurrently, so a slow upload doesn't block the next compile
  (#3702) or the next flash. Upload concurrency exists for deep-sleep
  wake delivery (esphome discussion #3781): several deep-sleep devices
  waking at once must each get their queued update inside the wake
  window, or they sleep again and the updates fail.
  `FirmwareState.compile_lane` / `upload_lane` / `thread_upload_lane`
  (`controllers/firmware/_state.py`); each lane spawns
  `Lane.max_concurrency` workers off one FIFO queue, jobs occupying a
  lane sit in `Lane.active` (job-id keyed), and running spawns live in
  the job-keyed `FirmwareState.spawns` registry (`SpawnHandle` pairs
  the subprocess with its Win32 job object) so cancel
  (`terminate_job_process`) signals exactly one job. `lane_for(job)`
  routes a network flash of an OpenThread device to the thread lane
  (Thread devices share one mesh/border router — concurrent OTAs starve
  it) via `state.is_thread_configuration`, wired at controller
  construction to `DevicesController.is_thread_device` (`"openthread" in
  loaded_integrations`; unknown/never-compiled → normal upload lane).
  Everything not a network flash runs on the compile lane.
  `firmware/install` enqueues a COMPILE job + a dependent
  local UPLOAD job (`FirmwareJob.depends_on`); the upload is held off its
  lane until the compile succeeds (`lifecycle.release_dependents`), and a
  cancelled/failed compile cascades to cancel the held upload (so a
  cancelled build never flashes). Remote install uses the same chain — a
  remote compile materialises artifacts locally, then the local upload lane
  flashes. Queue + output buffers survive restarts. See
  `controllers/firmware/`.
- **Remote build-server pool (#1229).** A third queue consumer beside the two
  lanes. A compile eligible for a paired server is marked
  `JobSource.REMOTE_PENDING` at submit (pin bound at *dispatch*, not submit)
  and holds in `RemoteDispatchState` instead of on the compile lane, so paired
  servers compile concurrently and a host paired/freed mid-queue is used.
  `run_dispatch_loop` (gathered in `_run_queue`) matches waiting compiles to
  free servers via `pick_dispatch_target` (adds a `WAIT` outcome to
  `pick_build_path`'s local/remote/raise); `place_on_lane` is the single router
  and `RemoteDispatchState` owns the pending→in-flight→free transitions as
  methods. A server lost mid-build re-routes to the next worker (bounded by
  `_MAX_SERVER_LOSS_RETRIES`). Local-only is a pool of one — the lane path is
  unchanged. Full write-up in `docs/ARCHITECTURE.md` "Remote build-server pool".
  The peer link targets LAN-class links; slow-link operation is documented
  best effort (#2377) — fix defects that reproduce at any link speed, but
  don't add slow-link accommodations or tuning knobs.
- **Component catalog is generated**, not hand-edited. Source is
  ESPHome's pre-built schema bundle (https://schema.esphome.io) plus
  narrow live `esphome` introspection for what the schema doesn't carry
  (`multi_conf`, `platform_defaults`, `supported_platforms`, type
  refinement, `unit_of_measurement` options). Component descriptions/
  titles fall back to the docs MDX repo when the schema index is sparse.
  All in `script/sync_components.py`.
- **esphome key renames are data-driven where expressible, bespoke
  otherwise — guarded by the sync either way.** The sync classifies
  every discovered `cv.rename_key`: a *direct* pair (the validator sits
  on a component or platform schema's own mapping; a `typed_schema`
  variant counts as the mapping itself) is emitted to the
  generated `definitions/migration_rules.index.json`, which
  `editor/migrate_config` (`helpers/migrations.py`) folds as
  data-driven rules — a plain upstream rename ships with zero
  hand-written code. A pair on the items of a platform item's depth-1
  list (`combination`'s `sources[].coeffecient`→`coefficient`,
  esphome/esphome#20159) ships the same way as a
  `platform_item_list_field` rule carrying the `list_key`; the walk
  reduces each validator's placements to `()`, `(key, "[]")` or
  inexpressible, and the engine respells the list's items and its
  singleton-mapping form alike (`ensure_list` takes one mapping); a
  pair reachable along two placements stays inexpressible, and so does
  one whose legacy key a sibling `typed_schema` variant or `cv.Any`
  alternative still declares anywhere the engine rewrites (the list
  items or the list's singleton mapping form), or may accept because
  a placement at or above that scope owns every key: a mapping that
  keeps or drops undeclared keys (`ALLOW_EXTRA`, `REMOVE_EXTRA`) or
  has a validator key, or one the walk reached without
  ever enumerating its keys (an opaque value, an empty wrapper); so
  does a legacy key renamed to a different target
  anywhere in that rewrite scope, even by a pair that is itself
  inexpressible (no rule carries the `type:` discriminator, so it
  would respell a valid config). A legacy key declared on the mapping
  the rename sits on (api's `cv.Exclusive(services)`) is fine, and so
  is one a variant or alternative beneath the rename's own chain
  declares, since the rename applies to all of them. Data-driven pairs get the migration leg *only*:
  esphome itself still accepts the legacy spelling, and the one-click
  nudge is the repair path in place of read support or write-time
  respell (those remain bespoke-only). The block rule handles both the
  mapping and the list form of a component block, so `multi_conf`
  pairs ship data-driven too; platform-domain blocks (`- platform:`
  lists) and a component block's own list-item fields stay
  canary-guarded. Anything else (wrapper-nested pairs like api's
  item discriminator, registry-node renames needing the id alias) needs
  bespoke handling: hard-coded read support, a canonical respell on any
  write touching the legacy-spelled block (per the pass-through
  exception above), and a rule function in the migrations fold —
  acknowledged in `_HANDLED_RENAME_KEYS`. `script/sync_components.py`
  fails when introspection finds a pair that is neither, so a new
  upstream rename surfaces on the nightly sync instead of shipping
  unhandled. Current bespoke entries: the api `services`→`actions` /
  `service`→`action` pair (#2396) and the homeassistant action's
  `service`→`action` field under both registered ids; the fold also
  carries the legacy `homeassistant.service` node id and the ethernet
  `clk_mode`→`clk` conversion. esphome component ALIASES (top-level
  block renames like `rp2040:`→`rp2:`) ship data-driven too: the sync
  reads `esphome.loader.get_alias_metadata()` and emits `component_key`
  rules, failing when the top-level respell can't express an alias (a
  platform domain, or a provider whose name appears as `- platform:`
  values); acknowledge bespoke handling in `_HANDLED_ALIASES`. The
  catalog side reads two sources: schema sections the *bundle* tags
  `alias_of` never become component or automation entries, while
  alias-spelled `dependencies` respell from the *loader* map, and the
  sync fails when the two disagree (an alias id reaching the catalog)
  or a canonical is missing. The
  led-strip `rgb_order`/`is_rgbw`/`is_wrgb`→`channel_colors`
  consolidation (esphome/esphome#18474) is the hybrid shape: the value
  fold is coded once in `helpers/migrations.py`
  (`_fold_channel_colors_items`), but which platforms it applies to is
  data-driven — the sync detects `light.migrate_channel_colors`
  validators on platform schemas and emits `platform_channel_colors`
  rules, so the fold stays dormant until the catalog syncs against a
  `channel_colors`-aware esphome and new adopting platforms join
  without a code change; a fold validator outside a platform schema,
  or inside one `typed_schema` variant (the fold has no sibling-variant
  guard), fails the sync. A rename wrapper whose named closure variable
  moved upstream degrades to a generic closure scan, so the pairs under
  it reach the canary as inexpressible instead of vanishing, and one
  whose closure can't be read at all fails the sync in both walks: a
  sentinel pair like an unreadable `rename_key`, and a nested fold; a
  schema nested past the rename walk's depth cap fails it the same way. **Every rule is version-gated.** One catalog serves
  every installed esphome, so a rule carries `since` (the first esphome
  the sync saw it against — stamped on first sight and carried over
  from the committed artifact on every re-sync, never re-derived) and
  `removed_in` (upstream's removal version, read off the `rename_key` /
  `migrate_channel_colors` closure or `AliasMeta`); the fold skips a
  rule whose `since` is newer than the installed esphome
  (`version_compat.version_at_least`), so the nudge never proposes a
  spelling the user's esphome rejects (a 2026.7 install must not be
  offered `channel_colors`). A committed rule outlives upstream's
  removal: once the synced esphome reaches its `removed_in` release
  line the rename no longer exists to discover, so the sync carries the
  row forward (`_carry_retired_migration_rules`; that is when the fix
  is `required`), and a committed rule that vanishes earlier fails the
  sync. Bespoke rules carry the same pair
  hard-coded on their `MigrationChange`. The
  frontend's migrate nudge drives the
  one-click whole-file update; new migrations extend the artifact or
  add a rule function — never a new command. `editor/migrate_config`
  also returns the fired rules as `changes` (kind / scope / old / new /
  since / removed_in / required) so the nudge can say what it will
  change. The dashboard list
  surfaces the same signal per device via `Device.migration_available`
  (computed at device load).
- **The long-lived process never imports `esphome.components.*`.**
  Importing `esphome.components.esp32` drags in espidf → requests →
  `esphome.config` (~9s of cold start on an HA Green). Static platform
  metadata is snapshotted into `platform_capabilities.index.json` by the
  nightly sync and read at runtime; the one dynamic case
  (`get_download_types` for libretiny/nrf52, which reads the build dir)
  runs in the `device-builder-helper` subprocess. `script/check_import_time.py`
  + `tests/test_cold_import_floor.py` guard the invariant in CI. Don't add
  an eager (or runtime in-process) `esphome.components.*` import on the
  dashboard side; precompute into the index or push it into the helper.
- **Catalog id format**: `<domain>.<stem>` (e.g. `sensor.dht`). The
  schema's natural format is the reverse — `<stem>.<domain>`;
  `_split_qualified_key` flips it.
- **Board catalog** (`definitions/boards/<id>/manifest.yaml`) is
  hand-curated YAML. ~80 popular boards plus generic fallbacks per
  platform. `script/validate_definitions.py` lints the manifests. The
  manifest is the only hand-edited file; after editing one, run
  `script/update_board.py [board-id]` (auto-detects the edited board) to
  regenerate its JSON and validate in one step. It wraps
  `script/sync_boards.py <board-id>` (single board) / `sync_boards.py`
  (all) + `validate_definitions.py`. Both modes refuse unless the
  installed `esphome` matches the `esphome_version` stamped in
  `boards.index.json` by the last full sync (betas canonicalized to base);
  `sync_boards.py --restamp` is the explicit opt-in to regenerate every
  board against the installed esphome and re-stamp that version (the
  catalog-sync workflows' esphome-bump path). Full contributor workflow:
  `definitions/README.md`.
  **Submit a new board to devices.esphome.io first; a manifest adds no new
  external domain.** Board photos live on the devices.esphome.io device page;
  once it has merged, reference the
  image as `https://raw.githubusercontent.com/esphome/devices.esphome.io/main/src/docs/devices/<Dir>/<file>`
  and point `docs_url` at `https://devices.esphome.io/devices/<Dir>/` (or an
  esphome.io component page). Leave `product_url` out when its domain isn't
  already in the catalog; the device page's `project-url` carries the shop
  link. Each external domain is a URL the dashboard links or fetches
  indefinitely from a site we don't control. `boards/iotix-adam/manifest.yaml`
  is the worked example.
- **Frontend handoff** for the catalog is documented inline in models
  (`ConfigEntry`, `ComponentCatalogEntry`). New `ConfigEntryType` values
  need a frontend update — coordinate.
- **Deployment modes change the on-disk paths — never hardcode them.**
  Three shapes ship, and `CORE.data_dir` resolves differently in each.
  Every storage / build-info / firmware-binary read MUST go through
  `ext_storage_path` (or `CORE.data_dir`) rather than reconstructing
  `<config_dir>/.esphome/...`, or the read silently misses the file in
  the addon (user sees empty-Local-hash + Pending-install on every
  device):

  | Mode | `CORE.data_dir` | StorageJSON | Build tree |
  |---|---|---|---|
  | Default (pip install, dev checkout) | `<config_dir>/.esphome` | `<config_dir>/.esphome/storage/<file>.json` | `<config_dir>/.esphome/build/<name>/` |
  | HA addon (`is_ha_addon()` true) | `/data` | `/data/storage/<file>.json` | `/data/build/<name>/` |
  | `ESPHOME_DATA_DIR` env override | `$ESPHOME_DATA_DIR` | `$ESPHOME_DATA_DIR/storage/<file>.json` | `$ESPHOME_DATA_DIR/build/<name>/` |

  The rows aren't independent: esphome's `CORE.data_dir` resolves
  `is_ha_addon()` *before* `$ESPHOME_DATA_DIR`, so on an HA-addon host the
  override is silently ignored unless `ESPHOME_IS_HA_ADDON` is also cleared —
  which is why a remote-build receiver running as an addon would write
  artefacts to `/data` instead of its per-build `ESPHOME_DATA_DIR` subtree, and
  why `controllers/firmware/cli.py:compose_subprocess_env` drops the marker for
  remote-build compile subprocesses.

  The HA-addon shape is dominant in production: YAML configs at
  `/config/esphome/` (HA's `/config` mount), every ESPHome artefact at
  `/data/` (the addon's per-instance volume). The split lets the addon
  wipe `/data/build/` for upgrades without touching user YAML, and gives
  two addon instances independent data dirs while sharing the config
  tree. `CORE.config_path` is set to a sentinel YAML inside `config_dir`
  on startup (`controllers/config/settings.py:_DASHBOARD_SENTINEL_FILE`); helpers
  wanting the storage layout MUST resolve through that initialised CORE,
  not reconstruct from a `Path` argument. The audit covers
  `controllers/firmware/`, `controllers/devices/`, `helpers/config_hash`,
  `helpers/build_size`, `helpers/device_yaml`; new callers mirror it.
  Tests need `CORE.config_path` set to a tmp-path sentinel — see autouse
  fixtures in `tests/controllers/devices/conftest.py` and
  `tests/test_config_hash.py`.

  Native Windows auto-applies the override row: `__main__` wraps startup
  in `helpers/windows_build_paths` to relocate `CORE.data_dir` to
  `C:\esphb\<id8>` (clears `MAX_PATH` + spaces), so don't assume
  default-mode `<config>/.esphome` paths on Windows.
- **Deployment modes also change the network & auth boundary; never
  widen a bind or drop a credential source.** The on-disk table above is
  only half the story; each mode also has a distinct trust posture, and
  two advisories (GHSA-vv4j-m4vr-f3g6, GHSA-rrxg-g2pf-6hh4) came from
  missing it. `docs/THREAT_MODEL.md` is the source of truth for the one
  trust boundary; `docs/ARCHITECTURE.md` (ingress / host-network /
  peer-guard) is the full narrative. The shapes:

  | Mode | Bind | Auth |
  |---|---|---|
  | Standalone public (default / Docker) | `--host:--port` (`0.0.0.0:6052`) | password gate + WS in-band `auth` handshake *only when* `using_password`; with no credentials it runs open and logs a `WITHOUT AUTHENTICATION` banner. `--trusted-domains` Origin/Host allowlist always applies |
  | HA add-on ingress (default add-on) | `ingress_bind_hosts:ingress_port`, loopback + `172.30.32.1` only, NEVER `0.0.0.0` | none in-process by design; the supervisor authenticates upstream, and `ingress_peer_guard` restricts source peers to loopback / `172.30.32.2` |
  | HA add-on public opt-in | public `6052`, `trusted=False, peer_guard=False` | none; requires both `DISABLE_HA_AUTHENTICATION` (`leave_front_door_open`) and a mapped port 6052 (`serve_public_unauthenticated`), Origin gate still active |

  * **The ingress site is unauthenticated on purpose; its only boundary
    is where it binds plus the peer guard.** The add-on runs host-network
    for mDNS, so `0.0.0.0` would put the no-auth site on the LAN
    (GHSA-vv4j-m4vr-f3g6, #1565). Two defenses, keep both:
    `HA_INGRESS_DEFAULT_BIND_HOSTS` (`constants.py`) limits *where* it
    listens; `ingress_peer_guard` (`helpers/auth.py`) limits *who* can
    connect. `--ingress-host` may override the bind, but the peer guard
    still restricts sources regardless. Never widen the ingress bind to
    all interfaces.
  * **Credential precedence** (`helpers/credentials.py:resolve_credentials`,
    via `DashboardSettings.parse_args`): CLI `--username`/`--password`,
    then `$ESPHOME_USERNAME` / `$ESPHOME_PASSWORD`, then the deprecated
    bare `$USERNAME` / `$PASSWORD` (pair-only, gated on `$PASSWORD` so the
    OS login `$USERNAME` is never read alone). Renaming or dropping a
    credential source silently disabled auth for operators relying on it
    (GHSA-rrxg-g2pf-6hh4); never remove a credential input without a
    gated fallback and a loud deprecation. Auth resolution changes must
    fail loud / closed, never silently open.
  * **Mode plumbing:** `--ha-addon` sets `settings.on_ha_addon`;
    esphome's `is_ha_addon()` is a *separate* signal (data-dir
    resolution), not the flag. Mode branching is in `device_builder.py`
    `run()`; the `front_door_open` / `serve_public_unauthenticated` /
    `create_ingress_site` properties are in `controllers/config/
    settings.py`. The add-on's own config (`host_network: true`,
    `ingress: true`, `ingress_port: 0`, unmapped `6052`) lives in the
    separate `esphome/home-assistant-addon` repo (metadata-only,
    template-generated); the run script that passes `--ha-addon` is baked
    into the `ghcr.io/esphome/esphome-hassio` image, not that repo. The
    ingress-only-by-design decline lives in `device_builder.py`'s
    `_warn_front_door_open`, gated on the `DashboardSettings.front_door_open`
    property in `controllers/config/settings.py` (issue #85).
- **`config_hash` source of truth is `build_info.json`.** ESPHome writes
  `<storage.build_path>/build_info.json` after every successful compile
  *and* every `--only-generate` (the `write_cpp(config)` call runs before
  the `args.only_generate` exit). Read it back via
  `helpers.config_hash.read_build_info_hash`; don't recompute (see
  "Things that have bitten us"). `_resolve_device_metadata` reads
  `build_info.json` first, falling back to the `.device-builder.json`
  sidecar only when the build dir is wiped.
- **`api_encryption` mDNS TXT is a tri-state, not a boolean.** Truthy
  (e.g. `Noise_NNpsk0_25519_ChaChaPoly_SHA256`) → encryption confirmed.
  Empty string → TXT seen, key absent → confirmed plaintext. `None` → no
  broadcast yet, unknown. Frontend's `getEncryptionState` and backend's
  `apply_api_encryption` both lean on the empty-string-means-plaintext
  distinction; a nullable boolean would lose it.
- **Optimistic post-flash sync** in
  `DevicesController._sync_deployed_state_after_flash` pre-pins both
  `deployed_config_hash = expected_config_hash` *and*
  `deployed_version = StorageJSON.esphome_version` after a successful
  UPLOAD/INSTALL via `DeviceStateMonitor.apply_config_hash` /
  `apply_version`, so the dot and the "update available" badge clear
  immediately instead of waiting on the rebooted device's mDNS announce.
  A real announce later overwrites either through the same callback. mDNS
  is dark in some deployments (Docker-bridge), so `refresh_after_job`
  also arms a `loop.call_later` timer (`_schedule_version_reprobe`,
  tracked in `_reprobe_timers`, cancelled in `stop()`) that ~60s later
  forces one Native-API version probe via `api_info.request_reprobe` —
  the only signal of a rollback / failed boot where the announce never
  arrives. The forced probe still honours `_is_due`'s `priority_for !=
  MDNS` guard, so a device already seen over mDNS is skipped. The sync
  also stamps `deployed_identity_live`; the monitor's apply refuses the
  stamp for an mdns-owned api device (the announce vouches there, and a
  stamp under ownership would never see the transition-to-mdns clear).
- **Two mDNS paths with different OFFLINE semantics:**
  - **Browser callback** (`_on_service_state_change`) — passively
    subscribed to `_esphomelib._tcp.local.`. ONLINE → mdns; a `Removed`
    (goodbye or TTL expiry) is a **withdrawal, not an OFFLINE verdict**,
    and a conditional one — it defers to a surviving sibling anchor PTR
    (the election below), and `source_withdrawn` releases only a claim
    mdns holds: `_on_service_removed` marks the device UNKNOWN, releases
    the precedence ledger (without ever stamping transient mdns
    ownership), and wakes the ICMP sweep — ping settles ONLINE/OFFLINE
    within seconds, and mdns ownership returns only via the device's
    next announce. With ICMP unavailable the withdrawal itself
    demotes to OFFLINE (no arbiter will ever run); an already-OFFLINE
    bucket keeps its confirmed verdict; other channels' freshness
    stamps survive the withdrawal. Never verify-resolve a
    `Removed`: a goodbye withdraws only the PTR (firmware never byes
    SRV/A, which stay cached for their full TTLs), so the resolve
    vouches for a sleeping device straight off the cache and latches it
    ONLINE forever (#2369). ONLINE is claimed **only once the service
    resolves** (cache hit or wire resolve, both via
    `_apply_service_info`), never off a bare PTR — and a cache hit
    claims only behind a **live PTR** (`cache_apply_or_resolve`): after
    a goodbye the lingering SRV/A still satisfy `load_from_cache`, and
    resolving is no escape since `async_request` short-circuits on the
    same cached records, so a PTR-less cache hit claims nothing. A
    resolve that overlapped a `Removed` — deferred or not — discards
    its apply (`_withdrawal_epochs`); its answer may predate the
    goodbye. An announce whose
    SRV/A won't resolve (a node that died mid-handshake, a reflector
    re-serving a stale PTR for a long-gone device) claims nothing and
    falls through to the ICMP sweep, same as the active-resolve path
    below; claiming on the PTR alone latched dead devices ONLINE
    forever (#1748).
  - **One-off active resolve** (`_resolve_non_api_mdns_targets`, for
    non-API devices not on `_esphomelib._tcp.local.`). Trust mDNS for
    **ONLINE only** (priority 3, locks out ICMP — once mDNS answers,
    repeat-pinging is redundant noise). The claim rides the live
    anchor PTR (`has_live_anchor_ptr`) — in practice `_http._tcp`
    for these devices — whose browser `Removed` withdraws it; a
    PTR-less resolve applies the addresses only and ping keeps
    arbitrating. The `_http._tcp` fallback is suppressed
    by `USE_PROMETHEUS` / `USE_SENDSPIN` / `USE_MDNS_EXTRA_SERVICES`
    in firmware, so a non-API device with those components and no
    `web_server:` publishes no PTR at all and never claims mdns —
    honest UNKNOWN on an ICMP-filtered network instead of an
    un-demotable ONLINE. A miss is **deliberately
    silent**: a single active query that didn't reply conflates "gone",
    "slow", and "packet loss", and there's no subscription delivering
    TTL-expiry here. Wait for the ICMP sweep in the same loop to decide
    OFFLINE.
  - **Ping-sweep address-cache path** (`PingSource._select_ping_targets`,
    for a `.local` host with a zeroconf A/AAAA cache hit). Do **not** claim
    ONLINE off cache presence — **ping** the cached address (system
    resolver first, `get_cached_addresses` fallback) and let ICMP decide.
    A cache hit can be a stale or reflected answer (a router/AP mDNS cache
    still serving a powered-off device); a `claim=True` `mdns` claim here
    has no browser `Removed` counterpart, so it locks out `should_ping` and
    latches the device ONLINE forever (#1776). The `ping`-source result
    (priority 1) stays sweep-eligible so a dead entry demotes.
  - **Configured-address changes drop the ping-learned RAM addresses**
    (`DeviceStateMonitor.address_retargeted`, #2486). The sweep stores
    what it resolved from `device.address` into
    `runtime_state.ip_addresses` and falls back to that set when the
    address stops resolving — so a `wifi.use_address` edit/removal
    would keep pinging whatever answered at the *old* address and
    re-latch ONLINE forever. The scan-change address branch clears the
    resolved set (skipped while mDNS/MQTT owns the name — their
    evidence is identity-carrying and address-independent) before
    waking the sweep. Relatedly, loopback counts as unusable wherever
    unspecified does (`helpers/ip.py`), and `_resolve_and_ping` filters
    its final target list, so `use_address: 127.0.0.1` applies OFFLINE
    instead of latching ONLINE off the dashboard host — while the DNS
    cache still returns literal loopback verbatim, keeping SSH-tunnel
    OTA workflows working. Out-of-band edits (git pull, external
    editor) that change the config text schedule a StorageJSON
    regen via the `content_fingerprint` digest, compared against the
    metadata store, so edits made while the dashboard was down are
    caught on the cold-start ADDED (a reload whose digest moved regens
    too; a schedule while one is pending is dropped, so an API write's
    own regen is not doubled). The digest
    covers the device file and every file it pulls in (`!include`,
    `packages:`, the `!secret` lookup chain): the deep load records
    them through esphome's YAML load-listener hook
    (`helpers/device_yaml/_dependencies.py`, thread filtered because
    the hook is process-global), persists the sorted list as
    `dependencies` in the metadata store, and folds their stat keys
    into the scanner's change key, so a package edit surfaces as
    `UPDATED` on every dependent and regens only when the digest
    moved. A secrets file contributes only the referenced keys'
    resolved values. The regen failure stamp and the `old_key`
    handoff vouch carry the same digest. The digest is empty while
    the list is unknown, so a shallow load digests the persisted list
    and the cold start loads a device without one deep. It is
    version-prefixed; a version bump regens every device once on its
    next scan. Two edits stay uncovered: adding a file to an
    `!include_dir_*` directory (the loader reports files, not
    directories) and rotating a `!secret` referenced only from inside
    a git package (files under the data dir are not tracked).
  - **`_http._tcp` identity fallback** (`MdnsSource._on_http_service_state_change`,
    for a configured device without `api:`). Such a device never publishes
    `_esphomelib._tcp` (behind `USE_API`); its broadcast is the `_http._tcp`
    service — the bare fallback, or `web_server`'s own. On new firmware
    (esphome/esphome#17520) that service carries the identity TXT trio
    `version` / `mac` / `config_hash`; older firmware carries `version`
    only on the fallback and nothing on a web_server service. Read the
    identity keys through the shared `_apply_identity_txt` (each key
    tolerates absence) and **nothing else** — never api-encryption: the
    absent-key-means-plaintext rule from the esphomelib path would stamp
    a false confirmation on a device with no API. Drive **no** ONLINE
    claim off it, but its `Removed` withdraws an mdns claim this PTR
    anchored (#2388) — keyed on evidence, not the YAML: skipped while
    a live esphomelib PTR owns the name (the `api_enabled` union
    reads raw YAML text, so a compiled-without-api device whose YAML
    gained `api:` must still withdraw) and when mdns doesn't own the
    name at all (popping an MQTT-owned claim would flap a device the
    broker still vouches for). Promotion stays owned by the
    active-resolve / MQTT / ping paths; an all-API name bucket skips
    the identity path (a device broadcasting the API gets its
    identity from the esphomelib path, and an api+web_server bucket's
    http `Removed` defers to its live esphomelib PTR). The
    level-triggered repair (`reconcile_from_cache`)
    reads both services' cached TXT. The one state the path does drive is
    the non-API side of `runtime_state.deployed_identity_live` — the
    session-only freshness bit the frontend gates the deployed identity
    on (a non-API device's `mdns` ownership is a bare A-record resolve
    from the active-resolve path above, reachability only, so it can't
    vouch). Stamped by every identity-bearing apply and by the post-flash
    optimistic sync; level-synced against the unexpired cached TXT each
    API-info sweep, whose clear side needs a cached mDNS trace plus a
    confirming re-resolve (`verify_http_identity`) — never demote on
    uncertainty, and an mDNS-dark deployment (post-flash stamp only) is
    never demoted at all. The api side of the same flag is owned by the
    Native-API paths instead: `apply_worker_info` stamps it on any
    identity-carrying `device_info` payload (API-info probe, reviver
    dial). The ownership rule lives once, in the monitor
    (`_mdns_owns_api_identity`): `live=True` is refused while mDNS owns
    an api device, the flag clears when mDNS takes ownership (the
    announce lifecycle vouches from there), and a withdrawal stamps it
    back for an api bucket with known identity — vouching follows
    ownership in both directions.
  - **mDNS ownership requires a live PTR** (#2384). The browser rescues
    the PTRs it holds itself (re-queries at 75–100% of the TTL), so a
    live device under browser ownership never expires — a `Removed`
    means a goodbye or repeated direct-query failures, and the
    withdrawal above hands the device to ping until its next announce.
    The anchor PTR is **elected by evidence** (`_anchor_ptr`): the
    esphomelib PTR wins while it is live — the broadcast, not the
    YAML, proves the firmware has the API — else the `_http._tcp`
    PTR; a `Removed` of the winner re-opens the election on the next
    read, and both browser `Removed` branches defer to the surviving
    sibling anchor — withdrawal happens only when no anchor remains.
    Every claim path enforces the invariant: a cache hit claims
    only behind a live PTR (`cache_apply_or_resolve`),
    `_apply_service_info` claims only behind the live PTR of the
    *device-named* service — the one whose `Removed` maps back to the
    device — so a PTR-less wire answer and a cross-name resolve
    apply their data but take no ownership (in an ICMP-unavailable
    deployment no arbiter replaces the skipped claim, so such a
    device waits for its announce), and the non-API active resolve
    claims only behind the live anchor PTR — a gate `refresh_mdns`'s
    drawer re-resolves share via `apply_resolved_addresses`. The
    importable adopt path (`devices/importable.py`) seeds no state —
    the scan's ADDED handler probes the adopted name
    (`probe_reachability`), claiming mdns off the cache hit; the
    frontend always adopts under the factory broadcast name (an
    edited name goes through the post-adopt rename flow), so the
    probe never needs a cross-name lookup. There is
    deliberately **no** sweep re-claim of mdns ownership off SRV/A
    resolves (the #1999 resolve-first sweep manufactured un-demotable
    PTR-less claims): a PTR-lost device stays ONLINE via ping, and the
    frontend's deployed-identity display survives through the
    `deployed_identity_live` hand-back (`source_withdrawn` stamps it
    for an api bucket with known identity; the re-announce's ownership
    transition blanks it again).

  Don't add an OFFLINE branch to the active-resolve path without
  re-reading this. The asymmetry is the only way to get aggressive ONLINE
  detection without flipping the indicator red on every quiet device.

  **Non-compliant mDNS middleboxes are out of scope.** A repeater or
  caching proxy that re-serves records past the device's real liveness
  fabricates evidence indistinguishable from a live device (a pinned
  sibling `_http._tcp` PTR deferring a dead device's withdrawal forever,
  #2406). Fix defects that reproduce with compliant responders (RFC 8766
  proxies included); don't add detection or accommodations for
  fabricated records — close such issues pointing at the design-scope
  paragraph in docs/ARCHITECTURE.md "Discovery (mDNS)".

  **`name_add_mac_suffix: true` configs are out of scope for status
  tracking.** The option is a provisioning feature — one YAML flashed to
  N units, each broadcasting `{name}-<last-6-MAC-digits>` — and the adopt
  flow bakes the suffix into the literal name and turns it off. A
  `Device` row is 1:1 with a YAML file, so no row can represent the
  fleet, and a suffixed broadcast can't be bound to a row safely: the
  MAC is only learned through name-keyed paths that never fire for a
  never-matched device, first-match binding promotes an arbitrary unit,
  and a base-name fallback in `_find_device_by_name` also feeds the
  already-configured exclusion in `_device_state_monitor/importable.py`,
  hiding new factory units from the adopt list. Close such issues
  pointing at the README section "Device status and
  `name_add_mac_suffix`" (#2480; declined PR #2481).
- **HA-provisioned API keys flow one way: never mint a competing key.**
  HA pushes dynamically provisioned Noise keys via `POST
  /encryption-key` (supervisor channel only); refusals always keep the
  key in the pending store. At adoption the encryption checkbox only
  controls *enabling* encryption — a pending HA key is always applied
  regardless, and a fresh key is minted only when the resolved package
  doesn't already ship `encryption:` (an NVS-provisioned key must
  never be clobbered by a competing baked key). Full matrix +
  rationale: docs/ARCHITECTURE.md "HA encryption-key handoff".
- **Persisted-IP revival is identity-gated** (`api_reviver.py`). A
  stuck-offline `api:` device whose `.local` won't resolve and whose RAM
  `ip_addresses` are gone (an mDNS `Removed` withdrawal, or a restart) gets
  one last-resort repair from the last-known `Device.ip` (RAM mirrors the
  sidecar; a `Removed` clears only `ip_addresses`, #2029): ICMP first as
  a *negative* filter (silence = no dial), then a single short-lived
  Native API `device_info` dial, claiming ONLINE under the `ping` source
  only when the reported name matches (MAC corroborates when both sides
  know it). Never claim ONLINE off a bare ICMP reply at a persisted IP —
  a stale DHCP lease answering is the #1776 latch class. A name mismatch
  proves the IP stale and clears it through
  `on_persisted_ip_invalidated` (the one path that drops a last-known
  `Device.ip`, RAM and disk). A verified pair revives
  dial-free only within `_VERIFIED_TTL`; a longer silent gap re-dials,
  so a re-leased IP can't ride a weeks-old verification back to ONLINE.
  Dials are capped per sweep with escalating backoff because API
  connects occupy the ESP's scarce connection slots. ICMP-unavailable
  deployments are deliberately
  not repaired: the pre-filter can't run and a verify-only ONLINE would
  be un-demotable.
- **The `Device` is the source of truth, not the monitor.**
  `DeviceStateMonitor.apply_*` (state, ip, version, config_hash,
  api_encryption) dedupe by comparing the broadcast against every
  matching `Device`'s current field — never a separate monitor-side
  cache. A cache drifts when the scanner rebuilds a `Device` with
  `previous=None` (atomic-save churn, REMOVED+re-ADDED) and then
  short-circuits the next legitimate broadcast, leaving empty fields
  forever. Lesson from PR #75; future apply-* methods follow this shape.
- **Scanner keeps a name-keyed index alongside the path-keyed one.**
  `DeviceScanner._devices_by_name: dict[str, list[Device]]` is maintained
  in lockstep with `_devices` via `_set_device` / `_pop_device` /
  `_unindex_name`. Buckets are sorted by `configuration` filename so
  `bucket[0]` consumers and the dedupe path see a deterministic "first
  match". `scanner.get_by_name(name)` returns a fresh list snapshot, so
  callers iterate without poisoning the index. A parallel
  `_devices_by_configuration: dict[str, Device]` (1:1 — a `configuration`
  filename is unique per path) backs the O(1) `scanner.get_by_configuration`
  / `DevicesController.get_by_configuration`; prefer it over a linear scan of
  `get_devices()` when resolving a device by YAML filename.
- **mDNS-source dedupe must look at every matching device, not just
  `bucket[0]`.** Two YAMLs sharing an `esphome.name` (a config plus a
  `foo (1).yaml` copy, `dashboard_import` siblings) share one mDNS
  broadcast. If `apply()` checks only the first match, a sibling rebuilt
  with state=UNKNOWN never catches up. `apply()` and
  `_any_matching_device_differs` use `all(...)` / `any(...)` over the
  whole bucket; per-device callbacks fan out the mutation.

## Design principles

- **esphome owns config validation; never pre-validate fields against
  the catalog.** The catalogs are a lossy snapshot of esphome's schemas,
  and the visual editor round-trips every parsed key through
  `automations/upsert`, so a catalog-derived "is this field allowed"
  check refuses valid configs and makes untouched automations impossible
  to edit. Guards that protect the dashboard's own round trip stay (an
  occupied location, a parser-skipped list entry, a stale `expected`,
  the parser's refusal to decompose an uncatalogued id that shares a
  mapping with other keys); field and value semantics come from running
  `esphome config` (`devices/validate`, the MCP `validate_config` tool, the
  bounded run the MCP automation write tools append to their reply),
  and an agent repairs from esphome's own error. Evidence and history:
  docs/ARCHITECTURE.md "Component Catalog".
- **Never generate invalid configs; fix the source, not the consumer.**
  When a downstream path hits an invalid YAML (`esphome config` exits
  non-zero, schema rejects, compile fails), fix the *generator* (wizard,
  `dashboard_import`, `clone`, `create_device`) so it always produces
  something the next step validates cleanly. Don't add a consumer
  fallback that "tries to make it work anyway." The rename path tried
  that — a file-level rewrite when `esphome config` failed — and silently
  desynced on-disk state from running firmware (YAML renamed, device kept
  its old hostname, no error). Same shape bit `edit_friendly_name` (PR
  #390 added pre-write validation); the rename fallback was deleted (PR
  #402, upstream companion esphome/esphome#16296). When tempted to add a
  defensive "what if input is broken" branch, audit *what generated this
  YAML* and harden the generator. If the generator legitimately can't
  guarantee validity (user hand-edits between create and rename), surface
  a typed `CommandError(INVALID_ARGS, …)` with the actual errors — refuse
  cleanly, no silent best-effort. Pair the consumer-side error with a
  generator-side test running output through `editor.validate_yaml`.

  **Important exception — user-supplied content is *not* a generator.**
  Don't apply this to YAMLs the user brings in via "Upload YAML",
  drag-and-drop, paste-into-editor, or any user-typed entry point — the
  point is to land an existing config *so the user can repair it in the
  editor*. The common case is a YAML from an older ESPHome version whose
  components changed schema (deprecated `esphome.platform` /
  `esphome.board`, renamed fields like `wifi.use_address`); refusing the
  write strands the user. Validate *our* outputs (`generate_device_yaml`,
  `generate_minimal_stub_yaml`, the `?full_config` adoption, clone's
  leaf rewrites) but pass user-supplied content through unchanged —
  except keys esphome has deprecated or renamed: when an editor write
  already touches a block spelled with a legacy key the catalog marks
  as renamed, respell that block to canonical in the same edit rather
  than preserving the dead spelling. PR
  #412 reverses #405's overzealous validation on `create_device`'s
  `file_content` branch and pins the legacy-config acceptance contract.
  The next compile / install surfaces real schema errors with line
  numbers — that's what the user wants when repairing an old config.

## Things that have bitten us before

When changing the sync script or catalog handling, watch for these:

- **Don't swap `sys.executable` for a sibling `python`.** It silently
  jumps to a different interpreter (e.g. system Python without `esphome`)
  → "No module named esphome" at compile time. `find_esphome_cmd` uses
  `sys.executable` directly.
- **`extends:` references need a deep merge.** The schema uses partial
  overrides — `dht.sensor.humidity.config_vars.device_class` carries only
  `{"default": "humidity"}` and inherits the rest from `_SENSOR_SCHEMA`. A
  flat `{**extended, **local}` drops inherited enum values.
  `_convert_config_vars` does per-field deep merge.
- **`id_type` ≠ `use_id_type`.** `id_type` is the type of id this field
  *creates*; `use_id_type` marks a cross-reference (`i2c_id`,
  `output_id`). Don't pull `references_component` from `id_type` — that
  turned every `output.gpio.id` into a "select existing gpio" dropdown.
- **Schema's `type: "schema"` can be an extends-only wrapper.** If the
  inner has only `extends` and no `config_vars`, collapse to the
  underlying primitive (often a time_period). Don't blindly emit
  `type=nested`.
- **Custom validators lose type info upstream.** `api.encryption` emerges
  as `{key: Optional, docs: ...}` because ESPHome validates it with a
  custom function. Use `_FIELD_OVERRIDES`; keep the list small.
- **MDX field-description backfill is top-level only.** The `##
  Configuration variables` bullet list is flat; recursing into nested
  entries leaks descriptions across levels (e.g. `esphome.name` →
  `esphome.areas[].name`).
- **`CORE.config_hash` is post-codegen, not post-`read_config`.** Each
  component's `to_code` runs after validation and can mutate the config
  (id-pinning, default backfill, normalisation); the build reads
  `CORE.config_hash` from `writer.get_build_info` *after*
  `generate_cpp_contents`. A subprocess that loads YAML, calls
  `read_config`, and reads the property disagrees with the firmware's
  broadcast. Verified against `acfloatmonitor32.yaml`: pre-codegen
  `f3e21d5a`, post-codegen `5a94a12d` (the latter is baked in). Read
  `build_info.json` instead.
- **`compute_has_pending_changes` checks the hash before the mtime.**
  When both `expected_config_hash` and `deployed_config_hash` are known,
  the hash comparison is authoritative — equal hashes mean the firmware
  is built from the same logical config the YAML resolves to today, even
  when mtime is newer (whitespace edits, `--only-generate` rewrites,
  comments). The mtime check is the fallback for pre-#16145 firmware that
  doesn't broadcast a hash.
- **`ext_storage_path` requires `CORE.config_path` set.** It wraps
  `CORE.data_dir`, which crashes (`AttributeError: 'NoneType' ... is_dir`)
  when CORE isn't initialised. Fine in production; tests get it via the
  autouse `_core_config_path_in_tmp` fixture in `tests/conftest.py`. New
  helpers reading storage / build_info / firmware-bin paths MUST resolve
  through `ext_storage_path` (or `CORE.data_dir`) — never reconstruct
  `<yaml_dir>/.esphome/...` from a `Path`, even if it works locally. The
  default-mode shortcut is invisibly wrong on the HA addon and silently
  returns `None` for every device. See the deployment-modes table above.
- **Atomic-save editors (vscode-on-macOS et al.) can briefly remove the
  YAML mid-save.** The scanner sees it disappear, fires `REMOVED`, then
  re-`ADDED` next sweep with `previous=None` — so monitor-derived Device
  state (`deployed_config_hash`, `api_encryption_active`, `ip`,
  `deployed_version`, `state`) resets to default. Don't let dedupe layers
  cache values keyed only on device *name*; the rebuilt Device starts
  fresh and the cache masks the next legitimate broadcast. (See "The
  `Device` is the source of truth".)
- **Test callbacks that drive dedupe must mirror production's state
  mutation.** The monitor's apply-* methods short-circuit when every
  matching device's field already equals the broadcast — and in
  production the controller's `_on_*_change` callback writes that value
  back. A bare `MagicMock` doesn't, so a "second call short-circuits"
  assertion fails unless the mock has a `side_effect` flipping the
  device's field. See `_flip_state` / `_flip` in `tests/test_mdns_*.py`.
- **In-place file writes need `esphome.helpers.write_file`, not
  `Path.write_text`.** Both `Path.write_text` and `open(path, "w")`
  truncate *before* writing — a crash between truncate and flush leaves
  an empty or half-written file; for a YAML config that's unrecoverable.
  `write_file` stages bytes in a `NamedTemporaryFile` in the
  *destination* dir, then `shutil.move`s into place (atomic only when it
  resolves to a same-FS `os.rename`; staging in the destination dir keeps
  it same-FS). It also `fchmod`s to 0o644 and wraps `OSError` as
  `EsphomeError`. Use it for any in-place rewrite of user-editable YAML /
  settings (`edit_friendly_name` is canonical). Don't use
  `tempfile.mkstemp` without `dir=` — it lands on `/tmp`, a separate FS
  from `/config` in the addon, and the cross-FS move loses atomicity.

  *New* files differ — `clone_device` opens via `open(path, "x")`
  (exclusive-create, already atomic). Only in-place *edits* need
  `write_file`. Build artefacts (StorageJSON sidecars,
  `.device-builder.json`) recoverable on next compile / scan can stay on
  direct writes — the criterion is "would losing this lose user-authored
  content."
- **CodSpeed parametrize values need explicit `pytest.param(value,
  id="<short>")` IDs when the value isn't a short primitive.** pytest's
  auto-ID concatenates values verbatim, so a multi-KB YAML / bytes
  payload bakes into the test name; the benchmark passes and uploads, but
  the server-side "CodSpeed Performance Analysis" check fails ("Unable to
  generate the performance report") because the test-identifier length
  limit silently drops the run. Follow
  `tests/benchmarks/test_log_streaming.py` and
  `tests/benchmarks/test_peer_link_noise_xx.py`:
  `pytest.param(_NEWLINE_PAYLOAD, 1000, id="newline_1k")`,
  `pytest.param(1024, id="1KiB")`. Bare ints / short slugs are fine.
- **Binding the ingress site to `0.0.0.0` exposed it on the LAN.** The
  HA-addon ingress site is unauthenticated by design; its only boundary
  is its bind target plus `ingress_peer_guard`. The add-on runs
  host-network for mDNS, so `0.0.0.0` reached every LAN device with no
  credentials. Bind only `HA_INGRESS_DEFAULT_BIND_HOSTS` (loopback +
  supervisor gateway) and keep the peer guard. (GHSA-vv4j-m4vr-f3g6,
  #1565; see the network & auth boundary table above.)
- **Renaming an auth env var silently disabled auth on upgrade.**
  Dropping the bare `$USERNAME` / `$PASSWORD` fallback for `$ESPHOME_*`
  left operators who set the old names with no credentials and no error;
  `docker run -d` never surfaces the `WITHOUT AUTHENTICATION` banner.
  Keep a gated deprecated fallback when moving a credential source, and
  make auth resolution fail loud, not open. (GHSA-rrxg-g2pf-6hh4, fix
  1.0.12.)

## Useful entry points

| Path | What |
|---|---|
| `esphome_device_builder/device_builder.py` | Singleton owning controllers + event bus |
| `esphome_device_builder/controllers/*.py` | One file per API surface. Larger surfaces (devices, firmware, remote_build) are packages — `controller.py` for the main class, per-concern submodules, `__init__.py` re-exporting the controller. |
| `esphome_device_builder/models/*.py` | Data classes (mashumaro) — pure shape, no logic |
| `esphome_device_builder/api/ws.py` | WebSocket dispatch |
| `esphome_device_builder/definitions/components.index.json` + `components/<id>.json` | Generated; do not hand-edit. Slim index loaded eagerly; per-id bodies hydrate lazily via `ComponentCatalog.get_body`. |
| `esphome_device_builder/definitions/boards.index.json` + `board_bodies/<id>.json` + `featured_components.index.json` | Generated; do not hand-edit. Slim board index + per-id lazy bodies (via `BoardCatalog._body_store`) + aggregated featured-components map (read once by the components controller's registry build). |
| `esphome_device_builder/definitions/boards/<id>/manifest.yaml` | Curated; hand-edited. The body directory is `board_bodies/` (separate from this manifests dir) so the body-swap rmtree can't trample the hand-curated source. |
| `esphome_device_builder/definitions/platform_capabilities.index.json` | Generated; do not hand-edit. esphome platform metadata the long-lived process reads instead of importing `esphome.components.*` (download routing, wifi-inference no-wifi sets, static download-types). Loaded via `load_platform_capabilities_index`. |
| `esphome_device_builder/definitions/migration_rules.index.json` | Generated; do not hand-edit. Direct `cv.rename_key` pairs and component-ALIAS key renames the sync discovered, each with its `since` / `removed_in` esphome window, folded as version-gated data-driven rules by `editor/migrate_config`. The artifact itself is backend-internal; the rules that fired reach the frontend as `changes` rows on the migrate reply. Loaded via `load_migration_rules_index`. |
| `esphome_device_builder/helper_cli.py` (`device-builder-helper`) | Subprocess for `get_download_types` on build-dir-dependent platforms (libretiny/nrf52), so the child imports `esphome.components.<X>`, not the dashboard process. |
| `script/update_board.py` | One-step contributor wrapper: regenerate one board's JSON (`sync_boards.py`) + validate (`validate_definitions.py`). Auto-detects the edited board, or takes an id. |
| `script/sync_boards.py` | Regenerates the split board catalog from the manifests; stamps the generating `esphome_version` into `boards.index.json`. Takes an optional board id to regenerate just one. Both modes guard installed `esphome` against that stamp; `--restamp` opts a full sync out to regenerate against a new esphome. |
| `script/sync_components.py` | Regenerates the component catalog + `platform_capabilities.index.json` + `migration_rules.index.json` |
| `script/check_catalog.py` | Smoke test for popular components |
| `script/check_import_time.py` | CI guard: fails if `import …device_builder` regresses past `script/import_time_budget.json` (e.g. a fresh eager `esphome.components.*` import) |
| `script/validate_definitions.py` | Lint board manifests |
| `docs/ARCHITECTURE.md` | Full architecture + deployment + CI overview |
| `docs/API.md` | Every WS command + payload shape + event |
| `docs/how_to_drive_editor.md` | Headless CDP + puppeteer walkthrough for driving the live dashboard editor (create wizard, recommended-add flow, save + validate) |

## Things not to do

- **Don't hand-edit `components.index.json` / `components/<id>.json`.**
  Regenerate via `script/sync_components.py`. CI runs the sync nightly
  and opens a PR — that's the intended update path.
- **Don't auto-merge catalog PRs.** Schema regressions and sync-script
  bugs both surface as PR diffs; a human gate catches them. The diff
  summary in the PR body is designed for fast review.
- **Don't add `Co-Authored-By: Claude` to commits** in this repo.
- **Don't bump the `esphome` dependency casually.** Dependabot ignores it
  for a reason — bumping needs a coordinated catalog re-sync against the
  matching schema version. The catalog-sync workflow owns the bump: its
  PR carries the regenerated catalog, the `esphome-constraints.txt` CI
  pin, and (on stable releases) the pyproject floor via
  `script/bump_esphome_floor.py`.
- **Don't reorder existing public methods** without a reason. The
  controllers' API surface is the de-facto public interface for the
  frontend.
