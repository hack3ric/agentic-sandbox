import contextlib
import io
import json
import shlex
import tempfile
import unittest
from pathlib import Path

from agentic_sandbox.main import AgenticSandbox, AgenticSandboxError
from agentic_sandbox.mkosi_backend import (
    GUEST_STRICT_CONFIG_MOUNT,
    GUEST_WORK_MOUNT,
    MkosiBackend,
)

from tests.helpers import make_paths


class SandboxMountTests(unittest.TestCase):
    def test_create_mounts_workspace_at_fixed_guest_path_and_adds_host_bind_mounts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="mount test ") as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()
            (paths.home / ".codex").mkdir()
            (paths.home / ".claude").mkdir()
            (paths.home / ".claude.json").touch()

            commands = []

            class Result:
                returncode = 0
                stdout = ""
                stderr = ""

            def runner(command, **kwargs):
                commands.append(command)
                return Result()

            backend = MkosiBackend(paths, runner=runner)
            app = AgenticSandbox(paths, cwd, backend=backend)
            app.ensure_directories = lambda: None
            app.prune_stale_state = lambda identity: None
            app.write_state = lambda identity, mounts=None, strict=None: None
            backend.is_running = lambda identity: False
            backend.ensure_workspace = lambda force=False: None
            backend.ensure_ssh_credentials = lambda: None
            backend.ensure_image_built = lambda: None
            backend.wait_for_machine = lambda identity: commands.append(
                ["wait", identity.machine_name]
            )

            gemini = paths.home / ".gemini"
            gemini_mount = f"{gemini}:/root/.gemini"
            self.assertNotIn(gemini_mount, backend.runtime_tree_args(cwd))
            self.assertFalse(gemini.exists())
            gemini.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                app.create(backend_args=["--", "--qemu-smp", "4"])

            self.assertEqual(commands[-1], ["wait", app.identity_for().machine_name])
            systemd_run = commands[0]
            self.assertIn("--runtime-tree", systemd_run)
            runtime_trees = [
                systemd_run[index + 1]
                for index, value in enumerate(systemd_run)
                if value == "--runtime-tree"
            ]
            self.assertIn(f"{cwd}:{GUEST_WORK_MOUNT}", runtime_trees)
            self.assertEqual(runtime_trees.count(gemini_mount), 1)
            self.assertIn(f"{paths.home / '.codex'}:/root/.codex", runtime_trees)
            self.assertIn(f"{paths.home / '.claude'}:/root/.claude", runtime_trees)
            self.assertNotIn(f"{paths.home / '.claude.json'}:/root/.claude.json", runtime_trees)
            self.assertNotIn(
                f"{paths.home / '.config/opencode'}:/root/.config/opencode",
                runtime_trees,
            )
            self.assertEqual(
                systemd_run[systemd_run.index("--qemu-smp") + 1], "4"
            )
            self.assertLess(systemd_run.index("--qemu-smp"), systemd_run.index("vm"))

    def test_ssh_starts_interactive_session_after_binding_workspace_to_project_path(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project dir"
            cwd.mkdir()

            commands = []

            class Result:
                returncode = 0
                stdout = ""
                stderr = ""

            def runner(command, **kwargs):
                commands.append(command)
                return Result()

            backend = MkosiBackend(paths, runner=runner)
            app = AgenticSandbox(paths, cwd, backend=backend)
            app.prune_stale_state = lambda identity: None
            backend.is_running = lambda identity: True

            app.exec_in_sandbox([])

            self.assertEqual(commands[0][-3], "--")
            self.assertEqual(commands[0][-2], "-t")
            remote_command = commands[0][-1]
            self.assertIn("export CLAUDE_CONFIG_DIR=/root/.claude", remote_command)
            self.assertIn(f"mount --bind {GUEST_WORK_MOUNT} ", remote_command)
            self.assertIn(
                f"cd {shlex.quote(str(cwd))} && exec ${{SHELL:-/bin/bash}} -l",
                remote_command,
            )

    def test_ssh_runs_commands_from_project_directory_after_binding_workspace(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project dir"
            cwd.mkdir()

            commands = []

            class Result:
                returncode = 0
                stdout = ""
                stderr = ""

            def runner(command, **kwargs):
                commands.append(command)
                return Result()

            backend = MkosiBackend(paths, runner=runner)
            app = AgenticSandbox(paths, cwd, backend=backend)
            app.prune_stale_state = lambda identity: None
            backend.is_running = lambda identity: True
            backend.should_allocate_tty = lambda: False

            app.exec_in_sandbox(["--", "claude", "review user's changes"])

            self.assertEqual(commands[0][-2], "--")
            remote_command = commands[0][-1]
            self.assertIn("export CLAUDE_CONFIG_DIR=/root/.claude", remote_command)
            self.assertIn(f"mount --bind {GUEST_WORK_MOUNT} ", remote_command)
            prompt = shlex.quote("review user's changes")
            self.assertTrue(
                remote_command.endswith(f"cd {shlex.quote(str(cwd))} && exec claude {prompt}")
            )

    def test_ssh_allocates_tty_for_terminal_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project dir"
            cwd.mkdir()

            commands = []

            class Result:
                returncode = 0
                stdout = ""
                stderr = ""

            def runner(command, **kwargs):
                commands.append(command)
                return Result()

            backend = MkosiBackend(paths, runner=runner)
            app = AgenticSandbox(paths, cwd, backend=backend)
            app.prune_stale_state = lambda identity: None
            backend.is_running = lambda identity: True
            backend.should_allocate_tty = lambda: True

            app.exec_in_sandbox(["--", "codex"])

            self.assertEqual(commands[0][-3], "--")
            self.assertEqual(commands[0][-2], "-t")
            remote_command = commands[0][-1]
            self.assertIn(f"mount --bind {GUEST_WORK_MOUNT} ", remote_command)
            self.assertTrue(
                remote_command.endswith(f"cd {shlex.quote(str(cwd))} && exec codex")
            )

    def test_strict_mkosi_stages_host_configs_and_mounts_guest_overlays(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()
            (paths.home / ".claude").mkdir()
            (paths.home / ".codex").mkdir()
            (paths.home / ".gemini").touch()

            commands = []
            running = False

            class Result:
                def __init__(self, returncode=0, stdout="", stderr=""):
                    self.returncode = returncode
                    self.stdout = stdout
                    self.stderr = stderr

            def runner(command, **kwargs):
                nonlocal running
                commands.append(command)
                if command[:3] == ["systemctl", "--user", "is-active"]:
                    return Result(0 if running else 3, "active\n" if running else "inactive\n")
                if command[0] == "systemd-run":
                    running = True
                return Result()

            backend = MkosiBackend(paths, runner=runner, error_type=AgenticSandboxError)
            backend.ensure_workspace = lambda force=False: None
            backend.ensure_ssh_credentials = lambda: None
            backend.ensure_image_built = lambda: None
            backend.wait_for_machine = lambda identity: None
            backend.should_allocate_tty = lambda: False
            app = AgenticSandbox(paths, cwd, backend=backend)

            app.create(strict=True, quiet=True)
            systemd_run = next(cmd for cmd in commands if cmd[0] == "systemd-run")
            runtime_trees = [
                systemd_run[i + 1]
                for i, value in enumerate(systemd_run)
                if value == "--runtime-tree"
            ]
            self.assertIn(
                f"{paths.home / '.claude'}:{GUEST_STRICT_CONFIG_MOUNT / '.claude'}",
                runtime_trees,
            )
            self.assertIn(
                f"{paths.home / '.codex'}:{GUEST_STRICT_CONFIG_MOUNT / '.codex'}",
                runtime_trees,
            )
            self.assertFalse(any(".gemini" in tree for tree in runtime_trees))
            self.assertTrue(
                json.loads(app.identity_for().state_file.read_text())["strict"]
            )

            app.exec_in_sandbox(["--", "claude"])
            remote_command = commands[-1][-1]
            self.assertIn("mount -t overlay overlay", remote_command)
            self.assertIn(str(GUEST_STRICT_CONFIG_MOUNT), remote_command)

            app.identity_for().state_file.write_text(
                json.dumps({"strict": False}), encoding="utf-8"
            )
            with self.assertRaisesRegex(
                AgenticSandboxError, "was created without --strict"
            ):
                app.create(strict=True, quiet=True)


if __name__ == "__main__":
    unittest.main()
