import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentic_sandbox.main import (
    AgenticSandbox,
    AgenticSandboxError,
    build_parser,
    main,
    make_backend,
)

from tests.helpers import make_paths


class MainTests(unittest.TestCase):
    def test_parser_requires_backend(self) -> None:
        for command in ("create", "run", "exec", "list", "stop", "rebuild"):
            with self.subTest(command=command):
                stderr = io.StringIO()
                with (
                    patch("sys.stderr", stderr),
                    self.assertRaises(SystemExit) as raised,
                ):
                    build_parser().parse_args([command])

                self.assertEqual(raised.exception.code, 2)
                self.assertIn("required: -b/--backend", stderr.getvalue())

    def test_list_matches_live_names_to_selected_backend_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = make_paths(Path(tmpdir))
            fixtures = {}
            for backend in ("podman", "mkosi"):
                for directory in ("z project", "a", "stopped"):
                    name = f"{backend}-{directory[0]}"
                    state = {"cwd": f"/work/{directory}", "machine_name": name,
                             "unit_name": f"{name}.service"}
                    if backend == "mkosi":
                        state["vm_id"] = name
                    else:
                        state.update(backend=backend, sandbox_id=name)
                    fixtures[f"{name}.json"] = json.dumps(state)
            fixtures.update({"broken.json": "{", "invalid.json": "[]"})
            for filename, contents in fixtures.items():
                (paths.state_dir / filename).write_text(contents)

            names = ["podman-z", "mkosi-z", "unmanaged", "mkosi-a", "podman-a"]
            for backend, program, options, records in (
                ("podman", "podman", {"ps", "--filter", "status=running", "--format", "json"},
                 [{"Names": ["alias", name]} for name in names]),
                ("mkosi", "systemctl", {"--user", "list-units", "--type=service",
                                        "--state=active", "--output=json"},
                 [{"unit": f"{name}.service"} for name in names]),
            ):
                def runner(command, **kwargs):
                    self.assertEqual(command[0], program)
                    self.assertTrue(options.issubset(command))
                    return subprocess.CompletedProcess(command, 0, json.dumps(records).encode())

                with (
                    self.subTest(backend=backend),
                    patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                    patch("subprocess.run", side_effect=runner) as query,
                    patch("sys.stdout", io.StringIO()) as stdout,
                ):
                    self.assertEqual(main(["-b", backend, "list"]), 0)
                    query.assert_called_once()
                    rows = [line.split(maxsplit=1) for line in stdout.getvalue().splitlines()]
                    suffix = ".service" if backend == "mkosi" else ""
                    self.assertEqual(rows, [
                        ["NAME", "DIRECTORY"],
                        [f"{backend}-a{suffix}", "/work/a"],
                        [f"{backend}-z{suffix}", "/work/z project"],
                    ])
            self.assertEqual({p.name: p.read_text() for p in paths.state_dir.iterdir()}, fixtures)

    def test_list_without_state_skips_runtime_and_leaves_directory_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = make_paths(Path(tmpdir))
            paths.state_dir.rmdir()
            with (
                patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                patch("subprocess.run") as query,
                patch("sys.stdout", io.StringIO()) as stdout,
            ):
                self.assertEqual(main(["-b", "mkosi", "list"]), 0)
                query.assert_not_called()
                self.assertEqual(stdout.getvalue(), "no managed sandboxes are running\n")
                self.assertFalse(paths.state_dir.exists())

    def test_list_distinguishes_empty_and_failed_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = make_paths(Path(tmpdir))
            state = {"cwd": tmpdir, "vm_id": "vm", "machine_name": "vm", "unit_name": "vm.service"}
            (paths.state_dir / "vm.json").write_text(json.dumps(state))
            for code, output, error, expected_status, diagnostic in (
                (0, b"[]", b"", 0, ""),
                (1, b"", b"cannot connect to user bus", 1, "cannot connect to user bus"),
                (0, b"bad output", b"", 1, "invalid JSON"),
            ):
                def runner(command, **kwargs):
                    return subprocess.CompletedProcess(command, code, output, error)

                with (
                    self.subTest(output=output),
                    patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                    patch("subprocess.run", runner),
                    patch("sys.stdout", io.StringIO()) as stdout,
                    patch("sys.stderr", io.StringIO()) as stderr,
                ):
                    self.assertEqual(main(["-b", "mkosi", "list"]), expected_status)
                    if expected_status:
                        self.assertIn(diagnostic, stderr.getvalue())
                        self.assertEqual(stdout.getvalue(), "")
                    else:
                        self.assertEqual(stdout.getvalue(), "no managed sandboxes are running\n")

    def test_parser_accepts_explicit_backends(self) -> None:
        for option in ("--backend", "-b"):
            for backend in ("mkosi", "podman"):
                with self.subTest(option=option, backend=backend):
                    args = build_parser().parse_args([option, backend, "create"])
                    self.assertEqual(args.backend, backend)
                    self.assertEqual(args.command, "create")

    def test_parser_accepts_detached_for_run_and_exec(self) -> None:
        for command in ("run", "exec"):
            for flags, expected in (([], False), (["-d"], True), (["--detached"], True)):
                with self.subTest(command=command, flags=flags):
                    args = build_parser().parse_args(
                        ["-b", "podman", command, *flags, "--", "sleep", "10"]
                    )
                    self.assertEqual(args.detached, expected)
                    self.assertEqual(args.exec_args, ["--", "sleep", "10"])
        args = build_parser().parse_args(["-b", "podman", "run", "-qd", "sleep", "10"])
        self.assertTrue(args.quiet)
        self.assertTrue(args.detached)

    def test_parser_preserves_detached_flags_in_command_arguments(self) -> None:
        for command in ("run", "exec"):
            for forwarded in (
                ["--", "-d", "--detached"],
                ["example", "-d", "--detached"],
            ):
                with self.subTest(command=command, forwarded=forwarded):
                    args = build_parser().parse_args(
                        ["-b", "podman", command, *forwarded]
                    )
                    self.assertFalse(args.detached)
                    self.assertEqual(args.exec_args, forwarded)

    def test_detached_rejects_mkosi_before_lifecycle_operations(self) -> None:
        for command in ("run", "exec"):
            with (
                self.subTest(command=command),
                patch("agentic_sandbox.main.Paths.detect"),
                patch("agentic_sandbox.main.AgenticSandbox.create") as create,
                patch("agentic_sandbox.main.AgenticSandbox.prune_stale_state") as prune,
                patch("subprocess.run") as runner,
                patch("sys.stderr", io.StringIO()) as stderr,
            ):
                self.assertEqual(
                    main(["-b", "mkosi", command, "-d", "--", "sleep", "10"]), 1
                )
                create.assert_not_called()
                prune.assert_not_called()
                runner.assert_not_called()
                self.assertIn(
                    "--detached is only supported by the podman backend",
                    stderr.getvalue(),
                )

    def test_detached_requires_command_before_lifecycle_operations(self) -> None:
        for command in ("run", "exec"):
            for forwarded in ([], ["--"], [""], ["--", ""]):
                with (
                    self.subTest(command=command, forwarded=forwarded),
                    patch("agentic_sandbox.main.Paths.detect"),
                    patch("agentic_sandbox.main.AgenticSandbox.create") as create,
                    patch("agentic_sandbox.main.AgenticSandbox.prune_stale_state") as prune,
                    patch("subprocess.run") as runner,
                    patch("sys.stderr", io.StringIO()) as stderr,
                ):
                    self.assertEqual(
                        main(["-b", "podman", command, "--detached", *forwarded]), 1
                    )
                    create.assert_not_called()
                    prune.assert_not_called()
                    runner.assert_not_called()
                    self.assertIn("--detached requires a command", stderr.getvalue())

    def test_main_passes_detached_to_run_and_exec(self) -> None:
        for command, method in (("run", "run_sandbox"), ("exec", "exec_in_sandbox")):
            for option in ("-d", "--detached"):
                with (
                    self.subTest(command=command, option=option),
                    patch("agentic_sandbox.main.Paths.detect"),
                    patch("agentic_sandbox.main.make_backend"),
                    patch(
                        f"agentic_sandbox.main.AgenticSandbox.{method}", return_value=7
                    ) as execute,
                ):
                    self.assertEqual(
                        main(["-b", "podman", command, option, "--", "sleep", "10"]), 7
                    )
                    options = {"detached": True}
                    if command == "run":
                        options["quiet"] = False
                    execute.assert_called_once_with(["--", "sleep", "10"], **options)

    def test_create_waits_by_default_and_accepts_no_wait(self) -> None:
        for backend in ("mkosi", "podman"):
            for flags, expected in (
                ([], True), (["--wait"], True), (["--no-wait"], False)
            ):
                with self.subTest(backend=backend, flags=flags):
                    args = build_parser().parse_args(["-b", backend, "create", *flags])
                    self.assertEqual(args.wait, expected)
            args = build_parser().parse_args(
                ["-b", backend, "create", "--", "--no-wait"]
            )
            self.assertTrue(args.wait)
            self.assertEqual(args.backend_args, ["--", "--no-wait"])

    def test_no_wait_skips_readiness_for_running_sandbox(self) -> None:
        for backend_name in ("mkosi", "podman"):
            with (
                self.subTest(backend=backend_name),
                tempfile.TemporaryDirectory() as tmpdir,
            ):
                paths = make_paths(Path(tmpdir))

                class FakeBackend:
                    name = backend_name

                    def is_running(self, identity):
                        return True

                    def wait_until_ready(self, identity):
                        raise AssertionError("waiting not expected")

                with (
                    patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                    patch(
                        "agentic_sandbox.main.make_backend", return_value=FakeBackend()
                    ),
                ):
                    self.assertEqual(
                        main(["-b", backend_name, "create", "--no-wait", "-q"]), 0
                    )

    def test_podman_create_forwards_each_feature_independently(self) -> None:
        features = ("gui", "kvm", "graphics")
        for selected in (None, *features):
            with (
                self.subTest(selected=selected),
                patch("agentic_sandbox.main.Paths.detect"),
                patch("agentic_sandbox.main.make_backend"),
                patch("agentic_sandbox.main.AgenticSandbox.create") as create,
            ):
                argv = ["-b", "podman", "create"]
                if selected:
                    argv.append(f"--{selected}")
                self.assertEqual(main(argv), 0)
                create.assert_called_once()
                for feature in features:
                    self.assertEqual(create.call_args.kwargs[feature], feature == selected)

    def test_run_and_exec_only_accept_create_features_as_command_arguments(self) -> None:
        parser = build_parser()
        for option in ("--gui", "--kvm", "--graphics"):
            for command in ("run", "exec"):
                with self.subTest(option=option, command=command):
                    argv = ["-b", "podman", command]
                    with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                        parser.parse_args([*argv, option])
                    forwarded = ["--", "example", option]
                    self.assertEqual(parser.parse_args([*argv, *forwarded]).exec_args, forwarded)

    def test_mkosi_rejects_podman_features_before_setup(self) -> None:
        for option in ("--gui", "--kvm", "--graphics"):
            with (
                self.subTest(option=option),
                patch("agentic_sandbox.main.Paths.detect"),
                patch("agentic_sandbox.main.AgenticSandbox.ensure_directories") as setup,
                patch("agentic_sandbox.mkosi_backend.MkosiBackend.create") as create,
                patch("sys.stderr", io.StringIO()) as stderr,
            ):
                self.assertEqual(main(["-b", "mkosi", "create", option]), 1)
                setup.assert_not_called()
                create.assert_not_called()
                self.assertIn(f"{option} is only supported by the podman backend", stderr.getvalue())

    def test_parser_accepts_quiet_aliases(self) -> None:
        for command in ("create", "run"):
            for option in ("-q", "--quiet"):
                with self.subTest(command=command, option=option):
                    args = build_parser().parse_args(["-b", "podman", command, option])
                    self.assertTrue(args.quiet)

    def test_parser_forwards_quiet_flags_after_separator(self) -> None:
        for command, attribute in (("create", "backend_args"), ("run", "exec_args")):
            with self.subTest(command=command):
                args = build_parser().parse_args(
                    ["--backend", "podman", command, "--", "-q", "--quiet"]
                )

                self.assertFalse(args.quiet)
                self.assertEqual(getattr(args, attribute), ["--", "-q", "--quiet"])

    def test_quiet_suppresses_status_and_preserves_command_output(self) -> None:
        for command in ("create", "run"):
            for running in (False, True):
                for quiet_args in ([], ["--quiet"]):
                    with (
                        self.subTest(
                            command=command, running=running, flags=quiet_args
                        ),
                        tempfile.TemporaryDirectory() as tmpdir,
                    ):
                        paths = make_paths(Path(tmpdir))
                        calls = []

                        class FakeBackend:
                            name = "podman"
                            active = running

                            def is_running(self, identity):
                                return self.active

                            def create(
                                self, identity, cwd, wait=False, backend_args=()
                            ):
                                calls.append(("create", wait))
                                self.active = True

                            def wait_until_ready(self, identity):
                                calls.append(("wait",))

                            def ssh(self, identity, cwd, extra_args):
                                calls.append(("exec", list(extra_args)))
                                print("command output")
                                print("command error", file=sys.stderr)
                                return 7

                        stdout = io.StringIO()
                        stderr = io.StringIO()
                        forwarded = (
                            ["--", "example", "-q"] if command == "run" else []
                        )
                        with (
                            patch(
                                "agentic_sandbox.main.Paths.detect", return_value=paths
                            ),
                            patch(
                                "agentic_sandbox.main.make_backend",
                                return_value=FakeBackend(),
                            ),
                            patch("sys.stdout", stdout),
                            patch("sys.stderr", stderr),
                        ):
                            result = main(
                                [
                                    "--backend", "podman", command,
                                    *quiet_args, *forwarded,
                                ]
                            )

                        expected_calls = (
                            [("wait",)] if running else [("create", False), ("wait",)]
                        )
                        expected_output = (
                            "command output\n" if command == "run" else ""
                        )
                        if command == "run":
                            expected_calls.append(("exec", forwarded))
                        self.assertEqual(calls, expected_calls)
                        self.assertEqual(result, 7 if command == "run" else 0)
                        self.assertEqual(
                            stderr.getvalue(),
                            "command error\n" if command == "run" else "",
                        )
                        self.assertEqual(
                            len(list(paths.state_dir.glob("*.json"))), 1
                        )
                        if quiet_args:
                            self.assertEqual(stdout.getvalue(), expected_output)
                        else:
                            lines = stdout.getvalue().splitlines(keepends=True)
                            self.assertIn(
                                "already running" if running else "created", lines[0]
                            )
                            self.assertEqual("".join(lines[1:]), expected_output)

    def test_quiet_preserves_sandbox_errors(self) -> None:
        for command in ("create", "run"):
            with self.subTest(command=command):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch("agentic_sandbox.main.Paths.detect"),
                    patch("agentic_sandbox.main.make_backend"),
                    patch(
                        "agentic_sandbox.main.AgenticSandbox.create",
                        side_effect=AgenticSandboxError("startup failed"),
                    ),
                    patch("sys.stdout", stdout),
                    patch("sys.stderr", stderr),
                ):
                    result = main(["--backend", "podman", command, "-q"])

                self.assertEqual(result, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(
                    stderr.getvalue(), "agentic-sandbox: startup failed\n"
                )

    def test_main_dispatches_selected_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = make_paths(Path(tmpdir))
            selected = []

            class FakeApp:
                def __init__(self, paths_arg, cwd_arg, backend):
                    self.paths_arg = paths_arg
                    self.cwd_arg = cwd_arg
                    self.backend = backend

                def create(
                    self,
                    wait=False,
                    backend_args=(),
                    quiet=False,
                    gui=False,
                    kvm=False,
                    graphics=False,
                    mounts=(),
                    allow_unsafe_cwd=False,
                    strict=False,
                ):
                    selected.append((self.backend, wait, list(backend_args)))

            with (
                patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                patch(
                    "agentic_sandbox.main.make_backend", return_value="podman-backend"
                ),
                patch("agentic_sandbox.main.AgenticSandbox", FakeApp),
            ):
                result = main(
                    [
                        "--backend",
                        "podman",
                        "create",
                        "--wait",
                        "--",
                        "--cpus",
                        "2",
                    ]
                )

            self.assertEqual(result, 0)
            self.assertEqual(
                selected, [("podman-backend", True, ["--", "--cpus", "2"])]
            )

    def test_create_rejects_extra_arguments_without_separator(self) -> None:
        for backend in ("mkosi", "podman"):
            for extra in (["foo"], ["foo", "--cpus", "2"]):
                with (
                    self.subTest(backend=backend, extra=extra),
                    patch("agentic_sandbox.main.Paths.detect"),
                    patch("agentic_sandbox.main.AgenticSandbox.ensure_directories") as setup,
                    patch("subprocess.run") as runner,
                    patch("sys.stderr", io.StringIO()) as stderr,
                ):
                    self.assertEqual(main(["-b", backend, "create", *extra]), 1)
                    setup.assert_not_called()
                    runner.assert_not_called()
                    self.assertIn("pass backend options after --", stderr.getvalue())

    def test_create_rejects_backend_args_for_existing_sandbox(self) -> None:
        for backend_name, running in (
            ("mkosi", True),
            ("podman", True),
            ("podman", False),
        ):
            with (
                self.subTest(backend=backend_name, running=running),
                tempfile.TemporaryDirectory() as tmpdir,
            ):
                root = Path(tmpdir)
                paths = make_paths(root)
                cwd = root / "project"
                cwd.mkdir()
                commands = []

                def runner(command, **kwargs):
                    commands.append(command)
                    if command[:3] == ["systemctl", "--user", "is-active"]:
                        return subprocess.CompletedProcess(command, 0, "active\n", "")
                    if command[:3] == ["podman", "container", "exists"]:
                        return subprocess.CompletedProcess(command, 0, "", "")
                    if command[:3] == ["podman", "container", "inspect"]:
                        return subprocess.CompletedProcess(
                            command, 0, f"{str(running).lower()}\n", ""
                        )
                    return subprocess.CompletedProcess(command, 0, "", "")

                backend = make_backend(
                    backend_name, paths, runner=runner, error_type=AgenticSandboxError
                )
                app = AgenticSandbox(paths, cwd, backend=backend)

                with self.assertRaisesRegex(
                    AgenticSandboxError, "stop and recreate it to apply backend options"
                ):
                    app.create(backend_args=["--", "--example"], wait=False, quiet=True)
                self.assertFalse(
                    any(
                        cmd[0] == "systemd-run"
                        or cmd[:2] in (["podman", "create"], ["podman", "start"])
                        for cmd in commands
                    )
                )
                if running:
                    app.create(backend_args=["--"], wait=False, quiet=True)

    def test_create_refuses_unsafe_cwd_unless_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            claude_dir = paths.home / ".claude"
            claude_dir.mkdir()
            config_dir = paths.home / ".config"
            config_dir.mkdir()
            unsafe_dirs = (
                Path("/"),
                paths.home,
                root,
                Path("/etc"),
                Path("/usr/bin"),
                Path("/var"),
                paths.data_dir,
                paths.state_dir,
                claude_dir,
                config_dir,
            )
            for cwd in unsafe_dirs:
                with (
                    self.subTest(cwd=cwd),
                    patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                    patch("agentic_sandbox.main.Path.cwd", return_value=cwd),
                    patch("subprocess.run") as runner,
                    patch("sys.stderr", io.StringIO()) as stderr,
                ):
                    self.assertEqual(main(["-b", "podman", "create"]), 1)
                    runner.assert_not_called()
                    self.assertIn("--allow-unsafe-cwd", stderr.getvalue())

            calls = []

            class FakeBackend:
                name = "podman"
                active = False

                def is_running(self, identity):
                    return self.active

                def is_known(self, identity):
                    return self.active

                def create(self, identity, cwd, wait=False, backend_args=()):
                    calls.append(("create", cwd))
                    self.active = True

                def wait_until_ready(self, identity):
                    calls.append(("wait",))

                def ssh(self, identity, cwd, extra_args):
                    calls.append(("exec", list(extra_args)))
                    return 0

            backend = FakeBackend()
            with (
                patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                patch("agentic_sandbox.main.Path.cwd", return_value=paths.home),
                patch("agentic_sandbox.main.make_backend", return_value=backend),
            ):
                self.assertEqual(
                    main(["-b", "podman", "create", "--allow-unsafe-cwd", "-q"]), 0
                )
                self.assertEqual(
                    main(["-b", "podman", "run", "-q", "--", "true"]), 0
                )
            self.assertEqual(
                calls,
                [
                    ("create", paths.home.resolve()),
                    ("wait",),
                    ("wait",),
                    ("exec", ["--", "true"]),
                ],
            )

    def test_create_forwards_strict_for_both_backends(self) -> None:
        for backend in ("mkosi", "podman"):
            with (
                self.subTest(backend=backend),
                patch("agentic_sandbox.main.Paths.detect"),
                patch("agentic_sandbox.main.make_backend"),
                patch("agentic_sandbox.main.AgenticSandbox.create") as create,
            ):
                self.assertEqual(main(["-b", backend, "create", "--strict"]), 0)
                self.assertTrue(create.call_args.kwargs["strict"])
        parser = build_parser()
        for option in ("--strict", "--allow-unsafe-cwd"):
            for command in ("run", "exec"):
                with (
                    self.subTest(option=option, command=command),
                    patch("sys.stderr", io.StringIO()),
                    self.assertRaises(SystemExit),
                ):
                    parser.parse_args(["-b", "podman", command, option])
