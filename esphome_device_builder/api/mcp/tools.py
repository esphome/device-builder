"""Device Builder's MCP tools: each wraps a WS command and returns a text result."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn

from ...constants import SECRETS_FILENAME, is_secrets_file
from ...controllers.automations.catalog import AUTOMATION_TYPES
from ...controllers.devices.helpers import (
    apply_text_edits,
    persist_if_unchanged,
    require_hash_unchanged,
    scanned_component_entries,
)
from ...controllers.firmware.follow import job_report
from ...helpers.ansi import plain_lines
from ...helpers.api import CollectingClient, CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.config_layout import is_device_config_name, resolved_rel
from ...helpers.text import text_hash
from ...mcp import (
    INTERNAL_ERROR,
    McpToolError,
    ToolRegistry,
    any_value,
    closed_object,
    open_object,
    prop,
)
from ...models import LOCATION_TYPES, ErrorCode

if TYPE_CHECKING:
    from ...controllers.devices import DevicesController
    from ...device_builder import DeviceBuilder
    from ...mcp.tools import ToolHandler

_MESSAGE_ID = "mcp"
# Share of Home Assistant's 10 s per-call budget a write tool may spend before answering
# with ``validation: null``; killing a timed-out run can add up to ``logs._REAP_TIMEOUT``.
_CALL_BUDGET = 8.0
_LOGGER = logging.getLogger(__name__)


def _translate(err: Exception) -> McpToolError | None:
    """Map a user-facing WS command error onto ``McpToolError``; anything else is internal."""
    if isinstance(err, CommandError):
        if err.code is ErrorCode.INTERNAL_ERROR:
            _LOGGER.error("MCP tool hit a server fault: %s", err.message, exc_info=err)
        return McpToolError(err.code.value, err.message)
    return None


TOOLS: ToolRegistry[DeviceBuilder] = ToolRegistry(translate=_translate)


def _tool(
    name: str,
    description: str,
    properties: dict[str, dict[str, Any]] | None = None,
    required: tuple[str, ...] = (),
    *,
    read_only: bool = False,
    reads_secrets: bool = False,
) -> Callable[[ToolHandler[DeviceBuilder]], ToolHandler[DeviceBuilder]]:
    """Register a tool; only a *reads_secrets* tool takes the secrets file as ``configuration``."""

    def register(handler: ToolHandler[DeviceBuilder]) -> ToolHandler[DeviceBuilder]:
        async def guarded(db: DeviceBuilder, args: dict[str, Any]) -> Any:
            await _check_configuration(db, args.get("configuration"), allow_secrets=reads_secrets)
            return await handler(db, args)

        TOOLS.tool(name, description, properties, required, read_only=read_only)(guarded)
        return guarded

    return register


_MAX_REFS = 50
_MAX_EDITS = 64
_CONFIGURATION = prop(
    "string", "Device YAML filename, e.g. 'living-room.yaml' (from list_devices)."
)
_PORT = prop("string", "'OTA' (default), a serial port, or an IP/hostname.")
_COMPONENT_ID = prop("string", "Catalog id, e.g. 'sensor.dht' or 'wifi'.")
_JOB_ID = prop("string", "Firmware job id returned by compile or install.")
_DEFAULT_TAIL_LINES = 50
_TAIL_LINES = prop(
    "integer",
    "Output lines to keep from the end.",
    minimum=0,
    maximum=1000,
    default=_DEFAULT_TAIL_LINES,
)
_LIMIT = prop("integer", "Max results.", minimum=1, maximum=100, default=20)
_EXPECTED_HASH = prop(
    "string",
    "The sha256 from get_config with with_hash; the write is refused with "
    "precondition_failed if the file changed since.",
)
_INCLUDE_ADVANCED = prop("boolean", "Include advanced and YAML-only fields.", default=False)


# The library has no oneOf or self reference, so which keys a kind takes and the
# nested trees are described; the WS handler stays the authority on both.
_LOCATION_PROPERTIES = {
    "kind": prop("string", "The location kind.", enum=list(LOCATION_TYPES)),
    "component_id": prop(
        "string",
        "component_on, component_action, light_effect: the component instance id, "
        "devices[].id from get_available_automations (not the catalog type in "
        "devices[].component_id).",
        minLength=1,
    ),
    "trigger": prop(
        "string",
        "device_on, component_on: the bare on_* YAML key, e.g. 'on_press'.",
        minLength=1,
    ),
    "index": prop(
        "integer",
        "interval, light_effect: list position; the current list length appends. "
        "device_on, component_on: only for a list-shaped handler, from list_automations.",
        minimum=0,
    ),
    "id": prop("string", "script: the script id.", minLength=1),
    "field": prop(
        "string",
        "component_action: the action-list field as a dot path from the instance, "
        "e.g. 'turn_on_action' or 'valves.0.set_action'.",
        minLength=1,
    ),
    "action_name": prop("string", "api_action: the action's name.", minLength=1),
}
_LOCATION = closed_object(
    _LOCATION_PROPERTIES,
    ("kind",),
    description="Where the automation lives: a location from list_automations, or a new one "
    "whose keys follow its kind.",
)
_LISTED_LOCATION = closed_object(
    _LOCATION_PROPERTIES,
    ("kind",),
    description="The automation's location as returned by list_automations.",
)
_CONDITION = closed_object(
    {
        "condition_id": prop("string", "Condition id from get_available_automations.", minLength=1),
        "params": open_object("The condition's fields, from get_automation_docs."),
        "children": prop(
            "array",
            "A combinator's sub-conditions, each shaped like this item.",
            items=open_object("A condition."),
        ),
    },
    ("condition_id",),
)
_ACTION = closed_object(
    {
        "action_id": prop(
            "string",
            "Action id from get_available_automations, e.g. 'light.turn_on'; an uncatalogued "
            "action needs unknown.",
            minLength=1,
        ),
        "params": open_object("The action's fields, from get_automation_docs."),
        "children": open_object(
            "Control flow branches: a branch name such as 'then' or 'else' mapped to a list "
            "of actions shaped like this item."
        ),
        "conditions": prop(
            "array", "The boolean gate of an if, while or wait_until.", items=_CONDITION
        ),
        "branches": prop(
            "array",
            "A choose action's ordered choices, each {conditions: [...], actions: [...]}; its "
            "default list is children.else.",
            items=open_object("A choose branch."),
        ),
        "unknown": prop(
            "boolean",
            "True for an uncatalogued action, such as an external component's: raw_body is "
            "written verbatim and params, children and conditions are not used.",
        ),
        "raw_body": any_value("The uncatalogued action's YAML body, verbatim."),
    },
    ("action_id",),
)
_AUTOMATION = closed_object(
    {
        "trigger_params": open_object(
            "The block's own keys: a trigger's fields; interval's interval period; script's "
            "mode and parameters; api_action's variables; for light_effect exactly one key, "
            "the effect id mapped to its params; nothing for component_action."
        ),
        "actions": prop("array", "The actions to run, in order.", items=_ACTION),
    },
    ("actions",),
    description="The automation tree; the location decides the trigger, so no trigger_id.",
)


@_tool(
    "list_devices",
    "List configured ESPHome devices with their online state, address and deployed "
    "firmware version. Scalar fields only; per-device lists such as loaded integrations "
    "come from get_config_components.",
    read_only=True,
)
async def _list_devices(db: DeviceBuilder, _args: dict[str, Any]) -> list[dict[str, Any]]:
    response = await _call(db, "devices/list")
    return [
        {k: v for k, v in device.to_flat_dict().items() if not isinstance(v, list)}
        for device in response.configured
    ]


@_tool(
    "get_config",
    "Read a device's YAML configuration, or secrets.yaml (its values then enter this "
    "conversation).",
    {
        "configuration": _CONFIGURATION,
        "with_hash": prop(
            "boolean",
            "Return {yaml, sha256} rather than the bare text; pass sha256 as expected_hash "
            "to update_config or edit_config.",
            default=False,
        ),
    },
    ("configuration",),
    reads_secrets=True,
    read_only=True,
)
async def _get_config(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    text = await _call(db, "devices/get_config", **_only(args, "configuration"))
    return {"yaml": text, "sha256": text_hash(text)} if args["with_hash"] else text


@_tool(
    "update_config",
    "Replace a device's YAML configuration with new content; prefer edit_config for a "
    "small change. Read it with get_config first, pass that text as expected or its "
    "sha256 as expected_hash, and change only what is needed; run validate_config or "
    "compile afterwards. Add or change an automation with upsert_automation instead. "
    "When version history is on, the previous text stays in it.",
    {
        "configuration": _CONFIGURATION,
        "content": prop("string", "The complete new YAML."),
        "expected": prop(
            "string",
            "The text get_config returned, verbatim; the write is refused with "
            "precondition_failed if the file changed since, so nothing is overwritten unseen.",
        ),
        "expected_hash": _EXPECTED_HASH,
    },
    ("configuration", "content"),
)
async def _update_config(db: DeviceBuilder, args: dict[str, Any]) -> str:
    configuration = args["configuration"]
    expected_hash = args.get("expected_hash")
    if ("expected" in args) == (expected_hash is not None):
        msg = "pass exactly one of expected and expected_hash, both from get_config"
        raise CommandError(ErrorCode.INVALID_ARGS, msg)
    if expected_hash is None:
        await _call(
            db, "devices/update_config", **_only(args, "configuration", "content", "expected")
        )
    else:
        await persist_if_unchanged(
            _devices(db),
            configuration,
            args["content"],
            expected=expected_hash,
            require=require_hash_unchanged,
            message=f"Edit {configuration}",
        )
    return f"Saved {configuration}"


@_tool(
    "edit_config",
    "Change part of a device's YAML configuration by exact text replacement, without "
    "sending the whole file. Read it with get_config with_hash first and pass the sha256 as "
    "expected_hash. Edits apply in order, each old_text must occur exactly once "
    "when its turn comes, and if any edit fails nothing is written. Run validate_config "
    "or compile afterwards. When version history is on, the previous text stays in it. "
    "Returns {sha256} of the saved text.",
    {
        "configuration": _CONFIGURATION,
        "edits": prop(
            "array",
            "The replacements, applied in order.",
            maxItems=_MAX_EDITS,
            items=closed_object(
                {
                    "old_text": prop(
                        "string",
                        "The exact text to replace, with enough context to be unique.",
                        minLength=1,
                    ),
                    "new_text": prop("string", "The text to put in its place; empty deletes."),
                },
                ("old_text", "new_text"),
            ),
        ),
        "expected_hash": _EXPECTED_HASH,
    },
    ("configuration", "edits", "expected_hash"),
)
async def _edit_config(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, str]:
    configuration = args["configuration"]
    if not args["edits"]:
        raise CommandError(ErrorCode.INVALID_ARGS, "edits must not be empty")

    def _rewrite(current: str) -> tuple[str, dict[str, str]]:
        require_hash_unchanged(current, args["expected_hash"], configuration)
        new_text = apply_text_edits(current, args["edits"], configuration)
        return new_text, {"sha256": text_hash(new_text)}

    return await _devices(db).rewrite_yaml(configuration, _rewrite, message=f"Edit {configuration}")


@_tool(
    "add_component",
    "Add a catalog component to a device config and save it. Use search_components to "
    "find the id and get_component for its fields.",
    {
        "configuration": _CONFIGURATION,
        "component_id": _COMPONENT_ID,
        "fields": open_object(
            "Config values keyed by field name; nested blocks are nested objects."
        ),
    },
    ("configuration", "component_id"),
)
async def _add_component(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    response = await _call(
        db, "devices/add_component", **_only(args, "configuration", "component_id", "fields")
    )
    return response.to_dict()


@_tool(
    "validate_config",
    "Validate a device config with esphome and return the last output lines (truncated "
    "says whether earlier lines were dropped; esphome's concealed values show as <removed>).",
    {"configuration": _CONFIGURATION, "tail_lines": _TAIL_LINES},
    ("configuration",),
    # Not read_only: esphome fetches the config's external components and runs their Python.
)
async def _validate_config(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    return await _validate(db, args["configuration"], args["tail_lines"])


@_tool(
    "compile",
    "Queue a firmware compile for a device. Returns a job id to poll with get_job.",
    {"configuration": _CONFIGURATION},
    ("configuration",),
)
async def _compile(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    job = await _call(db, "firmware/compile", **_only(args, "configuration"))
    return {"job_id": job.job_id, "status": job.status}


@_tool(
    "install",
    "Compile and install firmware on a device. Returns the compile job id and the "
    "dependent upload job id; poll both with get_job. An offline device gets the update "
    "queued for its next wake (deferred, upload_job_id null). A flash has no undo: the "
    "device runs whatever compiles, so read and validate the config first.",
    {
        "configuration": _CONFIGURATION,
        "port": _PORT,
    },
    ("configuration",),
)
async def _install(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    job = await _call(db, "firmware/install", **_only(args, "configuration", "port"))
    upload = None
    if (firmware := db.firmware) is not None:
        upload = next(firmware.state.dependents(job.job_id), None)
    if upload is None and not job.is_deferred_install:
        msg = f"install {job.job_id} was queued without its upload job"
        raise CommandError(ErrorCode.INTERNAL_ERROR, msg)
    return {
        "job_id": job.job_id,
        "status": job.status,
        "upload_job_id": upload.job_id if upload else None,
        "deferred": job.is_deferred_install,
    }


@_tool(
    "get_job",
    "Get a firmware job's status, progress, exit code and the last output lines.",
    {"job_id": _JOB_ID, "tail_lines": _TAIL_LINES},
    ("job_id",),
    read_only=True,
)
async def _get_job(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    job = await _call(db, "firmware/get_job", job_id=args["job_id"])
    if job is None:
        raise CommandError(ErrorCode.NOT_FOUND, f"Job not found: {args['job_id']}")
    return await job_report(job, tail_lines=args["tail_lines"])


@_tool(
    "cancel_job",
    "Cancel a queued or running firmware job. Returns the job's status right after the "
    "request: a queued job is cancelled at once, a running one is signalled and may still "
    "finish, so poll get_job for its final status. A null status means the job already "
    "left the retained history.",
    {"job_id": _JOB_ID},
    ("job_id",),
)
async def _cancel_job(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    await _call(db, "firmware/cancel", **_only(args, "job_id"))
    job = await _call(db, "firmware/get_job", job_id=args["job_id"])
    return {"job_id": args["job_id"], "status": job.status if job else None}


@_tool(
    "search_components",
    "Search the ESPHome component catalog by name or keyword. total above the number of "
    "rows returned means the query was capped; narrow it.",
    {
        "query": prop("string", "Search text."),
        "limit": _LIMIT,
    },
    ("query",),
    read_only=True,
)
async def _search_components(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    response = await _call(
        db, "components/get_components", query=args["query"], limit=args["limit"]
    )
    return {
        "total": response.total,
        "components": [entry.to_dict() for entry in response.components],
    }


@_tool(
    "get_component",
    "Get a component's documentation: description, docs URL and every config field with "
    "type, description, required flag and allowed values. default_value is what ESPHome "
    "uses when the key is absent; an omitted flag is false. Advanced and YAML-only fields "
    "are omitted unless include_advanced is true.",
    {
        "component_id": _COMPONENT_ID,
        "platform": prop(
            "string", "Target platform (esp32, esp8266, ...) to resolve platform defaults."
        ),
        "board_id": prop(
            "string",
            "Board id from search_boards; resolves the chip variant's defaults, which "
            "platform alone cannot.",
        ),
        "include_advanced": _INCLUDE_ADVANCED,
    },
    ("component_id",),
    read_only=True,
)
async def _get_component(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    component_id = args["component_id"]
    bodies = await _call(
        db,
        "components/get_component_bodies",
        component_ids=[component_id],
        platform=args.get("platform"),
        board_id=args.get("board_id"),
    )
    if component_id not in bodies:
        raise CommandError(ErrorCode.NOT_FOUND, f"Unknown component: {component_id}")
    return _visible(bodies[component_id].to_dict(), include_advanced=args["include_advanced"])


@_tool(
    "get_config_components",
    "List the catalog components a device config used as of its last scan (every save "
    "rescans), with a short description and docs URL for each. Call get_component for "
    "the fields of any of them.",
    {"configuration": _CONFIGURATION},
    ("configuration",),
    read_only=True,
)
async def _get_config_components(db: DeviceBuilder, args: dict[str, Any]) -> list[dict[str, Any]]:
    entries = scanned_component_entries(db, args["configuration"])
    return [entry.to_dict() for entry in entries]


@_tool(
    "search_boards",
    "Search the board catalog by name or chip; returns board ids for create_device. total "
    "above the number of rows returned means the query was capped; narrow it.",
    {
        "query": prop("string", "Search text, e.g. 'esp32-c3' or 'nodemcu'."),
        "limit": _LIMIT,
    },
    ("query",),
    read_only=True,
)
async def _search_boards(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    response = await _call(db, "boards/get_boards", query=args["query"], limit=args["limit"])
    return {"total": response.total, "boards": [b.to_dict() for b in response.boards]}


@_tool(
    "list_secret_names",
    "List the secret names defined in secrets.yaml. Reference one in YAML as '!secret <name>'.",
    read_only=True,
)
async def _list_secret_names(db: DeviceBuilder, _args: dict[str, Any]) -> Any:
    return await _call(db, "config/get_secrets")


@_tool(
    "set_secret",
    "Create one secret in secrets.yaml, the only way to change that file, or replace one "
    "with overwrite. Replacing is not recoverable: secrets.yaml is kept out of version "
    "history. Reference the secret in YAML as '!secret <name>'.",
    {
        "name": prop("string", "Secret name, e.g. 'wifi_password'."),
        "value": prop("string", "The secret value."),
        "overwrite": prop(
            "boolean", "Replace an existing value; the old one is lost.", default=False
        ),
    },
    ("name", "value"),
)
async def _set_secret(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    result = await _call(
        db,
        "config/set_secret",
        key=args["name"],
        value=args["value"],
        overwrite=args["overwrite"],
    )
    if not result["created"] and not args["overwrite"]:
        msg = f"{args['name']} already exists; pass overwrite to replace it"
        raise CommandError(ErrorCode.INVALID_ARGS, msg)
    return {"name": args["name"], "created": result["created"]}


@_tool(
    "create_device",
    "Create a new device YAML with the wizard. Wi-Fi is written as '!secret wifi_ssid' and "
    "'!secret wifi_password' (set them first with set_secret if list_secret_names lacks them); "
    "it takes no Wi-Fi arguments. Returns the new configuration filename.",
    {
        "name": prop("string", "Device name (its hostname), e.g. 'living-room-sensor'."),
        "friendly_name": prop("string", "Human readable name."),
        "board_id": prop("string", "Board id from search_boards, e.g. 'esp32dev'."),
    },
    ("name",),
)
async def _create_device(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    response = await _call(db, "devices/create", **_only(args, "name", "friendly_name", "board_id"))
    return response.to_dict()


@_tool(
    "list_automations",
    "List the automations a device config contains (scripts, intervals, api actions, "
    "on_* triggers, light effects) with their YAML, line range and location. Add or change "
    "one with upsert_automation; remove one with delete_automation.",
    {"configuration": _CONFIGURATION},
    ("configuration",),
    read_only=True,
)
async def _list_automations(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    rows = await _call(db, "automations/parse", **_only(args, "configuration"))
    # The decomposed tree serves the visual editor; the model edits the YAML.
    return [{k: v for k, v in row.items() if k != "automation"} for row in rows]


@_tool(
    "get_available_automations",
    "The triggers, actions, conditions, scripts and component instances this device's "
    "config makes available for automations, by id. Call this before upsert_automation: "
    "ESPHome has no automation block; a trigger is an on_* key under esphome (device level) "
    "or under the component entry it belongs to, and scripts and intervals are top-level "
    "script and interval lists. An omitted list is empty.",
    {"configuration": _CONFIGURATION},
    ("configuration",),
    read_only=True,
)
async def _get_available_automations(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    return await _call(db, "automations/get_available", **_only(args, "configuration"))


@_tool(
    "get_automation_docs",
    "Documentation for automation building blocks: the fields each trigger, action, condition, "
    "light effect or filter takes. An omitted flag is false; advanced and YAML-only fields are "
    "omitted unless include_advanced is true.",
    {
        "refs": prop(
            "array",
            "Building blocks to document.",
            maxItems=_MAX_REFS,
            items=closed_object(
                {
                    "type": prop("string", "The building block kind.", enum=list(AUTOMATION_TYPES)),
                    "id": prop(
                        "string",
                        "Its id from get_available_automations, e.g. 'light.turn_on'.",
                        minLength=1,
                    ),
                },
                ("type", "id"),
            ),
        ),
        "include_advanced": _INCLUDE_ADVANCED,
    },
    ("refs",),
    read_only=True,
)
async def _get_automation_docs(db: DeviceBuilder, args: dict[str, Any]) -> Any:
    keys = [f"{ref['type']}/{ref['id']}" for ref in args["refs"]]
    bodies: dict[str, Any] = {}
    refs = args["refs"]
    while refs:
        page = await _call(db, "automations/get_bodies", refs=refs)
        bodies.update(page["bodies"])
        refs = page["remaining"]
    if missing := [key for key in keys if key not in bodies]:
        raise CommandError(ErrorCode.NOT_FOUND, f"Unknown automation refs: {', '.join(missing)}")
    return _visible(bodies, include_advanced=args["include_advanced"])


@_tool(
    "upsert_automation",
    "Insert or replace one automation in a device config and save it; the backend renders "
    "the YAML in the right place, so never splice YAML by hand. An insert must not replace "
    "existing YAML; to replace, pass the automation's raw_yaml from list_automations as "
    "expected. The tool checks the shape, not the fields: esphome does that, and the reply's "
    "validation is the validate_config result for the saved file; when validation is null "
    "the run did not finish inside the call budget, so run validate_config. Repair what "
    "esphome reports by replacing the automation, with expected from a fresh "
    "list_automations.",
    {
        "configuration": _CONFIGURATION,
        "location": _LOCATION,
        "automation": _AUTOMATION,
        "expected": prop(
            "string",
            "When replacing: the automation's raw_yaml exactly as list_automations returned it.",
        ),
    },
    ("configuration", "location", "automation"),
)
async def _upsert_automation(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    return await _saved_write(
        db,
        "automations/upsert",
        **_only(args, "configuration", "location", "automation", "expected"),
    )


@_tool(
    "delete_automation",
    "Remove one automation from a device config and save it; pass the location and raw_yaml "
    "from list_automations. A location is positional, so the delete is refused with "
    "precondition_failed if the automation changed or moved since it was listed. The "
    "reply's validation is as on upsert_automation.",
    {
        "configuration": _CONFIGURATION,
        "location": _LISTED_LOCATION,
        "expected": prop(
            "string", "The automation's raw_yaml exactly as list_automations returned it."
        ),
    },
    ("configuration", "location", "expected"),
)
async def _delete_automation(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    return await _saved_write(
        db, "automations/delete", **_only(args, "configuration", "location", "expected")
    )


async def _call(
    db: DeviceBuilder, command: str, *, client: CollectingClient | None = None, **args: Any
) -> Any:
    """Invoke a WS command handler; *client* receives any stream frames."""
    handler = db.command_handlers.get(command)
    if handler is None:
        raise CommandError(ErrorCode.UNAVAILABLE, f"{command} is not available")
    return await handler(client=client or CollectingClient(), message_id=_MESSAGE_ID, **args)


async def _validate(db: DeviceBuilder, configuration: str, tail: int) -> dict[str, Any]:
    """Run ``devices/validate`` and shape its stream as the validate_config reply."""
    client = CollectingClient(tail=tail)
    await _call(
        db, "devices/validate", client=client, configuration=configuration, show_secrets=False
    )
    if (result := client.result) is None:
        _LOGGER.error("MCP validate of %s produced no result frame", configuration)
        raise McpToolError(INTERNAL_ERROR, "Validation produced no result")
    return {
        "success": result["success"],
        "exit_code": result["code"],
        "output": plain_lines(list(client.output)),
        "truncated": client.truncated,
    }


async def _saved_write(
    db: DeviceBuilder, command: str, *, configuration: str, **args: Any
) -> dict[str, Any]:
    """Run a saving automation write, then append its bounded validate verdict."""
    deadline = asyncio.get_running_loop().time() + _CALL_BUDGET
    result = await _call(db, command, save=True, configuration=configuration, **args)
    return {
        "configuration": configuration,
        "yaml_diff": result["yaml_diff"],
        "validation": await _validate_by(db, configuration, deadline),
    }


async def _validate_by(
    db: DeviceBuilder, configuration: str, deadline: float
) -> dict[str, Any] | None:
    """Return *configuration*'s validate_config reply, ``None`` past *deadline* or on error."""
    try:
        async with asyncio.timeout_at(deadline):
            return await _validate(db, configuration, _DEFAULT_TAIL_LINES)
    except TimeoutError:
        _LOGGER.info(
            "MCP validate of %s ran past the %.0fs call budget; left to validate_config",
            configuration,
            _CALL_BUDGET,
        )
    except (CommandError, McpToolError) as err:
        _LOGGER.warning("MCP validate of %s skipped: %s", configuration, err)
    except Exception:
        _LOGGER.exception("MCP validate of %s failed after the write", configuration)
    return None


def _devices(db: DeviceBuilder) -> DevicesController:
    """Return the devices controller, or raise ``UNAVAILABLE``."""
    if db.devices is None:
        raise CommandError(ErrorCode.UNAVAILABLE, "Devices are not loaded")
    return db.devices


def _only(args: dict[str, Any], *names: str) -> dict[str, Any]:
    """Return the *names* present in *args*: a tool forwards only what it names."""
    return {name: args[name] for name in names if name in args}


async def _check_configuration(
    db: DeviceBuilder, configuration: str | None, *, allow_secrets: bool
) -> None:
    """
    Refuse a non-device name and, unless *allow_secrets*, the secrets file in any spelling.

    The name must be a device's both as spelled and as it resolves, so a symlink below
    ``devices/`` can't reach a secrets file, ``archive/`` or a package.
    """
    if configuration is None:
        return
    if is_secrets_file(configuration):
        # Only the bare canonical name reads the file, the one set_secret writes.
        if allow_secrets and configuration == SECRETS_FILENAME:
            return
        raise CommandError(
            ErrorCode.INVALID_ARGS,
            "secrets.yaml is read with get_config and changed with set_secret",
        )
    if not is_device_config_name(configuration):
        _refuse_configuration()
    target = await run_in_executor(resolved_rel, db.settings.config_dir, configuration)
    if target is None or not is_device_config_name(target):
        _refuse_configuration()


def _refuse_configuration() -> NoReturn:
    raise CommandError(ErrorCode.INVALID_ARGS, "configuration must be a device .yaml filename")


def _visible(value: Any, *, include_advanced: bool) -> Any:
    """Drop advanced and hidden config entries recursively unless *include_advanced*."""
    if include_advanced:
        return value
    if isinstance(value, list):
        return [_visible(item, include_advanced=False) for item in value]
    if not isinstance(value, dict):
        return value
    if isinstance(value.get("config_entries"), list):
        value = value | {
            "config_entries": [
                entry
                for entry in value["config_entries"]
                if not (entry.get("hidden") or entry.get("advanced"))
            ]
        }
    return {k: _visible(v, include_advanced=False) for k, v in value.items()}
