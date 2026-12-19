# SmartQueue Buildkite Plugin

[![CI](https://github.com/wolkykim/smartqueue-buildkite-plugin/actions/workflows/ci.yml/badge.svg)](https://github.com/wolkykim/smartqueue-buildkite-plugin/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Right-sizing visibility for Buildkite queues—reports per-job CPU, memory, and disk usage.

## Metrics

Each finished job appends a row to the build annotation:

![SmartQueue build annotation example](docs/example.png)

- **`CPU`**: Average CPU used during the command against the job's CPU limit. Flags `throttled` if the job hit CPU throttling.
- **`MEM`**: Peak memory (`memory.peak`) up to `post-command` against the memory limit. Flags `OOM` or `pressure` when cgroup `memory.events` counters increase.
- **`DISK`**: Checkout filesystem usage and total size at job end, plus the net change during the command when non-zero.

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

To measure a single step, add the plugin directly:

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

- Metrics come from the job's cgroup and checkout filesystem, assuming one job per agent. On shared multi-job hosts or external Docker daemons, numbers reflect the shared cgroup or miss sibling containers.
- Run `smartqueue convert` directly on the agent, not inside a Docker or Compose container. On non-Linux agents, the hooks skip cleanly without affecting the build.

## Automatic queue sizing

This plugin only reports resource usage. A version with automatic queue sizing is currently kept private since queue and workload patterns vary widely across teams. If you're interested, reach out to [@wolkykim](https://github.com/wolkykim).

## License

MIT License — see [LICENSE](LICENSE).
