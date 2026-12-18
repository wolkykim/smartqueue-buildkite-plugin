import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections import namedtuple
from contextlib import redirect_stderr

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(PLUGIN_ROOT, "lib"))

import convert  # noqa: E402
import hooks  # noqa: E402

FakeVFS = namedtuple("FakeVFS", ["f_frsize", "f_blocks", "f_bfree", "f_bavail", "f_fsid"])
FakeStat = namedtuple("FakeStat", ["st_mode", "st_dev"])


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def _fake_agent(directory: str, body: str) -> str:
    path = os.path.join(directory, "buildkite-agent")
    _write(path, "#!/usr/bin/env python3\n" + textwrap.dedent(body))
    os.chmod(path, 0o755)
    return path


def _vfs(total_gib: int, used_gib: int) -> FakeVFS:
    fr = 4096
    tot = (total_gib * hooks.GIB) // fr
    free = ((total_gib - used_gib) * hooks.GIB) // fr
    return FakeVFS(fr, tot, free, free, 1)


def _fake_cgroup(root: str, rel_path: str = "/system.slice/buildkite-agent.service", mem_peak: object = 8 * hooks.GIB, mem_max: str = "max") -> tuple:
    proc_root = os.path.join(root, "proc")
    cg_mount = os.path.join(root, "cgroup")
    cg_dir = os.path.normpath(os.path.join(cg_mount, rel_path.lstrip("/")))
    os.makedirs(cg_dir, exist_ok=True)

    _write(os.path.join(proc_root, "self/mountinfo"), f"30 20 0:25 / {cg_mount} rw - cgroup2 cgroup2 rw\n")
    _write(os.path.join(proc_root, "self/cgroup"), f"0::{rel_path}\n")
    _write(os.path.join(proc_root, "meminfo"), "MemTotal: 33554432 kB\n")

    _write(os.path.join(cg_dir, "cpu.stat"), "usage_usec 0\nnr_throttled 0\nthrottled_usec 0\n")
    _write(os.path.join(cg_dir, "cpu.max"), "800000 100000\n")
    _write(os.path.join(cg_dir, "cpuset.cpus.effective"), "0-7\n")
    if mem_peak is not None:
        _write(os.path.join(cg_dir, "memory.peak"), f"{mem_peak}\n")
    _write(os.path.join(cg_dir, "memory.max"), mem_max + "\n")
    _write(os.path.join(cg_dir, "memory.events"), "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n")
    return proc_root, cg_dir


class SmartQueueTests(unittest.TestCase):
    def _job_env(self, **extra: str) -> dict:
        base = {
            "BUILDKITE_LABEL": "Unit Test",
            "BUILDKITE_BUILD_URL": "https://buildkite.com/example/project/builds/42",
            "BUILDKITE_JOB_ID": "00000000-0000-4000-8000-000000000001",
            "BUILDKITE_PARALLEL_JOB": "1",
            "BUILDKITE_PARALLEL_JOB_COUNT": "4",
            "BUILDKITE_RETRY_COUNT": "0",
            "BUILDKITE_AGENT_META_DATA_QUEUE": "linux-large",
            "BUILDKITE_COMMAND_EXIT_STATUS": "0",
        }
        base.update(extra)
        return base

    # Check plugin config parsing (~ vs auto-injected) and shorthand/full-URL repo matching.
    def test_config_and_repo_matching(self) -> None:
        self.assertEqual(hooks.parse_hook_config({"BUILDKITE_PLUGIN_CONFIGURATION": "null"}), (False, None))
        self.assertEqual(hooks.parse_hook_config({"BUILDKITE_PLUGIN_CONFIGURATION": '{"auto-injected": true}'}), (True, None))
        self.assertEqual(hooks.parse_hook_config({"BUILDKITE_PLUGIN_CONFIGURATION": '{"auto-injected": "true"}'}), (None, "CONFIG_INVALID"))
        self.assertEqual(
            convert.canonical_plugin_repo("wolkykim/smartqueue#v0.1.0"),
            convert.canonical_plugin_repo("https://github.com/wolkykim/smartqueue-buildkite-plugin.git#v0.2.0"),
        )
        self.assertNotEqual(
            convert.canonical_plugin_repo("wolkykim/smartqueue#v0.1.0"),
            convert.canonical_plugin_repo("other/smartqueue#v0.1.0"),
        )

    # Check pipeline rewriting: injecting command steps, promoting singular `plugin` and map
    # `plugins`, preserving local plugin paths, deduping SmartQueue, and single/multi-doc encoding.
    def test_pipeline_transform_and_multidoc(self) -> None:
        mirror = "https://git.corp.example/ci/smartqueue-buildkite-plugin.git#abc123"
        doc = {
            "steps": [
                {"command": "echo a", "plugins": {"/opt/plugins/custom": None}},
                {"command": "echo b", "plugin": {"docker#v5.13.0": {"image": "app:$TAG"}}},
                {"wait": None},
                {
                    "group": "G",
                    "steps": [
                        {"commands": ["pytest"], "plugins": [{"ssh://git@git.corp.example/ci/smartqueue.git#v0.0.9": None}]},
                        {"block": "Release"},
                    ],
                },
            ]
        }
        with redirect_stderr(io.StringIO()):
            out = convert.transform_documents([doc], mirror)
            self.assertEqual(out, convert.transform_documents(out, mirror))  # idempotent

        steps = out[0]["steps"]
        self.assertEqual(steps[0]["plugins"], [{"/opt/plugins/custom": None}, {mirror: {"auto-injected": True}}])
        self.assertEqual(steps[1]["plugins"][-1], {mirror: {"auto-injected": True}})
        self.assertNotIn("plugin", steps[1])
        self.assertNotIn("plugins", steps[2])
        self.assertEqual(len(steps[3]["steps"][0]["plugins"]), 1)
        self.assertNotIn("plugins", steps[3]["steps"][1])

        # Single doc encodes as pure JSON; multi-doc stream uses `---` separators.
        self.assertEqual(json.loads(convert.encode_multi_doc_stream(out)), out[0])
        docs = convert.decode_json_stream(b'{"steps":[{"command":"a"}]}\n{"steps":[{"command":"b"}]}')
        self.assertEqual(len(docs), 2)
        self.assertTrue(convert.encode_multi_doc_stream(docs).startswith(b"---\n"))
        with self.assertRaises(convert._ConvertSkip) as cm:
            convert.decode_json_stream(b'{"steps":[')
        self.assertEqual(cm.exception.reason, "JSON_INCOMPLETE")

    # Check `smartqueue convert` CLI modes (file/stdin/stdout), --help, fail-safe pass-through
    # when conversion fails or crashes, and non-zero exit with redacted path on unreadable input.
    def test_convert_cli_io_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agent = _fake_agent(
                tmp,
                """
                import sys
                if "INVALID" in sys.stdin.read():
                    raise SystemExit(1)
                sys.stdout.write('{"steps":[{"command":"make test"}]}')
                """,
            )
            env = {
                "SMARTQUEUE_STATE_ROOT": tmp,
                "BUILDKITE_JOB_ID": "job-conv",
                "BUILDKITE_PLUGIN_NAME": "SMARTQUEUE",
                "BUILDKITE_PLUGINS": json.dumps([{"wolkykim/smartqueue#stable": None}]),
            }
            in_file = os.path.join(tmp, "in.yaml")
            out_file, out_file2 = os.path.join(tmp, "out.yaml"), os.path.join(tmp, "out2.yaml")
            _write(in_file, "steps:\n  - command: make test\n")

            # --help prints usage without leaving a Step 0 skip marker.
            help_proc = subprocess.run([os.path.join(PLUGIN_ROOT, "bin", "smartqueue"), "convert", "--help"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(help_proc.returncode, 0)
            self.assertIn(b"smartqueue convert [input] [output]", help_proc.stdout)
            self.assertIsNone(hooks.attempt_state_dir(env, create=False))

            # All four I/O modes: file->file, file->stdout, stdin->stdout, stdin->file.
            sample = b"steps:\n  - command: x\n"
            for argv, stdin_bytes, target_file in [
                (["convert", in_file, out_file], None, out_file),
                (["convert", in_file], None, None),
                (["convert"], sample, None),
                (["convert", "-", out_file2], sample, out_file2),
            ]:
                buf = io.BytesIO()
                with redirect_stderr(io.StringIO()):
                    rc = convert.main(argv, env=env, stdin_stream=io.BytesIO(stdin_bytes or b""), stdout_stream=buf, agent_bin=agent)
                self.assertEqual(rc, 0)
                if target_file:
                    with open(target_file, "rb") as fh:
                        result = fh.read()
                else:
                    result = buf.getvalue()
                self.assertIn(b'"auto-injected": true', result)

            # Unconvertible input passes through unchanged (exit 0); missing file fails safely (exit 1).
            raw_bad, pass_buf = b"steps:\n  - command: INVALID\n", io.BytesIO()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(convert.main(["convert"], env=env, stdin_stream=io.BytesIO(raw_bad), stdout_stream=pass_buf, agent_bin=agent), 0)
            self.assertEqual(pass_buf.getvalue(), raw_bad)

            # An unexpected crash (unhashable `type`) still passes the original bytes through.
            raw_odd, odd_buf = b'{"steps":[{"command":"x","type":["odd"]}]}', io.BytesIO()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(convert.main(["convert"], env=env, stdin_stream=io.BytesIO(raw_odd), stdout_stream=odd_buf, agent_bin=agent), 0)
            self.assertEqual(odd_buf.getvalue(), raw_odd)

            err_io = io.StringIO()
            with redirect_stderr(err_io):
                rc = convert.main(["convert", os.path.join(tmp, "secret-dir/missing.yaml"), os.path.join(tmp, "never.yaml")], env=env, agent_bin=agent)
            self.assertEqual(rc, 1)
            self.assertFalse(os.path.exists(os.path.join(tmp, "never.yaml")))
            self.assertIn("FileNotFoundError", err_io.getvalue())
            self.assertNotIn("secret-dir", err_io.getvalue())

    # Check hook lifecycle: Step 0 skips self-reporting after `convert`, manual steps still report,
    # and shell hooks (sourced like Buildkite does) return early cleanly, leak nothing, and export `bin/`.
    def test_hooks_lifecycle_and_shell_scripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root, _ = _fake_cgroup(tmp)
            checkout, ann_log = os.path.join(tmp, "repo"), os.path.join(tmp, "ann.log")
            os.makedirs(checkout, exist_ok=True)
            agent = _fake_agent(
                tmp,
                f"""
                import sys
                if sys.argv[1:2] == ["annotate"]:
                    open({ann_log!r}, "ab").write(sys.stdin.buffer.read())
                    raise SystemExit(0)
                sys.stdout.write('{{"steps":[{{"command":"echo ok"}}]}}')
                """,
            )
            base_env = self._job_env(
                PATH="/usr/bin:/bin",
                SMARTQUEUE_STATE_ROOT=tmp,
                BUILDKITE_BUILD_CHECKOUT_PATH=checkout,
                BUILDKITE_PLUGIN_NAME="SMARTQUEUE",
                BUILDKITE_PLUGINS=json.dumps([{"wolkykim/smartqueue#stable": None}]),
            )

            # Step 0 runs convert -> skipped and cleaned up in post-command; manual step -> reported and cleaned up.
            s0_env = dict(base_env, BUILDKITE_JOB_ID="job-step0")
            hooks.run_pre_command(env=s0_env, proc_root=proc_root)
            with redirect_stderr(io.StringIO()):
                convert.main(["convert"], env=s0_env, stdin_stream=io.BytesIO(b'{"steps":[{"command":"a"}]}'), stdout_stream=io.BytesIO(), agent_bin=agent)
            self.assertIsNone(hooks.run_post_command(env=s0_env, proc_root=proc_root, agent_bin=agent))
            self.assertIsNone(hooks.attempt_state_dir(s0_env, create=False))

            man_env = dict(base_env, BUILDKITE_JOB_ID="job-manual")
            hooks.run_pre_command(env=man_env, proc_root=proc_root)
            self.assertIsNotNone(hooks.run_post_command(env=man_env, proc_root=proc_root, agent_bin=agent))
            self.assertIsNone(hooks.attempt_state_dir(man_env, create=False))
            self.assertTrue(os.path.exists(ann_log))

            pre_h = os.path.join(PLUGIN_ROOT, "hooks", "pre-command")
            post_h = os.path.join(PLUGIN_ROOT, "hooks", "post-command")
            bash_bin = shutil.which("bash") or "/bin/bash"

            if sys.platform != "linux":
                p = subprocess.run([post_h], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
                self.assertEqual(p.returncode, 0)
                self.assertIn("reason=OS_UNSUPPORTED", p.stderr.decode())

            fake_bin = os.path.join(tmp, "fbin")
            os.makedirs(fake_bin, exist_ok=True)
            _write(os.path.join(fake_bin, "uname"), "#!/bin/sh\necho Linux\n")
            os.chmod(os.path.join(fake_bin, "uname"), 0o755)
            for tool in ("dirname", "pwd", "printf"):
                src = shutil.which(tool)
                if src:
                    os.symlink(src, os.path.join(fake_bin, tool))

            # Sourced like the agent's wrapper: an early return must let the wrapper keep going.
            wrapper = f'. "{pre_h}"; echo "after=$?"; declare -F _smartqueue_pre_command || echo no-func'
            p_nopy = subprocess.run([bash_bin, "-c", wrapper], env={"PATH": fake_bin, "HOME": tmp}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            self.assertEqual(p_nopy.returncode, 0)
            self.assertIn("reason=PYTHON_UNAVAILABLE", p_nopy.stderr.decode())
            self.assertIn("after=0", p_nopy.stdout.decode())
            self.assertIn("no-func", p_nopy.stdout.decode())

            os.symlink(sys.executable, os.path.join(fake_bin, "python3"))
            p_path = subprocess.run(
                [bash_bin, "-euo", "pipefail", "-c", f'source "{pre_h}"; printf "%s|%s" "$PATH" "${{plugin_root-unset}}"'],
                env=dict(base_env, PATH=fake_bin, BUILDKITE_JOB_ID="job-sh"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(p_path.returncode, 0)
            self.assertIn(os.path.realpath(os.path.join(PLUGIN_ROOT, "bin")), p_path.stdout.decode())
            self.assertTrue(p_path.stdout.decode().endswith("|unset"))

    # Check resource reporting: CPU/MEM/DISK formatting (including MemTotal fallback on ephemeral VMs),
    # `(retry N)` next to the step name, long label `...` truncation, and error-log path redaction.
    def test_resource_reporting_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root, cg_dir = _fake_cgroup(tmp, mem_peak=8 * hooks.GIB, mem_max="max")
            start = hooks.snapshot_cgroup(proc_root=proc_root)
            _write(os.path.join(cg_dir, "cpu.stat"), "usage_usec 24000000\nnr_throttled 0\nthrottled_usec 0\n")
            end = hooks.snapshot_cgroup(proc_root=proc_root)
            start["mono_ns"], end["mono_ns"] = 0, 10_000_000_000

            d_env = {"BUILDKITE_BUILD_CHECKOUT_PATH": tmp}
            stat_dir = lambda _: FakeStat(stat.S_IFDIR, 1)
            d_start = hooks.snapshot_disk(d_env, statvfs_fn=lambda _: _vfs(100, 15), stat_fn=stat_dir)
            d_end = hooks.snapshot_disk(d_env, statvfs_fn=lambda _: _vfs(100, 43), stat_fn=stat_dir)
            self.assertEqual(hooks.evaluate_disk(d_start, d_end).delta_bytes, 28 * hooks.GIB)

            # Retry 0 is hidden; CPU, MEM, DISK render cleanly without borders and show non-zero disk delta.
            line = hooks.evaluate_and_format_report(start, end, self._job_env(), proc_root=proc_root, start_disk=d_start, end_disk=d_end)
            self.assertNotIn("border-bottom", line)
            self.assertIn('<span class="h6 gray">CPU</span> <strong>30%</strong>', line)
            self.assertIn("(2.4/8c)", line)
            self.assertIn('<span class="h6 gray">MEM</span> <strong>25%</strong>', line)
            self.assertIn("(8/32 GiB)", line)
            self.assertIn('<span class="h6 gray">DISK</span> <strong>43%</strong>', line)
            self.assertIn("(43/100 GiB, +28 GiB)", line)
            self.assertNotIn("retry", line.lower())

            # Long step names shorten with `...` without splitting `:shortcode:`, retries show `(retry N)`
            # next to the name, inline throttled/OOM/pressure flags attach to CPU/MEM, high % highlights,
            # zero disk delta is omitted, and Job failed is not shown.
            _write(os.path.join(cg_dir, "cpu.stat"), "usage_usec 24000000\nnr_throttled 3\nthrottled_usec 50000\n")
            _write(os.path.join(cg_dir, "memory.events"), "low 0\nhigh 1\nmax 0\noom 0\noom_kill 0\n")
            end_press = hooks.snapshot_cgroup(proc_root=proc_root)
            end_press["mono_ns"] = 10_000_000_000
            d_high = hooks.snapshot_disk(d_env, statvfs_fn=lambda _: _vfs(100, 92), stat_fn=stat_dir)
            long_label = ":docker: :pytest: Run end-to-end integration tests for checkout and billing services"
            line_retry = hooks.evaluate_and_format_report(
                start,
                end_press,
                self._job_env(BUILDKITE_LABEL=long_label, BUILDKITE_RETRY_COUNT="1", BUILDKITE_COMMAND_EXIT_STATUS="1"),
                proc_root=proc_root,
                start_disk=d_high,
                end_disk=d_high,
            )
            self.assertIn(':docker: :pytest: Run end-to-end integration tests...</a> <span class="gray">(retry 1)</span><span class="ml1 px1 rounded border border-silver gray h6">linux-large</span>', line_retry)
            self.assertIn('(2.4/8c, <span class="bold orange">throttled</span>)', line_retry)
            self.assertIn('(8/32 GiB, <span class="bold orange">pressure</span>)', line_retry)
            self.assertIn('<span class="h6 gray">DISK</span> <strong class="red">92%</strong> <span class="gray">(92/100 GiB)</span>', line_retry)
            self.assertNotIn("Low Disk Space", line_retry)
            self.assertNotIn("Job failed", line_retry)

            _write(os.path.join(cg_dir, "memory.events"), "low 0\nhigh 1\nmax 1\noom 1\noom_kill 1\n")
            end_oom = hooks.snapshot_cgroup(proc_root=proc_root)
            end_oom["mono_ns"] = 10_000_000_000
            line_oom = hooks.evaluate_and_format_report(start, end_oom, self._job_env(), proc_root=proc_root, start_disk=d_high, end_disk=d_high)
            self.assertIn('(8/32 GiB, <span class="bold red">OOM</span>)', line_oom)

            # Missing memory.peak + missing checkout path -> unavailable labels, secret path redacted from logs.
            proc_old, _ = _fake_cgroup(tmp + "-old", mem_peak=None)
            s_old = hooks.snapshot_cgroup(proc_root=proc_old)
            s_old["mono_ns"] = 0
            e_old = dict(s_old, mono_ns=5_000_000_000)
            err_buf, secret = io.StringIO(), "SECRET_VALUE_XYZ"
            with redirect_stderr(err_buf):
                hooks.diag("convert", reason="INPUT_UNREADABLE", exc=FileNotFoundError(2, "No such file", f"/no/{secret}"))
                line_old = hooks.evaluate_and_format_report(
                    s_old, e_old, self._job_env(), proc_root=proc_old,
                    start_disk={"available": False}, end_disk=hooks.snapshot_disk({"BUILDKITE_BUILD_CHECKOUT_PATH": f"/no/{secret}"}),
                )
            self.assertIn('<span class="h6 gray">MEM</span> <span class="gray">unavailable</span>', line_old)
            self.assertIn('<span class="h6 gray">DISK</span> <span class="gray">unavailable</span>', line_old)
            self.assertIn("FileNotFoundError", err_buf.getvalue())
            self.assertNotIn(secret, err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
