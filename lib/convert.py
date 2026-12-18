import copy
import json
import os
import re
import subprocess
import sys
import tempfile
from typing import Any, BinaryIO, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import hooks

MAX_PIPELINE_BYTES = 10 * 1024 * 1024
SCP_RE = re.compile(r"^(?:([^@:/]+)@)?([^:/]+):(.+)$")
NON_COMMAND_KINDS = frozenset({"wait", "waiter", "block", "input", "trigger", "group"})
COMMAND_KEYS = frozenset({"command", "commands", "script", "plugins", "plugin"})

HELP_TEXT = """Usage: smartqueue convert [input] [output]

Reads a Buildkite pipeline from [input] (default: '-' / stdin), appends the
SmartQueue plugin to eligible command steps, and writes the result to [output]
(default: '-' / stdout).

Examples:
  smartqueue convert pipeline.yaml pipeline2.yaml
  smartqueue convert pipeline.yaml | buildkite-agent pipeline upload
  ./gen.sh | smartqueue convert | buildkite-agent pipeline upload
  ./gen.sh | smartqueue convert - pipeline2.yaml

If conversion fails, the original input is written unchanged (exit 0) with a
diagnostic line on stderr. Missing or unreadable input files and unwritable
output paths return a non-zero exit code.
"""


class _ConvertSkip(Exception):
    def __init__(
        self,
        reason: str,
        detail: str,
        exit_code: Optional[int] = None,
        exc: Optional[BaseException] = None,
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.exit_code = exit_code
        self.exc = exc


def has_pinned_ref(source: str) -> bool:
    if "#" not in source:
        return False
    base, ref = source.split("#", 1)
    return bool(base.strip() and ref.strip() and not any(c.isspace() for c in ref))


def has_source_credentials(source: str) -> bool:
    base = source.split("#", 1)[0].strip()
    if "://" in base:
        p = urlsplit(base)
        return bool(p.password or (p.scheme in ("http", "https") and p.username))
    m = SCP_RE.match(base)
    return bool(m and m.group(1) and ":" in m.group(1))


def canonical_plugin_repo(source: str) -> Optional[Tuple[str, str, str]]:
    """Normalize shorthand and full Git URLs to (host, owner, repo) for deduping."""
    base = source.split("#", 1)[0].strip().rstrip("/")
    if not base:
        return None
    if "://" in base:
        p = urlsplit(base)
        segs = [s for s in p.path.split("/") if s]
        if not p.hostname or len(segs) < 2:
            return None
        return (p.hostname.lower(), "/".join(segs[:-1]).lower(), hooks.norm_repo_name(segs[-1]))
    m = SCP_RE.match(base)
    if m:
        segs = [s for s in m.group(3).split("/") if s]
        if len(segs) < 2:
            return None
        return (m.group(2).lower(), "/".join(segs[:-1]).lower(), hooks.norm_repo_name(segs[-1]))
    segs = [s for s in base.split("/") if s]
    if len(segs) == 1:
        return ("github.com", "buildkite-plugins", hooks.norm_repo_name(segs[0]))
    if len(segs) == 2 and "." not in segs[0]:
        return ("github.com", segs[0].lower(), hooks.norm_repo_name(segs[1]))
    if len(segs) >= 3 and "." in segs[0]:
        return (segs[0].lower(), "/".join(segs[1:-1]).lower(), hooks.norm_repo_name(segs[-1]))
    return None


def _resolve_target_plugin_source(env: Dict[str, str], plugin_index: Optional[int]) -> str:
    raw_plugins = env.get("BUILDKITE_PLUGINS", "").strip()
    if not raw_plugins:
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "BUILDKITE_PLUGINS is not set")
    try:
        items = json.loads(raw_plugins)
    except ValueError as exc:
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "BUILDKITE_PLUGINS contains invalid JSON", exc=exc)
    if not isinstance(items, list):
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "BUILDKITE_PLUGINS is not a list")

    idx = plugin_index
    if idx is None and env.get("BUILDKITE_PLUGIN_NAME", "").strip():
        idx = hooks.resolve_current_plugin_index(env)
    if idx is None or not (0 <= idx < len(items)):
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "plugin entry index could not be resolved")

    pair = hooks.extract_plugin_entry(items[idx])
    if not pair:
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "plugin entry format is invalid")
    src = pair[0]
    if has_source_credentials(src):
        raise _ConvertSkip("SOURCE_CREDENTIALS", "plugin source URL contains embedded credentials")
    if not has_pinned_ref(src):
        raise _ConvertSkip("REF_MISSING", "plugin source has no pinned tag or commit ref")
    if not canonical_plugin_repo(src):
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "plugin repository path could not be normalized")
    return src


def _parser_env(env: Dict[str, str]) -> Dict[str, str]:
    """Strip signing and mode overrides so dry-run YAML parsing never hits KMS."""
    blocked = {
        "BUILDKITE_AGENT_AWS_KMS_KEY",
        "BUILDKITE_AGENT_GCP_KMS_KEY",
        "BUILDKITE_AGENT_DEBUG_SIGNING",
        "BUILDKITE_AGENT_DEBUG",
        "BUILDKITE_PIPELINE_UPLOAD_DRY_RUN",
        "BUILDKITE_PIPELINE_UPLOAD_DRY_RUN_FORMAT",
        "BUILDKITE_PIPELINE_NO_INTERPOLATION",
        "BUILDKITE_PIPELINE_REPLACE",
    }
    return {
        k: v
        for k, v in env.items()
        if k not in blocked
        and not k.startswith(("BUILDKITE_AGENT_JWKS_", "BUILDKITE_AGENT_SIGNING_"))
    }


def decode_json_stream(raw_bytes: bytes) -> List[Dict[str, Any]]:
    """Decode one or more concatenated JSON pipeline objects."""
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise _ConvertSkip("JSON_INCOMPLETE", "pipeline output is not valid UTF-8", exc=exc)

    decoder = json.JSONDecoder()
    docs: List[Dict[str, Any]] = []
    idx, length = 0, len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            obj, idx = decoder.raw_decode(text, idx)
        except ValueError as exc:
            raise _ConvertSkip("JSON_INCOMPLETE", "incomplete JSON object in pipeline stream", exc=exc)
        if not isinstance(obj, dict) or not isinstance(obj.get("steps"), list):
            raise _ConvertSkip("JSON_INCOMPLETE", "pipeline document must be an object with a steps list")
        docs.append(obj)

    if not docs:
        raise _ConvertSkip("JSON_INCOMPLETE", "empty pipeline document stream")
    return docs


def _parse_pipeline_bytes(raw_bytes: bytes, env: Dict[str, str], agent_bin: str) -> List[Dict[str, Any]]:
    try:
        return decode_json_stream(raw_bytes)
    except _ConvertSkip:
        pass

    try:
        proc = subprocess.run(
            [agent_bin, "pipeline", "upload", "--dry-run", "--format", "json", "--no-interpolation"],
            input=raw_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_parser_env(env),
            timeout=30.0,
            check=False,
        )
    except FileNotFoundError as exc:
        raise _ConvertSkip("AGENT_UNAVAILABLE", "buildkite-agent binary not found", exc=exc)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _ConvertSkip("PRECONVERT_FAILED", "buildkite-agent dry-run failed", exc=exc)

    if proc.returncode != 0:
        raise _ConvertSkip("PRECONVERT_FAILED", "buildkite-agent dry-run exited non-zero", exit_code=max(0, proc.returncode))
    return decode_json_stream(proc.stdout)


def _is_command_step(step: Dict[str, Any]) -> bool:
    if any(k in step for k in NON_COMMAND_KINDS) or step.get("type") in NON_COMMAND_KINDS:
        return False
    return any(k in step for k in COMMAND_KEYS)


def _iter_command_steps(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    for item in doc["steps"]:
        if isinstance(item, str):
            continue
        if not isinstance(item, dict):
            raise _ConvertSkip("JSON_INCOMPLETE", "step entry must be an object or string")
        if "group" in item or item.get("type") == "group":
            gsteps = item.get("steps")
            if not isinstance(gsteps, list):
                raise _ConvertSkip("JSON_INCOMPLETE", "group step is missing steps list")
            for sub in gsteps:
                if isinstance(sub, str):
                    continue
                if not isinstance(sub, dict):
                    raise _ConvertSkip("JSON_INCOMPLETE", "grouped step entry must be an object or string")
                if _is_command_step(sub):
                    steps.append(sub)
        elif _is_command_step(item):
            steps.append(item)
    return steps


def transform_documents(docs: List[Dict[str, Any]], target_source: str) -> List[Dict[str, Any]]:
    target_repo = canonical_plugin_repo(target_source)
    if target_repo is None:
        raise _ConvertSkip("SOURCE_AMBIGUOUS", "target plugin repository could not be parsed")

    out_docs = copy.deepcopy(docs)
    processed = injected = skipped = 0

    for doc_idx, doc in enumerate(out_docs, start=1):
        for step_idx, step in enumerate(_iter_command_steps(doc), start=1):
            processed += 1

            has_s, has_p = "plugin" in step, "plugins" in step
            if has_s and has_p:
                skipped += 1
                hooks.diag("transform", reason="PLUGIN_UNPARSEABLE", detail="step defines both plugin and plugins", document_index=doc_idx, step_index=step_idx)
                continue

            raw_plugins = step["plugin"] if has_s else (step["plugins"] if has_p else None)
            if raw_plugins is None:
                raw_list = []
            elif has_s:
                raw_list = [raw_plugins]
            elif isinstance(raw_plugins, dict):
                raw_list = [{k: v} for k, v in raw_plugins.items()]
            elif isinstance(raw_plugins, list):
                raw_list = raw_plugins
            else:
                skipped += 1
                hooks.diag("transform", reason="PLUGIN_UNPARSEABLE", detail="plugins field must be a list or map", document_index=doc_idx, step_index=step_idx)
                continue

            already_present = False
            unparseable = False
            for entry in raw_list:
                pair = hooks.extract_plugin_entry(entry)
                if pair is None:
                    unparseable = True
                    break
                if canonical_plugin_repo(pair[0]) == target_repo:
                    already_present = True
            if unparseable:
                skipped += 1
                hooks.diag("transform", reason="PLUGIN_UNPARSEABLE", detail="existing plugin entry could not be parsed", document_index=doc_idx, step_index=step_idx)
                continue
            if already_present:
                skipped += 1
                continue

            new_entry = {target_source: {"auto-injected": True}}
            if has_s:
                first = step.pop("plugin")
                step["plugins"] = ([{first.strip(): None} if isinstance(first, str) else first] if first is not None else []) + [new_entry]
            elif isinstance(raw_plugins, list):
                step["plugins"].append(new_entry)
            else:
                step["plugins"] = raw_list + [new_entry]
            injected += 1

    hooks.diag("transform", documents=len(out_docs), processed=processed, injected=injected, skipped=skipped)
    return out_docs


def encode_multi_doc_stream(docs: List[Dict[str, Any]]) -> bytes:
    if len(docs) == 1:
        return (json.dumps(docs[0], ensure_ascii=False) + "\n").encode("utf-8")
    return "".join(f"---\n{json.dumps(doc, ensure_ascii=False)}\n" for doc in docs).encode("utf-8")


def _read_input(input_spec: str, stdin_stream: BinaryIO) -> bytes:
    if input_spec == "-":
        data = stdin_stream.read(MAX_PIPELINE_BYTES + 1)
    else:
        if os.stat(input_spec).st_size > MAX_PIPELINE_BYTES:
            raise OverflowError("pipeline exceeds size limit")
        with open(input_spec, "rb") as fh:
            data = fh.read(MAX_PIPELINE_BYTES + 1)
    if len(data) > MAX_PIPELINE_BYTES:
        raise OverflowError("pipeline exceeds size limit")
    return data


def _write_output(output_spec: str, data: bytes, stdout_stream: BinaryIO) -> None:
    if output_spec == "-":
        stdout_stream.write(data)
        stdout_stream.flush()
        return

    out_dir = os.path.dirname(os.path.abspath(output_spec)) or "."
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".smartqueue-", dir=out_dir)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, output_spec)
    except OSError:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def main(
    argv: List[str],
    env: Optional[Dict[str, str]] = None,
    stdin_stream: Optional[BinaryIO] = None,
    stdout_stream: Optional[BinaryIO] = None,
    agent_bin: str = "buildkite-agent",
) -> int:
    cur_env = dict(os.environ) if env is None else env
    in_stream = sys.stdin.buffer if stdin_stream is None else stdin_stream
    out_stream = sys.stdout.buffer if stdout_stream is None else stdout_stream

    if not argv or argv[0] in ("-h", "--help"):
        out_stream.write(HELP_TEXT.encode("utf-8"))
        out_stream.flush()
        return 0
    if argv[0] != "convert":
        hooks.diag("convert", reason="OPTION_UNSUPPORTED", detail="unknown subcommand", exit_code=2)
        sys.stderr.write("Usage: smartqueue convert [input] [output]\n")
        return 2

    rest = argv[1:]
    if any(a in ("-h", "--help") for a in rest):
        out_stream.write(HELP_TEXT.encode("utf-8"))
        out_stream.flush()
        return 0
    if len(rest) > 2 or any(a.startswith("-") and a != "-" for a in rest):
        hooks.diag("convert", reason="OPTION_UNSUPPORTED", detail="invalid CLI options", exit_code=2)
        sys.stderr.write("Usage: smartqueue convert [input] [output]\n")
        return 2

    input_spec = rest[0] if len(rest) >= 1 else "-"
    output_spec = rest[1] if len(rest) == 2 else "-"

    plugin_index = hooks.mark_convert_attempt(cur_env)

    try:
        raw_bytes = _read_input(input_spec, in_stream)
    except OverflowError:
        hooks.diag("convert", reason="INPUT_TOO_LARGE", detail="pipeline exceeds size limit", exit_code=1)
        return 1
    except OSError as exc:
        hooks.diag("convert", reason="INPUT_UNREADABLE", detail="failed to read pipeline input", exc=exc, exit_code=1)
        return 1

    try:
        target = _resolve_target_plugin_source(cur_env, plugin_index)
        docs = _parse_pipeline_bytes(raw_bytes, cur_env, agent_bin)
        payload = encode_multi_doc_stream(transform_documents(docs, target))
    except _ConvertSkip as skip:
        hooks.diag("transform", reason=skip.reason, detail=f"{skip.detail}; passing input through unchanged", exit_code=skip.exit_code, exc=skip.exc)
        payload = raw_bytes
    except Exception as exc:
        # Never hand an empty pipeline to the upload; fall back to the original bytes.
        hooks.diag("transform", reason="INTERNAL_ERROR", detail="unexpected error; passing input through unchanged", exc=exc)
        payload = raw_bytes

    try:
        _write_output(output_spec, payload, out_stream)
        return 0
    except OSError as exc:
        hooks.diag("convert", reason="OUTPUT_UNWRITABLE", detail="failed to write pipeline output", exc=exc, exit_code=1)
        return 1


def run_cli(argv: List[str]) -> int:
    try:
        return main(argv)
    except SystemExit:
        raise
    except BaseException as exc:
        hooks.diag("convert", reason="INTERNAL_ERROR", detail="unhandled exception in CLI", exc=exc, exit_code=1)
        return 1
