"""Generic traces, `tool-trace/1` (`contracts/tool-trace-1/`; `docs/design.md`, section 5, "Generic traces"): one entry per tool call, for any tool.

An entry holds `step` (the number, from 1, of the agent's step that made the call: a model turn, a plan step), `tool`, `arguments` (an object), `status` (`ok` or `error`), `duration_ms` (null when unknown) and `result`, any JSON value. The kit records each entry under `Options`:

- a size limit per entry, `entry_bytes`, measured on the entry's canonical JSON (`canonical`): an entry over it has its `result`, then its `arguments`, replaced by the longest prefix of their JSON text that fits, and says so: `truncated` lists the fields cut, and `<field>_sha256` and `<field>_bytes` name the full value;
- `results`: `content` (the default) keeps each result, as before; `hash` keeps only `result_sha256` and `result_bytes`.

The SQL traces of `scripted-tools`, `live-tools` and `inspect-tools` are a special case: each of their tool calls is recorded as an entry, carried by the pair of Hypotrail steps `tool_call` and `tool_result` (`pair`) with the SQL tool's own ids. An export maps every entry that has no `kind`, such as an external assistant's, to the same pair (`to_steps`), so that Hypotrail's `import agent` reads Hypotrail's step vocabulary; `entries` reads the entries back from the steps."""

import hashlib
import json
import math
from dataclasses import dataclass

from agentkit.cases import WorkloadError

SCHEMA = "tool-trace/1"
CONTENT, HASH = "content", "hash"
MODES = (CONTENT, HASH)
OK, ERROR = "ok", "error"
STATUSES = (OK, ERROR)
# Large enough that no SQL entry of the tool-using adapters is cut (their results hold at most 64 KiB of rows): by default a trace is the same as before.
DEFAULT_ENTRY_BYTES = 256 * 1024
# Room for an entry's other fields, its digests and its flag, whatever is cut.
MIN_ENTRY_BYTES = 1024
MAX_TOOL_LENGTH = 256
REQUIRED = ("step", "tool", "arguments", "status", "duration_ms")
DIGESTS = ("result_sha256", "result_bytes", "arguments_sha256", "arguments_bytes")
KEYS = frozenset({*REQUIRED, "result", *DIGESTS, "truncated"})
CUT = ("result", "arguments")
# The `tool_error` an export gives the `tool_result` of a generic entry whose status is `error`: Inspect's type for an error it does not name, which Hypotrail reads as a failed call.
GENERIC_TOOL_ERROR = {"type": "unknown"}
NATIVE_ID = "trace-{}"


class TraceError(WorkloadError):
    """Trace options the kit cannot apply: invalid input, refused before anything is recorded."""


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class Options:
    results: str = CONTENT
    entry_bytes: int = DEFAULT_ENTRY_BYTES

    def __post_init__(self):
        if self.results not in MODES:
            raise TraceError(f"--trace-results is {' or '.join(MODES)}")
        if not _count(self.entry_bytes) or self.entry_bytes < MIN_ENTRY_BYTES:
            raise TraceError(f"--trace-entry-bytes is a whole number of bytes, at least {MIN_ENTRY_BYTES}")

    def settings(self) -> dict:
        """What a run declares of these options: nothing for the defaults, so that a run's settings are the same as before."""
        declared = {}
        if self.results != CONTENT:
            declared["trace_results"] = self.results
        if self.entry_bytes != DEFAULT_ENTRY_BYTES:
            declared["trace_entry_bytes"] = self.entry_bytes
        return declared


def canonical(value) -> bytes:
    """The UTF-8 bytes of `value`'s canonical JSON: keys sorted, no space, no ASCII escape. A digest and a size are taken of them.

    It never fails on what a tool of the kit's own loop can return: a non-finite number (SQLite's `inf`) is written `Infinity` and a lone surrogate passed through, as the trace records them. An external assistant's entry holds neither (`check_entry`)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8", "surrogatepass")


def size(entry: dict) -> int:
    return len(canonical(entry))


def _cut(entry: dict, field: str, limit: int) -> None:
    """Replaces `entry[field]` by the longest prefix of its JSON text with which the entry fits `limit`, the field flagged and its full value named."""
    flagged = entry.get("truncated", [])
    if field in flagged:
        text = entry[field]  # already a prefix: its digest and size name the full value
    else:
        data = canonical(entry[field])
        text = data.decode("utf-8")
        entry[f"{field}_sha256"] = hashlib.sha256(data).hexdigest()
        entry[f"{field}_bytes"] = len(data)
        entry["truncated"] = [*flagged, field]
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        entry[field] = text[:middle]
        if size(entry) <= limit:
            low = middle
        else:
            high = middle - 1
    entry[field] = text[:low]


def record(entry: dict, options: Options) -> dict:
    """The entry as the kit records it under `options`; `entry` is not changed. It fits `options.entry_bytes` unless its other fields alone do not."""
    recorded = dict(entry)
    if options.results == HASH and "result" in recorded:
        flagged = recorded.get("truncated", [])
        if "result" in flagged:
            # A prefix: its digest and size already name the full result.
            del recorded["result"]
            rest = [field for field in flagged if field != "result"]
            if rest:
                recorded["truncated"] = rest
            else:
                del recorded["truncated"]
        else:
            data = canonical(recorded.pop("result"))
            recorded["result_sha256"] = hashlib.sha256(data).hexdigest()
            recorded["result_bytes"] = len(data)
    for field in CUT:
        if size(recorded) <= options.entry_bytes:
            break
        if field in recorded:
            _cut(recorded, field, options.entry_bytes)
    return recorded


def _sha256(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def check_entry(entry) -> str | None:
    """Why `entry` is not a `tool-trace/1` entry, or None: the rules of `entry.schema.json`, with the standard library."""
    if not isinstance(entry, dict):
        return "is not an object"
    unknown = sorted(set(entry) - KEYS)
    if unknown:
        return f"has keys tool-trace/1 does not hold: {', '.join(unknown)}"
    missing = [name for name in REQUIRED if name not in entry]
    if missing:
        return f"has no {', '.join(missing)}"
    if not _count(entry["step"]) or entry["step"] < 1:
        return "has a step that is not a whole number from 1"
    if not isinstance(entry["tool"], str) or not 1 <= len(entry["tool"]) <= MAX_TOOL_LENGTH:
        return f"has a tool that is not a name of 1 to {MAX_TOOL_LENGTH} characters"
    if entry["status"] not in STATUSES:
        return "has a status that is not ok or error"
    duration = entry["duration_ms"]
    if not (duration is None or (isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration) and duration >= 0)):
        return "has a duration_ms that is not a non-negative number or null"
    flagged = entry.get("truncated", [])
    if "truncated" in entry and (not isinstance(flagged, list) or not flagged or not all(isinstance(field, str) for field in flagged) or len(set(flagged)) != len(flagged) or not set(flagged) <= set(CUT)):
        return "has a truncated that is not a list of arguments and result, each once"
    for name in DIGESTS:
        if name in entry and not (_sha256(entry[name]) if name.endswith("_sha256") else _count(entry[name])):
            return f"has a {name} that is not {'a SHA-256' if name.endswith('_sha256') else 'a size in bytes'}"
    named = {field: f"{field}_sha256" in entry and f"{field}_bytes" in entry for field in CUT}
    some = {field: f"{field}_sha256" in entry or f"{field}_bytes" in entry for field in CUT}
    if "arguments" in flagged:
        if not isinstance(entry["arguments"], str) or not named["arguments"]:
            return "has cut arguments without their prefix text, SHA-256 and size"
    elif not isinstance(entry["arguments"], dict) or some["arguments"]:
        return "has arguments that are not an object, or a digest of arguments it did not cut"
    if "result" in flagged:
        if not isinstance(entry.get("result"), str) or not named["result"]:
            return "has a cut result without its prefix text, SHA-256 and size"
    elif "result" in entry:
        if some["result"]:
            return "has both a result and its digest"
    elif not named["result"]:
        return "has neither a result nor its SHA-256 and size"
    try:
        # Strict JSON in UTF-8: no NaN or Infinity, no lone surrogate, nothing JSON cannot write.
        json.dumps(entry, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        return f"holds a value strict JSON cannot write: {type(error).__name__}"
    return None


def pair(entry: dict, native_tool_call_id: str, app_tool_call_id: str | None = None, tool_error: dict | None = None) -> tuple[dict, dict]:
    """The entry as Hypotrail's steps: a `tool_call` (`function`, `arguments`) and its `tool_result` (`result`, null when only its digest is kept, `tool_error`), which also holds the entry's `step`, `tool`, `status`, `duration_ms`, digests and `truncated`."""
    call = {"kind": "tool_call", "native_tool_call_id": native_tool_call_id, "function": entry["tool"], "arguments": entry["arguments"]}
    for name in ("arguments_sha256", "arguments_bytes"):
        if name in entry:
            call[name] = entry[name]
    result = {
        "kind": "tool_result", "native_tool_call_id": native_tool_call_id, "app_tool_call_id": app_tool_call_id,
        "result": entry.get("result"), "tool_error": tool_error,
        "step": entry["step"], "tool": entry["tool"], "status": entry["status"], "duration_ms": entry["duration_ms"],
    }
    for name in ("result_sha256", "result_bytes", "truncated"):
        if name in entry:
            result[name] = entry[name]
    return call, result


def to_steps(trace: list) -> list:
    """What an export writes for a recorded trace: each generic entry (an object without `kind`) as its `tool_call` and `tool_result`, numbered `trace-<n>` by its position in the trace, its `tool_error` `{"type": "unknown"}` when its status is `error`; every step with a `kind` as it is."""
    steps = []
    for position, item in enumerate(trace, start=1):
        if isinstance(item, dict) and "kind" not in item:
            steps.extend(pair(item, NATIVE_ID.format(position), None, None if item.get("status") == OK else dict(GENERIC_TOOL_ERROR)))
        else:
            steps.append(item)
    return steps


def entries(steps: list) -> list[dict]:
    """The generic entries a trace of Hypotrail steps holds: one per `tool_result` with a `status`, with the `arguments` of its `tool_call`."""
    calls = {}
    found = []
    for step in steps:
        if step.get("kind") == "tool_call":
            calls[step.get("native_tool_call_id")] = step
        elif step.get("kind") == "tool_result" and "status" in step:
            call = calls.get(step.get("native_tool_call_id"), {})
            entry = {name: step[name] for name in ("step", "tool")} | {"arguments": call.get("arguments"), "status": step["status"], "duration_ms": step["duration_ms"]}
            if "result_sha256" not in step or "result" in step.get("truncated", []):
                entry["result"] = step["result"]
            for name in ("result_sha256", "result_bytes"):
                if name in step:
                    entry[name] = step[name]
            for name in ("arguments_sha256", "arguments_bytes"):
                if name in call:
                    entry[name] = call[name]
            if "truncated" in step:
                entry["truncated"] = step["truncated"]
            found.append(entry)
    return found
