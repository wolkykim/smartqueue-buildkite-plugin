# SmartQueue Buildkite Plugin

Reports CPU, peak memory, and checkout disk usage for Buildkite jobs in a single build annotation, without changing your queues, commands, or exit codes.

## Requirements

- Linux (`5.19+` for peak RAM)
- `python3`
- Buildkite Agent `v3.64.0+`

## Usage

### Whole pipeline

Pipe `smartqueue convert` into `buildkite-agent pipeline upload`:

```yaml
steps:
  - command: smartqueue convert .buildkite/pipeline.yml | buildkite-agent pipeline upload
    plugins:
      - wolkykim/smartqueue#stable: ~
```

If conversion fails, `smartqueue convert` passes the original input through unchanged (exit `0`) so the upload still succeeds. Missing or unreadable files exit non-zero.

### Single step

```yaml
steps:
  - command: make test
    plugins:
      - wolkykim/smartqueue#stable: ~
```

## Example Output

```markdown
- [Unit Test](https://buildkite.com/example/project/builds/42#00000000-0000-4000-8000-000000000001) · Parallel 2/4 · Retry 0 · linux-large · Avg CPU (hooks) 2.4/8 cores (30%) · Peak RAM (cgroup start to read) 8/32 GiB (25%) · Checkout disk 43%
- [Unit Test](https://buildkite.com/example/project/builds/42#00000000-0000-4000-8000-000000000002) · Parallel 3/4 · Retry 1 · linux-large · Avg CPU (hooks) 2.4/8 cores (30%) · Peak RAM unavailable · Checkout disk 94% (4 GiB available) · Low Disk Space
```

## Notes

- Metrics are read from the job's cgroup and checkout volume, assuming standard single-job agents. On shared multi-job hosts or external Docker daemons, values reflect the shared cgroup or exclude sibling containers.
- `Low Disk Space` appears when the checkout volume has 10% or less free space left.
- `smartqueue convert` should run directly on the agent (not inside a Docker/Compose container). Non-Linux hooks exit cleanly without modifying the build.

## Enterprise

This plugin reports resource usage only. For the private enterprise version with automatic queue sizing and routing, contact [@wolkykim](https://github.com/wolkykim).
