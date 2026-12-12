# potato-mode roadmap

## Current state

potato-mode runs commands with resource limits and reports which limits took effect. It is useful for repeatable comparisons, not for simulating a different CPU or computer. The [usage guide](README.md) explains Linux cgroup support and how fallback limits differ.

## Next checks

- Compare the same small CPU and memory workloads with cgroups available and unavailable. Verify that the JSON report names the actual method and explains any fallback.
- Check timeout handling for commands that start child processes or produce lots of output. Confirm captured output stays within the documented limit.
- Provide a repeatable example that separates useful performance trends from claims about any specific hardware.
