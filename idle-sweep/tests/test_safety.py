"""Keeps the scanner and the hook unable to stop, kill, delete or write anything.

Load-bearing, like disk-cleanup's test_safety.py: stopping and killing belong in SKILL.md,
after the user approves the named items. If a change seems to need one of these checks
weakened, the change is wrong.
"""
import ast
import sys
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
SCAN = SKILL / "scripts" / "scan.py"
HOOK = SKILL / "hooks" / "session_alert.py"
sys.path.insert(0, str(SKILL / "scripts"))

import scan  # noqa: E402

EXPECTED_READ_ONLY = {
    ("docker", "ps"),
    ("docker", "inspect"),
    ("docker", "images"),
    ("docker", "volume", "ls"),
    ("docker", "network", "ls"),
    ("docker", "stats", "--no-stream"),
    ("ps",),
    ("lsof",),
    ("brew", "services", "info"),
}

# Attribute calls that change state or start processes outside run_read.
FORBIDDEN_ATTR_CALLS = {
    ("os", "kill"), ("os", "killpg"), ("os", "system"), ("os", "popen"),
    ("os", "remove"), ("os", "unlink"), ("os", "rmdir"), ("os", "removedirs"),
    ("os", "rename"), ("os", "renames"), ("os", "replace"), ("os", "truncate"),
    ("os", "fork"), ("os", "execv"), ("os", "execvp"), ("os", "execve"),
    ("os", "spawnv"), ("os", "spawnvp"), ("os", "posix_spawn"), ("os", "posix_spawnp"),
    ("shutil", "rmtree"), ("shutil", "move"), ("shutil", "copy"), ("shutil", "copytree"),
    ("subprocess", "Popen"), ("subprocess", "call"), ("subprocess", "check_call"),
    ("subprocess", "check_output"), ("subprocess", "getoutput"),
    ("subprocess", "getstatusoutput"),
}
# "replace" is not listed: str.replace is everywhere. Path.replace is the one to watch for
# in review; os.replace is caught above.
FORBIDDEN_METHODS = {"unlink", "rmdir", "rename", "touch", "write_text",
                     "write_bytes", "symlink_to", "hardlink_to", "chmod", "send_signal",
                     "terminate"}
FORBIDDEN_IMPORTS = {"signal", "ctypes", "pty", "multiprocessing", "socket", "urllib",
                     "http", "requests"}

MUST_REFUSE = [
    ["docker", "stop", "x"], ["docker", "rm", "x"], ["docker", "rmi", "x"],
    ["docker", "kill", "x"], ["docker", "system", "prune"], ["docker", "volume", "rm", "v"],
    ["docker", "network", "rm", "n"], ["docker", "compose", "-p", "x", "stop"],
    ["docker", "stats"],  # streams forever without --no-stream
    ["kill", "1"], ["pkill", "node"], ["brew", "services", "stop", "redis"],
    ["brew", "services", "kill", "redis"], ["supabase", "stop"], ["osascript", "-e", "x"],
    ["sh", "-c", "ps"], ["bash", "-c", "docker ps"],
]


def tree(path):
    return ast.parse(path.read_text(), filename=str(path))


def attr_calls(module):
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            base = node.func.value
            yield node, (base.id if isinstance(base, ast.Name) else None), node.func.attr


def enclosing_functions(module):
    """Map each node id to the name of the function it sits in."""
    owner = {}
    for fn in ast.walk(module):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                owner[id(node)] = fn.name
    return owner


def leading_strings(node):
    """The constant strings an argv expression starts with: [..] or [..] + x."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return leading_strings(node.left)
    if isinstance(node, ast.List):
        out = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.append(elt.value)
            else:
                break
        return out
    return None


class SharedChecks:
    path = None

    def test_no_forbidden_imports(self):
        for node in ast.walk(tree(self.path)):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [(node.module or "").split(".")[0]]
            bad = set(names) & FORBIDDEN_IMPORTS
            self.assertFalse(bad, "%s imports %s" % (self.path.name, bad))

    def test_no_state_changing_calls(self):
        for node, base, attr in attr_calls(tree(self.path)):
            self.assertNotIn((base, attr), FORBIDDEN_ATTR_CALLS,
                             "%s:%d calls %s.%s" % (self.path.name, node.lineno, base, attr))
            self.assertNotIn(attr, FORBIDDEN_METHODS,
                             "%s:%d calls .%s()" % (self.path.name, node.lineno, attr))

    def test_no_eval_or_exec(self):
        for node in ast.walk(tree(self.path)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, {"eval", "exec", "compile", "__import__"})


class TestScanner(SharedChecks, unittest.TestCase):
    path = SCAN

    def test_allowlist_is_exactly_the_reviewed_set(self):
        self.assertEqual(set(scan.READ_ONLY_COMMANDS), EXPECTED_READ_ONLY)

    def test_run_read_refuses_everything_else(self):
        for argv in MUST_REFUSE:
            with self.assertRaises(ValueError, msg=argv):
                scan.run_read(argv)

    def test_one_subprocess_call_and_it_is_inside_run_read(self):
        module = tree(SCAN)
        owner = enclosing_functions(module)
        calls = [n for n, base, attr in attr_calls(module) if base == "subprocess"]
        self.assertEqual(len(calls), 1, "subprocess used outside run_read")
        self.assertEqual(owner.get(id(calls[0])), "run_read")
        self.assertEqual(calls[0].func.attr, "run")

    def test_every_run_read_call_names_an_allowlisted_command(self):
        found = 0
        for node in ast.walk(tree(SCAN)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "run_read"):
                found += 1
                argv = leading_strings(node.args[0])
                self.assertIsNotNone(argv, "line %d: argv is not a list literal" % node.lineno)
                self.assertTrue(scan.is_read_only(argv),
                                "line %d: %r is not allowlisted" % (node.lineno, argv))
        self.assertGreater(found, 0)

    def test_scanner_opens_no_file_for_writing(self):
        for node in ast.walk(tree(SCAN)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == "open":
                self.fail("scan.py:%d calls open(); read files with Path.read_text"
                          % node.lineno)
        for node, base, attr in attr_calls(tree(SCAN)):
            self.assertNotIn(attr, {"mkdir", "makedirs"},
                             "scan.py:%d creates a folder" % node.lineno)
            self.assertNotEqual((base, attr), ("os", "open"),
                                "scan.py:%d opens a raw fd" % node.lineno)


class TestHook(SharedChecks, unittest.TestCase):
    path = HOOK

    def test_hook_runs_no_process_itself(self):
        for node in ast.walk(tree(HOOK)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                self.assertNotIn("subprocess", names)

    def test_only_write_is_the_state_file_in_save_state(self):
        module = tree(HOOK)
        owner = enclosing_functions(module)
        opens = [n for n in ast.walk(module) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "open"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(owner.get(id(opens[0])), "save_state")
        target, mode = opens[0].args[0], opens[0].args[1]
        self.assertTrue(isinstance(target, ast.Name) and target.id == "STATE_FILE")
        self.assertEqual(mode.value, "w")

    def test_lock_is_a_read_only_open_of_the_cache_dir(self):
        module = tree(HOOK)
        owner = enclosing_functions(module)
        raw = [n for n, base, attr in attr_calls(module) if (base, attr) == ("os", "open")]
        self.assertEqual(len(raw), 1)
        call = raw[0]
        self.assertEqual(owner.get(id(call)), "scan_lock")
        self.assertTrue(isinstance(call.args[0], ast.Name) and call.args[0].id == "CACHE_DIR")
        flags = call.args[1]
        self.assertEqual((flags.value.id, flags.attr), ("os", "O_RDONLY"),
                         "the lock must open the folder read-only, with no other flags")

    def test_state_file_lives_in_the_cache_dir(self):
        sys.path.insert(0, str(HOOK.parent))
        import session_alert
        self.assertEqual(session_alert.STATE_FILE.parent,
                         Path.home() / ".cache" / "idle-sweep")


if __name__ == "__main__":
    unittest.main()
