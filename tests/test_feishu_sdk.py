"""Offline SDK provisioning checks. No real package or network access."""

import importlib.metadata
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_learning_runtime import feishu_sdk as sdk
from local_learning_runtime.core import RuntimeErrorBase


class FeishuSDKTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "private home"
        self.target = sdk._target(self.home)
        self.packages = {"pip": object()}
        for mock in [patch.object(sdk.importlib.util, "find_spec", side_effect=self.packages.get),
                     patch.object(sys, "path", list(sys.path))]:
            mock.start()
            self.addCleanup(mock.stop)
        version = patch.object(importlib.metadata, "version", return_value="1.10.0")
        self.version = version.start()
        self.addCleanup(version.stop)
        run = patch.object(subprocess, "run", side_effect=self.command)
        self.run = run.start()
        self.addCleanup(run.stop)

    def command(self, args, **kwargs):
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(kwargs[stream], subprocess.DEVNULL)
        self.assertTrue(kwargs["check"])
        self.assertGreater(kwargs["timeout"], 0)
        if "pip" in args:
            self.assertNotIn("--isolated", args)
            self.assertNotIn("--index-url", args)
            self.assertIn("--no-input", args)
            self.assertIn("--disable-pip-version-check", args)
            self.assertIn("--only-binary=:all:", args)
            self.assertIn("lark-oapi==1.10.0", args)
            staging = Path(args[args.index("--target") + 1])
            self.assertTrue(staging.is_relative_to(self.home))
            self.assertNotEqual(staging, self.target)
            for name in ("lark_oapi/__init__.py", "lark_oapi-1.10.0.dist-info/METADATA"):
                file = staging / name
                file.parent.mkdir(parents=True)
                file.touch()
        elif "-c" in args:
            self.assertIn("register_app", args[-2])
            self.assertIn("addons", args[-2])
            if args[-1]:
                self.assertIn("-S", args)
                self.assertTrue(sdk._prepared(Path(args[-1])))
        else:
            self.assertIn("venv", args)
            self.assertTrue(Path(args[-1]).is_relative_to(self.home))

    def test_status_and_activation_do_not_install(self):
        original = list(sys.path)
        self.assertFalse(sdk.sdk_available(self.home))
        sdk.activate_sdk(self.home)
        self.assertFalse(self.home.exists())
        self.assertEqual(original, sys.path)
        self.run.assert_not_called()

    def test_existing_compatible_environment_requires_no_install(self):
        self.packages["lark_oapi"] = object()
        for value in ("1.10.0", "1.11", "1.12.1.post1"):
            self.version.return_value = value
            self.assertTrue(sdk.sdk_available(self.home))
        self.run.assert_not_called()
        sdk.ensure_sdk(self.home)
        self.run.assert_called_once()
        self.assertIn("-c", self.run.call_args.args[0])
        self.assertFalse(self.home.exists())

    def test_reject_incompatible_versions_and_stage_private_fallback(self):
        self.packages["lark_oapi"] = object()
        for value in ("1.9.99", "2.0.0", "1.10.0rc1", "unknown", ""):
            self.version.return_value = value
            self.assertFalse(sdk.sdk_available(self.home), value)
        self.version.side_effect = importlib.metadata.PackageNotFoundError
        self.assertFalse(sdk.sdk_available(self.home))
        self.version.side_effect = None
        self.version.return_value = "1.9.0"
        self.run.assert_not_called()
        sdk.ensure_sdk(self.home)
        self.assertTrue(sdk.sdk_available(self.home))
        self.assertNotIn(str(self.target), sys.path)
        if os.name == "posix":
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.run.call_count, 2)
        sdk.ensure_sdk(self.home)
        self.assertEqual(self.run.call_count, 3)
        sdk.activate_sdk(self.home)
        sdk.activate_sdk(self.home)
        self.assertEqual(sys.path[0], str(self.target))
        self.assertEqual(sys.path.count(str(self.target)), 1)

    def test_existing_version_with_broken_import_falls_back(self):
        self.packages["lark_oapi"] = object()

        def fail_venv(args, **kwargs):
            if args[-1] == "":
                raise subprocess.CalledProcessError(1, args)
            self.command(args, **kwargs)

        self.run.side_effect = fail_venv
        sdk.ensure_sdk(self.home)
        sdk.activate_sdk(self.home)
        self.assertEqual(sys.path[0], str(self.target))

    def test_missing_pip_bootstraps_disposable_venv(self):
        del self.packages["pip"]
        sdk.ensure_sdk(self.home)
        bootstrap, install, probe = [call.args[0] for call in self.run.call_args_list]
        self.assertEqual(bootstrap[0], sys.executable)
        venv = Path(bootstrap[-1])
        self.assertEqual(Path(install[0]), venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        self.assertFalse(venv.exists())
        self.assertEqual(probe[0], sys.executable)

    def test_failed_install_and_probe_leave_no_partial_packages_or_diagnostics(self):
        for failure in (subprocess.TimeoutExpired("private", 1), OSError("private"),
                        subprocess.CalledProcessError(1, "private", stderr=b"private")):
            self.run.side_effect = failure
            with self.assertRaises(RuntimeErrorBase) as raised:
                sdk.ensure_sdk(self.home)
            self.assertNotIn("private", str(raised.exception))
            self.assertFalse(sdk.sdk_available(self.home))

        def fail_probe(args, **kwargs):
            self.command(args, **kwargs)
            if "-c" in args:
                self.assertFalse(sdk.sdk_available(self.home))
                raise subprocess.CalledProcessError(1, args)

        self.run.side_effect = fail_probe
        with self.assertRaisesRegex(RuntimeErrorBase, "验证失败"):
            sdk.ensure_sdk(self.home)
        self.assertEqual(list(self.home.iterdir()), [self.home / "feishu-sdk.lock"])
        self.run.side_effect = self.command
        sdk.ensure_sdk(self.home)
        self.assertTrue(sdk.sdk_available(self.home))

    def test_repair_does_not_replace_previous_install_before_validation(self):
        sdk.ensure_sdk(self.home)
        old = self.target / "broken"
        old.touch()

        def reject_broken(args, **kwargs):
            self.command(args, **kwargs)
            if "-c" in args:
                self.assertTrue(old.exists())
                if Path(args[-1]) == self.target:
                    raise subprocess.CalledProcessError(1, args)

        self.run.side_effect = reject_broken
        sdk.ensure_sdk(self.home)
        self.assertFalse(old.exists())
        self.assertTrue(sdk.sdk_available(self.home))

    def test_concurrent_install_does_not_race_writer(self):
        with patch.object(sdk, "lock_file_exclusive", return_value=False):
            with self.assertRaisesRegex(RuntimeErrorBase, "正在准备"):
                sdk.ensure_sdk(self.home)
        self.run.assert_not_called()
