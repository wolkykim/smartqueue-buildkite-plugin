# SmartQueue Buildkite Plugin

Reports CPU, peak memory, and checkout disk usage for Buildkite jobs in a single build annotation, without changing your queues, commands, or exit codes.

## Metrics

Each finished step appends an aligned row to the build annotation:

```text
👷 Build               [linux-small]        CPU 53% (1.1/2c)   MEM 9% (0.3/3.9 GiB)   DISK  1% (0.4/30 GiB)
✅ Test (retry 1)      [linux-small]        CPU 56% (1.1/2c)   MEM 9% (0.3/3.9 GiB)   DISK 92% (27.6/30 GiB, +4.2 GiB)
```

- **`CPU`**: Average CPU usage between `pre-command` and `post-command` hooks vs. effective CPU limit (marks `throttled` if CPU throttling occurred).
- **`MEM`**: Peak memory (`memory.peak`) from cgroup creation to `post-command` vs. effective memory limit (marks `OOM` or `pressure` when cgroup `memory.events` counters increase).
- **`DISK`**: Checkout volume end usage, total size, and net change during the command when non-zero.

Long step names are shortened with `...`, and retried jobs show `(retry N)` next to the step name.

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

## Requirements

- Linux (`5.19+` for peak memory)
- `python3`
- Buildkite Agent `v3.64.0+`

## Notes

- Metrics are read from the job's cgroup and checkout volume, assuming standard single-job agents. On shared multi-job hosts or external Docker daemons, values reflect the shared cgroup or exclude sibling containers.
- `smartqueue convert` should run directly on the agent (not inside a Docker/Compose container). Non-Linux hooks exit cleanly without modifying the build.

## Automatic queue sizing

This plugin only reports resource usage. A version with automatic queue sizing is currently kept private since queue and workload patterns vary widely across teams. If you're interested, reach out to [@wolkykim](https://github.com/wolkykim).

## License

MIT License — see [LICENSE](LICENSE).
