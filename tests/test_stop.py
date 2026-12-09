import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agentic_sandbox.main import AgenticSandbox, Paths, make_backend

from tests.helpers import make_paths


class StopTests(unittest.TestCase):
    def test_failed_runtime_cleanup_preserves_state_for_retry(self) -> None:
        for backend in ("podman", "mkosi"):
            for force in (False, True):
                with (
                    self.subTest(backend=backend, force=force),
                    tempfile.TemporaryDirectory() as tmpdir,
                ):
                    root = Path(tmpdir)
                    paths = make_paths(root)
                    fail_cleanup = True

                    def runner(command, *, check, **kwargs):
                        status, output = 0, ""
                        if command[:3] == ["systemctl", "--user", "is-active"]:
                            status, output = 3, "deactivating"
                        if (
                            command[:2] == ["podman", "rm"]
                            or command[:3] == ["systemctl", "--user", "stop"]
                        ):
                            status = 1 if fail_cleanup else 0
                        result = subprocess.CompletedProcess(command, status, output, "")
                        if check:
                            result.check_returncode()
                        return result

                    app = AgenticSandbox(
                        paths, root, backend=make_backend(backend, paths, runner=runner)
                    )
                    identity = app.identity_for()
                    app.write_state(identity)
                    original = identity.state_file.read_bytes()
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        with self.assertRaises(subprocess.CalledProcessError):
                            app.stop(force=force, timeout_seconds=0)
                        self.assertEqual(output.getvalue(), "")
                        self.assertEqual(identity.state_file.read_bytes(), original)
                        fail_cleanup = False
                        app.stop(force=force, timeout_seconds=0)
                    self.assertFalse(identity.state_file.exists())

    def write_state(self, paths: Paths, name: str, cwd: Path) -> Path:
        state_file = paths.state_dir / f"{name}.json"
        state_file.write_text(
            json.dumps(
                {
                    "cwd": str(cwd),
                    "sandbox_id": name,
                    "unit_name": f"agentic-sandbox-{name}.service",
                    "machine_name": f"agentic-sandbox-{name}",
                    "image_dir": str(paths.image_dir),
                    "backend": "mkosi",
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return state_file

    def write_backend_state(
        self, paths: Paths, name: str, cwd: Path, backend: str
    ) -> Path:
        state_file = (
            paths.state_dir / f"{name}.json"
            if backend == "mkosi"
            else paths.state_dir / f"{backend}-{name}.json"
        )
        image_dir = paths.image_dir if backend == "mkosi" else paths.podman_image_dir
        state_file.write_text(
            json.dumps(
                {
                    "cwd": str(cwd),
                    "sandbox_id": name,
                    "unit_name": f"agentic-sandbox-{name}.service",
                    "machine_name": f"agentic-sandbox-{name}",
                    "image_dir": str(image_dir),
                    "backend": backend,
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return state_file

    def test_stop_all_stops_each_known_managed_vm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()
            first_cwd = root / "first"
            second_cwd = root / "second"
            first_cwd.mkdir()
            second_cwd.mkdir()
            first_state = self.write_state(paths, "first", first_cwd)
            second_state = self.write_state(paths, "second", second_cwd)

            stop_calls = []

            class FakeBackend:
                def create(self, identity, cwd, wait=False, backend_args=()):
                    raise AssertionError("create not expected")

                def ssh(self, identity, cwd, extra_args):
                    raise AssertionError("ssh not expected")

                def stop(self, identity, force, timeout_seconds, poll_interval_seconds):
                    stop_calls.append(
                        (
                            identity.unit_name,
                            force,
                            timeout_seconds,
                            poll_interval_seconds,
                        )
                    )
                    return True

                def rebuild(self):
                    raise AssertionError("rebuild not expected")

                def is_running(self, identity):
                    return True

                def is_known(self, identity):
                    return True

            app = AgenticSandbox(paths, cwd, backend=FakeBackend())

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                app.stop(all_sandboxes=True)

            self.assertEqual(
                stop_calls,
                [
                    ("agentic-sandbox-first.service", False, 30.0, 1.0),
                    ("agentic-sandbox-second.service", False, 30.0, 1.0),
                ],
            )
            self.assertFalse(first_state.exists())
            self.assertFalse(second_state.exists())
            self.assertEqual(
                output.getvalue().splitlines(),
                [
                    "stopped agentic-sandbox-first.service",
                    "stopped agentic-sandbox-second.service",
                ],
            )

    def test_stop_all_continues_after_a_removal_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            first = self.write_backend_state(paths, "first", root / "first", "podman")
            second = self.write_backend_state(paths, "second", root / "second", "podman")

            def runner(command, *, check, **kwargs):
                failed = (
                    command[:2] == ["podman", "rm"]
                    and command[-1] == "agentic-sandbox-first"
                )
                result = subprocess.CompletedProcess(command, 125 if failed else 0)
                if check:
                    result.check_returncode()
                return result

            backend = make_backend("podman", paths, runner=runner)
            app = AgenticSandbox(paths, root, backend=backend)
            output = io.StringIO()
            with (
                contextlib.redirect_stdout(output),
                self.assertRaises(subprocess.CalledProcessError) as error,
            ):
                app.stop(all_sandboxes=True, force=True)
            self.assertEqual(error.exception.returncode, 125)
            self.assertTrue(first.exists())
            self.assertFalse(second.exists())
            self.assertEqual(output.getvalue().splitlines(), ["stopped agentic-sandbox-second"])

    def test_stop_all_prunes_stale_state_and_reports_no_running_vms(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()
            stale_cwd = root / "stale"
            stale_cwd.mkdir()
            stale_state = self.write_state(paths, "stale", stale_cwd)

            class FakeBackend:
                def create(self, identity, cwd, wait=False, backend_args=()):
                    raise AssertionError("create not expected")

                def ssh(self, identity, cwd, extra_args):
                    raise AssertionError("ssh not expected")

                def stop(self, identity, force, timeout_seconds, poll_interval_seconds):
                    raise AssertionError("stop not expected")

                def rebuild(self):
                    raise AssertionError("rebuild not expected")

                def is_running(self, identity):
                    return False

                def is_known(self, identity):
                    return False

            app = AgenticSandbox(paths, cwd, backend=FakeBackend())

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                app.stop(all_sandboxes=True)

            self.assertFalse(stale_state.exists())
            self.assertEqual(
                output.getvalue().splitlines(),
                ["no managed sandboxes were running"],
            )

    def test_create_delegates_to_backend_and_writes_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()
            calls = []

            class FakeBackend:
                def create(
                    self, identity, backend_cwd, wait=False, backend_args=()
                ):
                    calls.append(
                        (identity.unit_name, backend_cwd, wait, list(backend_args))
                    )

                def wait_until_ready(self, identity):
                    state = json.loads(identity.state_file.read_text())
                    calls.append(("wait", state["sandbox_id"]))

                def ssh(self, identity, backend_cwd, extra_args):
                    raise AssertionError("ssh not expected")

                def stop(self, identity, force, timeout_seconds, poll_interval_seconds):
                    raise AssertionError("stop not expected")

                def rebuild(self):
                    raise AssertionError("rebuild not expected")

                def is_running(self, identity):
                    return False

                def is_known(self, identity):
                    return False

            app = AgenticSandbox(paths, cwd, backend=FakeBackend())

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                app.create(wait=True, backend_args=["--", "--qemu-smp", "4"])

            identity = app.identity_for()
            self.assertEqual(
                calls,
                [
                    (
                        identity.unit_name,
                        cwd.resolve(),
                        False,
                        ["--", "--qemu-smp", "4"],
                    ),
                    ("wait", identity.sandbox_id),
                ],
            )
            self.assertTrue(identity.state_file.exists())
            self.assertEqual(
                output.getvalue().splitlines(), [f"created {identity.unit_name}"]
            )

    def test_stop_all_only_uses_selected_backend_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()
            mkosi_cwd = root / "mkosi-project"
            podman_cwd = root / "podman-project"
            mkosi_cwd.mkdir()
            podman_cwd.mkdir()
            mkosi_state = self.write_backend_state(paths, "mkosi", mkosi_cwd, "mkosi")
            podman_state = self.write_backend_state(
                paths, "podman", podman_cwd, "podman"
            )
            stop_calls = []

            class FakeBackend:
                name = "podman"
                image_dir = paths.podman_image_dir

                def create(self, identity, cwd, wait=False, backend_args=()):
                    raise AssertionError("create not expected")

                def ssh(self, identity, cwd, extra_args):
                    raise AssertionError("ssh not expected")

                def stop(self, identity, force, timeout_seconds, poll_interval_seconds):
                    stop_calls.append(identity.unit_name)
                    return True

                def rebuild(self):
                    raise AssertionError("rebuild not expected")

                def is_running(self, identity):
                    return True

                def is_known(self, identity):
                    return True

            app = AgenticSandbox(paths, cwd, backend=FakeBackend())

            with contextlib.redirect_stdout(io.StringIO()):
                app.stop(all_sandboxes=True)

            self.assertEqual(stop_calls, ["agentic-sandbox-podman.service"])
            self.assertTrue(mkosi_state.exists())
            self.assertFalse(podman_state.exists())

    def test_podman_create_and_stop_messages_use_container_name_not_service(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()

            class FakeBackend:
                name = "podman"
                image_dir = paths.podman_image_dir

                def create(
                    self, identity, backend_cwd, wait=False, backend_args=()
                ):
                    return None

                def wait_until_ready(self, identity):
                    return None

                def ssh(self, identity, backend_cwd, extra_args):
                    raise AssertionError("ssh not expected")

                def stop(self, identity, force, timeout_seconds, poll_interval_seconds):
                    return True

                def rebuild(self):
                    raise AssertionError("rebuild not expected")

                def is_running(self, identity):
                    return False

                def is_known(self, identity):
                    return True

            app = AgenticSandbox(paths, cwd, backend=FakeBackend())
            identity = app.identity_for()
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                app.create()
                app.stop()

            self.assertEqual(
                output.getvalue().splitlines(),
                [
                    f"created {identity.machine_name}",
                    f"stopped {identity.machine_name}",
                ],
            )

    def test_podman_already_running_message_uses_container_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            cwd = root / "project"
            cwd.mkdir()

            class FakeBackend:
                name = "podman"
                image_dir = paths.podman_image_dir

                def create(
                    self, identity, backend_cwd, wait=False, backend_args=()
                ):
                    raise AssertionError("create not expected")

                def ssh(self, identity, backend_cwd, extra_args):
                    raise AssertionError("ssh not expected")

                def stop(self, identity, force, timeout_seconds, poll_interval_seconds):
                    raise AssertionError("stop not expected")

                def rebuild(self):
                    raise AssertionError("rebuild not expected")

                def is_running(self, identity):
                    return True

                def is_known(self, identity):
                    return True

            app = AgenticSandbox(paths, cwd, backend=FakeBackend())
            identity = app.identity_for()
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                app.create(wait=False)

            self.assertEqual(
                output.getvalue().splitlines(),
                [f"{identity.machine_name} is already running"],
            )


if __name__ == "__main__":
    unittest.main()
