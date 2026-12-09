# Repository guidelines

## Layout

`agentic-sandbox` launches the Python CLI. `agentic-container` selects Podman and `agentic-vm` selects mkosi. Run commands from the repository root. Use `./agentic-sandbox --help` to explore the CLI or `./agentic-vm run -- uname -a` to try a VM.

In `agentic_sandbox/`, `main.py` handles CLI dispatch, lifecycle, and state. Backend commands live in `podman_backend.py` and `mkosi_backend.py`. Their image templates live in `podman/` and `mkosi/`, with common build scripts in `shared/`.

## Making changes

- Use Python 3.10+, four-space indentation, and the standard library where practical. Prefer small functions, `snake_case` names, uppercase constants, and dataclasses for structured state. Keep shell wrappers small and ASCII-only.
- Image templates affect every project that uses the shared image. Bump `BASE_IMAGE_VERSION` only for a compatibility break. Adding a preinstalled package keeps the current version.
- Keep generated workspaces, build markers, SSH credentials, and runtime state out of Git, including the contents of `~/.local/{share,state}/agentic-sandbox/`.
- Document new behavior outside `README.md`. Use short, imperative commit subjects. In PRs, describe the user-visible change and how you verified it. Include a brief command-output example when CLI behavior changes.

## Testing

- Keep tests minimal. Add a case when it catches a meaningful regression the existing suite would miss. Prioritize CLI argument forwarding, mount behavior, and lifecycle failures where ordering, retries, timeouts, or cleanup affect the resulting state.
- Extend the nearest `unittest` module in `tests/`. Use `subTest` for flags or inputs that exercise the same behavior. Test shared logic once and check that each backend calls it.
- For subprocesses, use a local `runner` stub. Assert the arguments, ordering, exit status, or state changes that matter to the behavior under test. Skip assertions about unrelated defaults or exact command formatting.
- Run `python3 -m unittest discover -s tests` after changing tests. For a quick Python syntax check, run `python3 -m compileall agentic_sandbox`.
