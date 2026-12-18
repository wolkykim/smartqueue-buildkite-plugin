import hashlib
import html
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

MIB = 1024 ** 2
GIB = 1024 ** 3
MAX_LABEL_LEN = 40
_LABEL_TOKEN_RE = re.compile(r":[a-zA-Z0-9_+-]+:|.(?:[\ufe0e\ufe0f\U0001f3fb-\U0001f3ff]|\u200d.)*")


class DiskEvaluation(NamedTuple):
    available: bool
    total_bytes: Optional[int]
    used_bytes: Optional[int]
    usage_pct: Optional[float]
    delta_bytes: Optional[int]


def safe_exc_summary(exc: BaseException) -> str:
    """Summarize an exception by class and OS errno text without exposing paths or args."""
    name = type(exc).__name__
    if isinstance(exc, OSError) and exc.errno:
        return f"{name}: {os.strerror(exc.errno)}"
    return name


def diag(
    phase: str,
    reason: Optional[str] = None,
    detail: Optional[str] = None,
    exc: Optional[BaseException] = None,
    **counts: Any,
) -> None:
    """Write a diagnostic line to stderr without exposing pipeline content, env values, or paths."""
    parts = [f"[smartqueue] phase={phase}"]
    if reason:
        parts.append(f"reason={reason}")
    for key, val in counts.items():
        if val is not None:
            parts.append(f"{key}={val}")

    line = " ".join(parts)
    notes = ([detail] if detail else []) + ([f"({safe_exc_summary(exc)})"] if exc is not None else [])
    if notes:
        line = f"{line}: {' '.join(notes)}"
    sys.stderr.write(line + "\n")


def norm_repo_name(name: str) -> str:
    low = name.strip().lower()
    if low.endswith(".git"):
        low = low[:-4]
    for suffix in ("-buildkite-plugin", "_buildkite_plugin"):
        if low.endswith(suffix) and len(low) > len(suffix):
            return low[: -len(suffix)]
    return low


def derive_plugin_name(source: str) -> str:
    base = source.split("#", 1)[0].strip().rstrip("/")
    seg = re.split(r"[/:]", base[:-4] if base.endswith(".git") else base)[-1]
    return re.sub(r"[^A-Z0-9]+", "_", norm_repo_name(seg).upper()).strip("_")


def extract_plugin_entry(entry: Any) -> Optional[Tuple[str, Any]]:
    if isinstance(entry, str) and entry.strip():
        return (entry.strip(), None)
    if isinstance(entry, dict) and len(entry) == 1:
        k, v = next(iter(entry.items()))
        if isinstance(k, str) and k.strip():
            return (k.strip(), v)
    return None


def _parse_plugins_env(env: Dict[str, str]) -> Optional[List[Tuple[str, Any]]]:
    raw = env.get("BUILDKITE_PLUGINS", "").strip()
    if not raw:
        return None
    try:
        items = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    pairs = [extract_plugin_entry(it) for it in items]
    return [p for p in pairs if p is not None] if all(pairs) else None


def _validate_cfg_obj(cfg: Any) -> Optional[bool]:
    if cfg is None:
        return False
    if not isinstance(cfg, dict) or (set(cfg.keys()) - {"auto-injected"}):
        return None
    val = cfg.get("auto-injected", False)
    return val if isinstance(val, bool) else None


def parse_hook_config(env: Dict[str, str]) -> Tuple[Optional[bool], Optional[str]]:
    raw = env.get("BUILDKITE_PLUGIN_CONFIGURATION", "").strip()
    if raw:
        try:
            res = _validate_cfg_obj(json.loads(raw))
        except ValueError:
            return (None, "CONFIG_INVALID")
        return (res, None) if res is not None else (None, "CONFIG_INVALID")

    pname = (env.get("BUILDKITE_PLUGIN_NAME") or "SMARTQUEUE").strip()
    flag = env.get(f"BUILDKITE_PLUGIN_{pname}_AUTO_INJECTED")
    if flag in (None, "", "false"):
        return (False, None)
    return (True, None) if flag == "true" else (None, "CONFIG_INVALID")


def resolve_current_plugin_index(env: Dict[str, str]) -> Optional[int]:
    hook_name = env.get("BUILDKITE_PLUGIN_NAME", "").strip()
    plugins = _parse_plugins_env(env)
    auto_injected, err = parse_hook_config(env)
    if not hook_name or plugins is None or err or auto_injected is None:
        return None

    matches = [
        idx
        for idx, (src, cfg) in enumerate(plugins)
        if derive_plugin_name(src) == hook_name and _validate_cfg_obj(cfg) == auto_injected
    ]
    return matches[0] if len(matches) == 1 else None


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def attempt_state_dir(env: Dict[str, str], create: bool = False) -> Optional[str]:
    """Return a per-job state directory outside the checkout directory."""
    job_id = env.get("BUILDKITE_JOB_ID", "").strip()
    if not job_id:
        return None

    base = env.get("SMARTQUEUE_STATE_ROOT") or tempfile.gettempdir()
    checkout = env.get("BUILDKITE_BUILD_CHECKOUT_PATH", "").strip()
    if checkout:
        base_real, checkout_real = os.path.realpath(base), os.path.realpath(checkout)
        if base_real == checkout_real or base_real.startswith(checkout_real + os.sep):
            return None

    retry = env.get("BUILDKITE_RETRY_COUNT", "0").strip() or "0"
    token = hashlib.sha256(f"{job_id}\0{retry}".encode("utf-8")).hexdigest()[:24]
    path = os.path.join(base, f"smartqueue-{os.getuid()}", token)
    if create:
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path if os.path.isdir(path) else None


def mark_convert_attempt(env: Dict[str, str]) -> Optional[int]:
    """Record that smartqueue convert ran so Step 0 skips self-reporting."""
    try:
        sdir = attempt_state_dir(env, create=True)
        if not sdir:
            diag("convert", reason="STATE_UNAVAILABLE", detail="job state directory unavailable")
            return None
        with open(os.path.join(sdir, "skip"), "w", encoding="utf-8"):
            pass
        try:
            with open(os.path.join(sdir, "state.json"), "r", encoding="utf-8") as fh:
                state = json.load(fh)
            idx = state.get("plugin_index") if isinstance(state, dict) else None
            return idx if isinstance(idx, int) else None
        except (OSError, ValueError):
            return None
    except OSError as exc:
        diag("convert", reason="STATE_UNAVAILABLE", detail="failed to write Step 0 skip marker", exc=exc)
        return None


def _find_cgroup2_dir(proc_root: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    mountinfo = _read_text(os.path.join(proc_root, "self/mountinfo")) or ""
    self_cg = _read_text(os.path.join(proc_root, "self/cgroup")) or ""

    mount_point = None
    for line in mountinfo.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        lfields = left.split()
        if len(lfields) >= 5 and right.split()[:1] == ["cgroup2"]:
            mount_point = lfields[4].replace("\\040", " ")
            break

    rel_path = None
    for line in self_cg.splitlines():
        if line.startswith("0::"):
            rel_path = line[3:].strip()
            break

    if not mount_point or not rel_path:
        return (None, None, None)
    cg_dir = os.path.normpath(os.path.join(mount_point, rel_path.lstrip("/")))
    return (mount_point, rel_path, cg_dir) if os.path.isdir(cg_dir) else (None, None, None)


def _parse_kv_file(path: str) -> Optional[Dict[str, int]]:
    text = _read_text(path)
    if text is None:
        return None
    out: Dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _parse_int_or_max(path: str) -> Tuple[Optional[int], bool]:
    text = _read_text(path)
    if text is None:
        return (None, False)
    tok = text.strip()
    if tok == "max":
        return (None, True)
    return (int(tok), False) if tok.isdigit() else (None, False)


def _parse_cpuset_count(text: str) -> Optional[int]:
    count = 0
    for part in text.strip().split(","):
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            if hi < lo:
                return None
            count += hi - lo + 1
        else:
            int(part)
            count += 1
    return count or None


def _cgroup_ancestors(mount_point: str, cg_dir: str) -> Iterator[str]:
    root = os.path.realpath(mount_point)
    cur = cg_dir
    while True:
        yield cur
        if os.path.realpath(cur) == root:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent


def _effective_cpu_capacity(mount_point: str, cg_dir: str) -> Optional[float]:
    limits: List[float] = []
    for cur in _cgroup_ancestors(mount_point, cg_dir):
        parts = (_read_text(os.path.join(cur, "cpu.max")) or "").split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) > 0 and int(parts[1]) > 0:
            limits.append(int(parts[0]) / int(parts[1]))
        cset = _read_text(os.path.join(cur, "cpuset.cpus.effective")) or _read_text(os.path.join(cur, "cpuset.cpus"))
        if cset:
            try:
                cnt = _parse_cpuset_count(cset)
                if cnt:
                    limits.append(float(cnt))
            except ValueError:
                pass
    if hasattr(os, "sched_getaffinity"):
        try:
            limits.append(float(len(os.sched_getaffinity(0))))
        except OSError:
            pass
    elif os.cpu_count():
        limits.append(float(os.cpu_count()))
    return min(limits) if limits else None


def _effective_mem_capacity(mount_point: str, cg_dir: str, proc_root: str) -> Optional[int]:
    limits: List[int] = []
    for cur in _cgroup_ancestors(mount_point, cg_dir):
        val, _ = _parse_int_or_max(os.path.join(cur, "memory.max"))
        if val:
            limits.append(val)
    for ln in (_read_text(os.path.join(proc_root, "meminfo")) or "").splitlines():
        if ln.startswith("MemTotal:"):
            toks = ln.split()
            if len(toks) >= 2 and toks[1].isdigit() and int(toks[1]) > 0:
                limits.append(int(toks[1]) * 1024)
            break
    return min(limits) if limits else None


def snapshot_cgroup(proc_root: str = "/proc") -> Dict[str, Any]:
    mono_ns = time.monotonic_ns()
    mount_point, rel_path, cg_dir = _find_cgroup2_dir(proc_root)
    if not mount_point or not rel_path or not cg_dir:
        return {"available": False, "mono_ns": mono_ns}

    return {
        "available": True,
        "mono_ns": mono_ns,
        "mount_point": mount_point,
        "rel_path": rel_path,
        "cg_dir": cg_dir,
        "cpu_stat": _parse_kv_file(os.path.join(cg_dir, "cpu.stat")),
        "mem_events": _parse_kv_file(os.path.join(cg_dir, "memory.events")),
    }


def snapshot_disk(
    env: Dict[str, str],
    statvfs_fn: Callable[[str], Any] = os.statvfs,
    stat_fn: Callable[[str], Any] = os.stat,
) -> Dict[str, Any]:
    """Read filesystem stats for BUILDKITE_BUILD_CHECKOUT_PATH without fallback paths."""
    checkout = env.get("BUILDKITE_BUILD_CHECKOUT_PATH", "").strip()
    if not checkout:
        return {"available": False, "error": "BUILDKITE_BUILD_CHECKOUT_PATH is not set"}
    try:
        st = stat_fn(checkout)
        if not stat.S_ISDIR(st.st_mode):
            return {"available": False, "error": "checkout path is not a directory"}
        vfs = statvfs_fn(checkout)
    except OSError as exc:
        return {"available": False, "error": f"checkout statvfs failed ({safe_exc_summary(exc)})"}

    frsize, blocks, bfree, bavail = vfs.f_frsize, vfs.f_blocks, vfs.f_bfree, vfs.f_bavail
    if frsize <= 0 or blocks <= 0 or not (0 <= bavail <= bfree <= blocks):
        return {"available": False, "error": "invalid filesystem block counts"}

    return {
        "available": True,
        "dev": int(st.st_dev),
        "fsid": int(getattr(vfs, "f_fsid", 0)),
        "total": blocks * frsize,
        "used": (blocks - bfree) * frsize,
    }


def evaluate_disk(
    start_disk: Optional[Dict[str, Any]], end_disk: Optional[Dict[str, Any]]
) -> DiskEvaluation:
    if not end_disk or not end_disk.get("available"):
        diag("measure", reason="DISK_UNAVAILABLE", detail=(end_disk or {}).get("error", "disk snapshot missing"))
        return DiskEvaluation(False, None, None, None, None)

    total, used = end_disk["total"], end_disk["used"]
    usage_pct = (100.0 * used) / total

    delta: Optional[int] = None
    if not start_disk or not start_disk.get("available"):
        diag("measure", reason="DISK_UNAVAILABLE", detail=(start_disk or {}).get("error", "initial disk snapshot missing"))
    elif (
        start_disk.get("dev") != end_disk.get("dev")
        or start_disk.get("fsid") != end_disk.get("fsid")
        or start_disk.get("total") != total
    ):
        diag("measure", reason="DISK_SCOPE_CHANGED", detail="checkout filesystem changed during job")
    else:
        delta = used - start_disk["used"]

    return DiskEvaluation(True, total, used, usage_pct, delta)


def _fmt_num(val: float) -> str:
    r = round(val, 1)
    return str(int(r)) if r == int(r) else f"{r:.1f}"


def _fmt_gib(num_bytes: int) -> str:
    gib = num_bytes / GIB
    return f"{gib:.2f}" if (0 < gib < 0.1) else _fmt_num(gib)


def _fmt_delta(delta_bytes: int) -> Optional[str]:
    abs_b = abs(delta_bytes)
    if abs_b >= GIB:
        sign = "+" if delta_bytes >= 0 else "-"
        return f"{sign}{_fmt_num(abs_b / GIB)} GiB"
    mib = abs_b / MIB
    if round(mib, 1) == 0:
        return None
    sign = "+" if delta_bytes >= 0 else "-"
    if mib >= 10:
        return f"{sign}{int(round(mib))} MiB"
    return f"{sign}{_fmt_num(mib)} MiB"


def _pct_html(pct: int) -> str:
    if pct >= 90:
        return f'<strong class="red">{pct}%</strong>'
    if pct >= 80:
        return f'<strong class="orange">{pct}%</strong>'
    return f"<strong>{pct}%</strong>"


def _clean_text(raw: str, fallback: str) -> str:
    return " ".join(re.sub(r"[\x00-\x1f\x7f]+", " ", raw).split()) or fallback


def _sanitize_text(raw: str, fallback: str) -> str:
    return html.escape(_clean_text(raw, fallback), quote=True)


def _format_label(raw: str, max_len: int = MAX_LABEL_LEN) -> str:
    """Clean, shorten long step names with '...', and escape HTML without splitting shortcodes."""
    text = _clean_text(raw, "Job")
    tokens = _LABEL_TOKEN_RE.findall(text)
    if len(tokens) > max_len:
        text = "".join(tokens[: max_len - 3]).rstrip() + "..."
    return html.escape(text, quote=True)


def evaluate_and_format_report(
    start_snap: Dict[str, Any],
    end_snap: Dict[str, Any],
    env: Dict[str, str],
    proc_root: str = "/proc",
    start_disk: Optional[Dict[str, Any]] = None,
    end_disk: Optional[Dict[str, Any]] = None,
) -> str:
    avg_cpu: Optional[float] = None
    cap_cpu: Optional[float] = None
    peak_bytes: Optional[int] = None
    cap_bytes: Optional[int] = None
    cpu_throttled = oom_killed = mem_pressure = False

    elapsed_ns = int(end_snap.get("mono_ns", 0)) - int(start_snap.get("mono_ns", 0))
    if not (start_snap.get("available") and end_snap.get("available")):
        diag("measure", reason="CGROUP_UNAVAILABLE", detail="cgroup v2 hierarchy not available")
    elif start_snap.get("cg_dir") != end_snap.get("cg_dir") or elapsed_ns <= 0:
        diag("measure", reason="CGROUP_CHANGED", detail="cgroup path changed or elapsed time invalid")
    else:
        cg_dir, mount_point = end_snap["cg_dir"], end_snap["mount_point"]

        s_cpu, e_cpu = start_snap.get("cpu_stat"), end_snap.get("cpu_stat")
        if s_cpu and e_cpu and "usage_usec" in s_cpu and "usage_usec" in e_cpu and e_cpu["usage_usec"] >= s_cpu["usage_usec"]:
            avg_cpu = (e_cpu["usage_usec"] - s_cpu["usage_usec"]) / (elapsed_ns / 1000.0)
            cpu_throttled = (
                e_cpu.get("throttled_usec", 0) > s_cpu.get("throttled_usec", 0)
                or e_cpu.get("nr_throttled", 0) > s_cpu.get("nr_throttled", 0)
            )
        else:
            diag("measure", reason="CPU_UNAVAILABLE", detail="cpu.stat usage_usec missing or reset")

        cap_cpu = _effective_cpu_capacity(mount_point, cg_dir)
        cap_bytes = _effective_mem_capacity(mount_point, cg_dir, proc_root)

        peak_val, _ = _parse_int_or_max(os.path.join(cg_dir, "memory.peak"))
        if peak_val is None:
            diag("measure", reason="PEAK_UNAVAILABLE", detail="memory.peak not exposed by kernel or cgroup")
        else:
            peak_bytes = peak_val

        s_ev, e_ev = start_snap.get("mem_events") or {}, end_snap.get("mem_events") or {}
        oom_killed = any(e_ev.get(k, 0) > s_ev.get(k, 0) for k in ("oom_kill", "oom_group_kill"))
        mem_pressure = any(e_ev.get(k, 0) > s_ev.get(k, 0) for k in ("oom", "max", "high"))

    label = _format_label(env.get("BUILDKITE_LABEL", ""))
    url, job_id = env.get("BUILDKITE_BUILD_URL", "").strip(), env.get("BUILDKITE_JOB_ID", "").strip()
    if url.startswith(("http://", "https://")) and job_id:
        href = html.escape(f"{url}#{job_id}", quote=True)
        title_html = f'<a href="{href}" class="bold">{label}</a>'
    else:
        title_html = f'<span class="bold">{label}</span>'

    retry_s = env.get("BUILDKITE_RETRY_COUNT", "0").strip()
    if retry_s.isdigit() and int(retry_s) > 0:
        title_html = f'{title_html} <span class="gray">(retry {int(retry_s)})</span>'

    queue = _sanitize_text(env.get("BUILDKITE_AGENT_META_DATA_QUEUE", ""), "default")
    left_parts = [title_html, f'<span class="ml1 px1 rounded border border-silver gray h6">{queue}</span>']

    p_idx, p_cnt = env.get("BUILDKITE_PARALLEL_JOB", "").strip(), env.get("BUILDKITE_PARALLEL_JOB_COUNT", "").strip()
    if p_idx.isdigit() and p_cnt.isdigit() and int(p_cnt) > 0:
        left_parts.append(f'<span class="ml1 gray h6">Parallel {int(p_idx) + 1}/{int(p_cnt)}</span>')

    right_parts: List[str] = []
    cpu_flag = '<span class="bold orange">throttled</span>' if cpu_throttled else None
    if avg_cpu is not None and cap_cpu:
        cpu_pct = int(round((avg_cpu / cap_cpu) * 100))
        cpu_detail = f"{_fmt_num(avg_cpu)}/{_fmt_num(cap_cpu)}c" + (f", {cpu_flag}" if cpu_flag else "")
        right_parts.append(f'<span class="mr3"><span class="h6 gray">CPU</span> {_pct_html(cpu_pct)} <span class="gray">({cpu_detail})</span></span>')
    elif avg_cpu is not None:
        extra = f' <span class="gray">({cpu_flag})</span>' if cpu_flag else ""
        right_parts.append(f'<span class="mr3"><span class="h6 gray">CPU</span> <strong>{_fmt_num(avg_cpu)}c</strong>{extra}</span>')
    else:
        extra = f' <span class="gray">({cpu_flag})</span>' if cpu_flag else ""
        right_parts.append(f'<span class="mr3"><span class="h6 gray">CPU</span> <span class="gray">unavailable</span>{extra}</span>')

    mem_flag = (
        '<span class="bold red">OOM</span>'
        if oom_killed
        else ('<span class="bold orange">pressure</span>' if mem_pressure else None)
    )
    if peak_bytes is not None and cap_bytes:
        mem_pct = int(round((peak_bytes / cap_bytes) * 100))
        mem_detail = f"{_fmt_gib(peak_bytes)}/{_fmt_gib(cap_bytes)} GiB" + (f", {mem_flag}" if mem_flag else "")
        right_parts.append(f'<span class="mr3"><span class="h6 gray">MEM</span> {_pct_html(mem_pct)} <span class="gray">({mem_detail})</span></span>')
    elif peak_bytes is not None:
        extra = f' <span class="gray">({mem_flag})</span>' if mem_flag else ""
        right_parts.append(f'<span class="mr3"><span class="h6 gray">MEM</span> <strong>{_fmt_gib(peak_bytes)} GiB</strong>{extra}</span>')
    else:
        extra = f' <span class="gray">({mem_flag})</span>' if mem_flag else ""
        right_parts.append(f'<span class="mr3"><span class="h6 gray">MEM</span> <span class="gray">unavailable</span>{extra}</span>')

    disk_eval = evaluate_disk(start_disk, end_disk)
    if (
        not disk_eval.available
        or disk_eval.usage_pct is None
        or disk_eval.used_bytes is None
        or disk_eval.total_bytes is None
    ):
        right_parts.append('<span><span class="h6 gray">DISK</span> <span class="gray">unavailable</span></span>')
    else:
        disk_pct = max(0, min(100, int(round(disk_eval.usage_pct))))
        disk_detail = f"{_fmt_gib(disk_eval.used_bytes)}/{_fmt_gib(disk_eval.total_bytes)} GiB"
        delta_text = _fmt_delta(disk_eval.delta_bytes) if disk_eval.delta_bytes is not None else None
        if delta_text:
            disk_detail = f"{disk_detail}, {delta_text}"
        right_parts.append(f'<span><span class="h6 gray">DISK</span> {_pct_html(disk_pct)} <span class="gray">({disk_detail})</span></span>')

    return (
        '<div class="flex flex-wrap items-center justify-between h5">'
        f'<div class="mr2">{"".join(left_parts)}</div>'
        f'<div class="flex flex-wrap items-center">{"".join(right_parts)}</div>'
        "</div>"
    )


def publish_annotation(line: str, env: Dict[str, str], agent_bin: str = "buildkite-agent") -> bool:
    try:
        proc = subprocess.run(
            [agent_bin, "annotate", "--context", "smartqueue", "--style", "info", "--append"],
            input=f"{line}\n".encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
            env=env,
        )
        if proc.returncode == 0:
            return True
        diag("report", reason="ANNOTATE_FAILED", detail="buildkite-agent annotate exited non-zero", exit_code=max(0, proc.returncode))
    except subprocess.TimeoutExpired as exc:
        diag("report", reason="ANNOTATE_TIMEOUT", detail="buildkite-agent annotate timed out", exc=exc)
    except FileNotFoundError as exc:
        diag("report", reason="AGENT_UNAVAILABLE", detail="buildkite-agent binary not found", exc=exc)
    except (OSError, subprocess.SubprocessError) as exc:
        diag("report", reason="ANNOTATE_FAILED", detail="failed to invoke buildkite-agent annotate", exc=exc)
    return False


def run_pre_command(
    env: Optional[Dict[str, str]] = None,
    proc_root: str = "/proc",
    statvfs_fn: Callable[[str], Any] = os.statvfs,
    stat_fn: Callable[[str], Any] = os.stat,
) -> None:
    cur_env = dict(os.environ) if env is None else env
    auto_injected, cfg_err = parse_hook_config(cur_env)
    if cfg_err:
        diag("pre-command", reason=cfg_err, detail="invalid plugin configuration")
        return

    try:
        sdir = attempt_state_dir(cur_env, create=True)
        if not sdir:
            diag("pre-command", reason="STATE_UNAVAILABLE", detail="job state directory unavailable")
            return
        try:
            os.unlink(os.path.join(sdir, "skip"))
        except FileNotFoundError:
            pass

        plugin_idx = resolve_current_plugin_index(cur_env)
        if not auto_injected and plugin_idx is None:
            diag("pre-command", reason="SOURCE_AMBIGUOUS", detail="could not match plugin entry in BUILDKITE_PLUGINS")

        state = {
            "plugin_index": plugin_idx,
            "start": snapshot_cgroup(proc_root=proc_root),
            "start_disk": snapshot_disk(cur_env, statvfs_fn=statvfs_fn, stat_fn=stat_fn),
        }
        with open(os.path.join(sdir, "state.json"), "w", encoding="utf-8") as fh:
            json.dump(state, fh, separators=(",", ":"))
    except OSError as exc:
        diag("pre-command", reason="STATE_UNAVAILABLE", detail="failed to save baseline state", exc=exc)


def run_post_command(
    env: Optional[Dict[str, str]] = None,
    proc_root: str = "/proc",
    agent_bin: str = "buildkite-agent",
    statvfs_fn: Callable[[str], Any] = os.statvfs,
    stat_fn: Callable[[str], Any] = os.stat,
) -> Optional[str]:
    cur_env = dict(os.environ) if env is None else env
    sdir = attempt_state_dir(cur_env, create=False)
    if not sdir:
        diag("post-command", reason="STATE_UNAVAILABLE", detail="job state directory not found")
        return None

    try:
        if os.path.exists(os.path.join(sdir, "skip")):
            return None

        try:
            with open(os.path.join(sdir, "state.json"), "r", encoding="utf-8") as fh:
                state = json.load(fh)
            if not isinstance(state, dict) or "start" not in state:
                raise ValueError("missing baseline state")
        except (OSError, ValueError) as exc:
            diag("post-command", reason="STATE_CORRUPT", detail="failed to load baseline state", exc=exc)
            return None

        line = evaluate_and_format_report(
            state["start"],
            snapshot_cgroup(proc_root=proc_root),
            cur_env,
            proc_root=proc_root,
            start_disk=state.get("start_disk"),
            end_disk=snapshot_disk(cur_env, statvfs_fn=statvfs_fn, stat_fn=stat_fn),
        )
        publish_annotation(line, cur_env, agent_bin=agent_bin)
        return line
    finally:
        try:
            shutil.rmtree(sdir)
        except OSError as exc:
            diag("post-command", reason="CLEANUP_FAILED", detail="failed to remove temporary state directory", exc=exc)


def main(argv: List[str]) -> int:
    phase = argv[0] if argv else "measure"
    try:
        if phase == "pre-command":
            run_pre_command()
        elif phase == "post-command":
            run_post_command()
        else:
            diag("measure", reason="OPTION_UNSUPPORTED", detail="unknown hook phase argument")
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        diag(phase, reason="INTERNAL_ERROR", detail="unhandled exception in hook", exc=exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
