import json
from pathlib import Path
import tempfile
import unittest

from local_learning_runtime.tool_targets import tool_targets


class ToolTargetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.shell = self.root / "shell"
        self.repo = self.root / "other repo"
        self.shell.mkdir()
        self.repo.mkdir()

    def targets(self, name, args):
        return tool_targets({"tool_name": name, "tool_input": args}, self.shell)

    def test_explicit_shell_directory_in_both_client_formats(self):
        self.assertEqual(self.targets("exec_command", {"workdir": str(self.repo), "cmd": "ls"}), [self.repo])
        event = {"toolName": "run_in_terminal", "toolArgs": json.dumps({"workingDirectory": "../other repo"})}
        self.assertEqual(tool_targets(event, self.shell), [self.repo])
        self.assertEqual(self.targets("functions.exec_command", {"cwd": "./"}), [self.shell])
        self.assertEqual(self.targets("bash", {"cwd": str(self.repo), "workdir": "."}), [])

    def test_structured_file_targets_preserve_distinct_roots_and_resolve_local_urls(self):
        path = self.repo / "new file.py"
        self.assertEqual(self.targets("read_file", {"filePath": str(path)}), [path])
        self.assertEqual(self.targets("Read", {"file_path": "file.py", "cwd": str(self.repo)}),
                         [self.repo / "file.py"])
        self.assertEqual(self.targets("view", {"uri": path.as_uri().replace("file:///", "file://localhost/")}),
                         [path])
        self.assertEqual(self.targets("multi_replace_string_in_file", {"replacements": [
            {"filePath": str(path)}, {"filePath": "here.py"}, {"filePath": path.as_uri()}]}),
            [path, self.shell / "here.py"])
        self.assertEqual(self.targets("edit", {"files": [str(path), {"path": "../other repo/new file.py"}]}),
                         [path])

    def test_patch_headers_only_including_moves(self):
        patch = ("*** Begin Patch\n*** Update File: one.py\n*** Move to: two.py\n@@\n"
                 "-old\n+*** Add File: ignored.py\n*** Delete File: ../other repo/old.py\n"
                 "*** Add File: new.py\n+new\n*** End Patch\n")
        paths = [self.shell / "one.py", self.shell / "two.py", self.repo / "old.py", self.shell / "new.py"]
        for args in (patch, {"input": patch}, json.dumps({"patch": patch.replace("\n", "\r\n")})):
            self.assertEqual(self.targets("apply_patch", args), paths)
        self.assertEqual(self.targets("apply_patch", patch[:-15]), [])
        self.assertEqual(self.targets("apply_patch", "*** Begin Patch\n*** Move to: misdirect\n*** End Patch"), [])
        self.assertEqual(self.targets("apply_patch", "*** Begin Patch\n*** End Patch"), [])

    def test_no_location_from_output_text_names_or_commands(self):
        text = "git -C " + str(self.repo) + " status"
        event = {"tool_name": "exec_command", "tool_input": {"cmd": text, "command": text},
                 "tool_response": {"workdir": str(self.repo), "text": text}, "prompt": text}
        self.assertIsNone(tool_targets(event, self.shell))
        self.assertIsNone(self.targets("exec_command", text))
        self.assertIsNone(self.targets("view", {"text": text}))
        self.assertIsNone(self.targets("unrelated", {"workdir": str(self.repo)}))
        self.assertIsNone(tool_targets({"toolName": "edit"}, self.shell))

    def test_invalid_locations_reject_whole_input(self):
        for bad in (None, 3, "", "x" * 4097, "file://remote/share", "https://example.org/project",
                    "file:relative", "file:///invalid%00path", "file:///invalid%xx", "//server/share", "a\nb"):
            with self.subTest(value=str(bad)[:32]):
                self.assertEqual(self.targets("edit", {"paths": [str(self.repo), bad]}), [])
        self.assertEqual(self.targets("Edit", {"paths": ["a"] * 25}), [])
        self.assertEqual(self.targets("Write", {"files": [{"unknown": "x"}]}), [])
        self.assertEqual(self.targets("bash", "{bad"), [])
        self.assertEqual(self.targets("bash", {"workdir": {}}), [])
