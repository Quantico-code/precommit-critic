import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import precommit_critic as pc


def make_diff(path, lines, start=1, new_file=False):
    """Build a minimal unified diff that adds `lines` to `path`."""
    count = len(lines)
    head = "diff --git a/%s b/%s\n" % (path, path)
    if new_file:
        head += "new file mode 100644\n"
    head += "--- %s\n+++ b/%s\n" % ("/dev/null" if new_file else "a/" + path, path)
    head += "@@ -1,0 +%d,%d @@\n" % (start, count)
    return head + "".join("+" + line + "\n" for line in lines)


def run_cli(args, cwd=None):
    out, err = io.StringIO(), io.StringIO()
    old = os.getcwd()
    try:
        if cwd:
            os.chdir(cwd)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pc.main(args)
    finally:
        os.chdir(old)
    return code, out.getvalue(), err.getvalue()


def findings_for(path, lines, start=1):
    files = [f for f in pc.parse_diff(make_diff(path, lines, start)) if not pc.should_skip(f)]
    return pc.run_rules(files)


class TestDiffParser(unittest.TestCase):
    def test_parse_files_and_hunks(self):
        text = make_diff("a.py", ["x = 1"]) + make_diff("b.py", ["y = 2"])
        files = pc.parse_diff(text)
        self.assertEqual([f.path for f in files], ["a.py", "b.py"])
        self.assertEqual(len(files[0].hunks), 1)

    def test_parse_added_line_numbers(self):
        files = pc.parse_diff(make_diff("a.py", ["one", "two", "three"], start=10))
        self.assertEqual([n for n, _ in files[0].added()], [10, 11, 12])
        self.assertEqual(files[0].added()[0][1], "one")

    def test_parse_new_file(self):
        files = pc.parse_diff(make_diff("new.py", ["x = 1"], new_file=True))
        self.assertTrue(files[0].is_new)
        self.assertEqual(files[0].path, "new.py")

    def test_parse_binary(self):
        text = (
            "diff --git a/logo.png b/logo.png\n"
            "new file mode 100644\n"
            "Binary files /dev/null and b/logo.png differ\n"
        )
        files = pc.parse_diff(text)
        self.assertTrue(files[0].is_binary)
        self.assertTrue(pc.should_skip(files[0]))

    def test_removed_line_that_looks_like_a_header(self):
        text = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old comment\n"
            "+# new comment\n"
            " keep\n"
        )
        files = pc.parse_diff(text)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].path, "a.py")
        self.assertEqual([t for _, t in files[0].added()], ["# new comment"])

    def test_context_lines_get_both_numbers(self):
        text = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -5,2 +5,3 @@\n"
            " keep\n"
            "+added\n"
            " tail\n"
        )
        files = pc.parse_diff(text)
        kinds = [(l.kind, l.old_no, l.new_no) for l in files[0].hunks[0].lines]
        self.assertEqual(kinds, [(" ", 5, 5), ("+", None, 6), (" ", 6, 7)])


class TestRules(unittest.TestCase):
    def test_debug_print(self):
        found = findings_for("src/app.py", ['print("here")'])
        self.assertEqual([f.rule for f in found], ["CRIT001"])

    def test_debug_skips_test_files(self):
        found = findings_for("tests/test_app.py", ['print("here")'])
        self.assertNotIn("CRIT001", [f.rule for f in found])

    def test_debug_ignores_pprint(self):
        found = findings_for("src/app.py", ["pprint(data)"])
        self.assertEqual(found, [])

    def test_conflict_markers(self):
        found = findings_for("src/app.py", ["<<<<<<< HEAD", "=======", ">>>>>>> other"])
        self.assertEqual([f.rule for f in found], ["CRIT002", "CRIT002", "CRIT002"])

    def test_equals_line_alone_is_not_a_conflict(self):
        found = findings_for("docs/readme.rst", ["======="])
        self.assertEqual(found, [])

    def test_secret_aws_key(self):
        found = findings_for("src/aws.py", ['key = "AKIAIOSFODNN7EXAMPLE"'])
        self.assertEqual([f.rule for f in found], ["CRIT003"])

    def test_secret_password(self):
        found = findings_for("src/db.py", ['password = "hunter2prod"'])
        self.assertEqual([f.rule for f in found], ["CRIT003"])

    def test_password_placeholder_is_ignored(self):
        found = findings_for("src/db.py", ['password = "your_password_here"'])
        self.assertEqual(found, [])

    def test_high_entropy_string(self):
        token = "Zx9Qm2Lp7Rt4Vn8Kc3Wb6Yh1Jd5Gf0Ss"
        self.assertTrue(pc.looks_like_secret(token))
        found = findings_for("src/net.py", ['token = "%s"' % token])
        self.assertEqual([f.rule for f in found], ["CRIT003"])

    def test_low_entropy_and_hashes_are_ignored(self):
        self.assertFalse(pc.looks_like_secret("a" * 40))
        self.assertFalse(pc.looks_like_secret("a3f9c2e1b7d84f60a1c3e5b7d9f10234a5c7e9b1"))
        self.assertFalse(pc.looks_like_secret("http://example.com/" + "a" * 40))

    def test_todo(self):
        found = findings_for("src/app.py", ["# TODO: add backoff"])
        self.assertEqual([f.rule for f in found], ["CRIT004"])

    def test_long_line(self):
        found = findings_for("src/app.py", ["x = " + "1" * 250])
        self.assertEqual([f.rule for f in found], ["CRIT006"])

    def test_trailing_whitespace_python_only(self):
        self.assertEqual([f.rule for f in findings_for("a.py", ["x = 1 "])], ["CRIT007"])
        self.assertEqual(findings_for("a.txt", ["x = 1 "]), [])

    def test_mixed_indentation(self):
        found = findings_for("a.py", [" \tx = 1"])
        self.assertEqual([f.rule for f in found], ["CRIT007"])

    def test_test_file_without_new_test(self):
        found = findings_for("tests/test_app.py", ["assert load('x')"])
        self.assertEqual([f.rule for f in found], ["CRIT008"])

    def test_test_file_with_new_test(self):
        found = findings_for("tests/test_app.py", ["def test_load():", "    assert True"])
        self.assertEqual(found, [])

    def test_big_file(self):
        found = findings_for("src/big.py", ["x = %d" % i for i in range(501)])
        self.assertEqual([f.rule for f in found], ["CRIT005"])

    def test_skip_lockfile_and_minified(self):
        self.assertTrue(pc.should_skip(pc.FileDiff(path="package-lock.json")))
        self.assertTrue(pc.should_skip(pc.FileDiff(path="web/app.min.js")))
        self.assertFalse(pc.should_skip(pc.FileDiff(path="web/app.js")))


class TestModelPass(unittest.TestCase):
    def test_chunking_by_bytes(self):
        lines = [(i, "x" * 100) for i in range(1, 6)]
        chunks = list(pc.chunk_lines(lines, 250))
        self.assertEqual([len(c) for c in chunks], [2, 2, 1])
        self.assertEqual(chunks[0][0][0], 1)

    def test_citations_must_match_path_and_line(self):
        text = (
            "a.py:12: possible None dereference\n"
            "b.py:12: wrong file\n"
            "a.py:99: line not in chunk\n"
            "a.py:13: this one is fine\n"
            "NONE\n"
            "no citation here\n"
        )
        notes = pc.parse_citations(text, "a.py", [12, 13])
        self.assertEqual([n["line"] for n in notes], [12, 13])

    def test_model_review_uses_generate(self):
        files = [pc.FileDiff(path="a.py", hunks=[pc.Hunk("@@", 1, 1, [pc.DiffLine("+", "x", None, 1)])])]
        calls = []

        def fake(prompt, model, host, timeout):
            calls.append(prompt)
            return "a.py:1: this can raise KeyError"

        notes, skipped, failed = pc.model_review(files, generate=fake)
        self.assertEqual(len(calls), 1)
        self.assertEqual(skipped, 0)
        self.assertEqual(failed, 0)
        self.assertIn("File: a.py", calls[0])
        self.assertIn("1: x", calls[0])
        self.assertEqual(notes[0]["line"], 1)

    def test_model_review_stops_at_budget(self):
        lines = [(i, "x" * 100) for i in range(1, 7)]
        files = [
            pc.FileDiff(
                path="a.py",
                hunks=[pc.Hunk("@@", 1, 1, [pc.DiffLine("+", t, None, n) for n, t in lines])],
            )
        ]
        calls = []

        def fake(prompt, model, host, timeout):
            calls.append(prompt)
            return "NONE"

        notes, skipped, failed = pc.model_review(files, max_bytes=250, budget=0.0, generate=fake)
        self.assertEqual(calls, [])
        self.assertEqual(skipped, 3)
        self.assertEqual(failed, 0)
        self.assertEqual(notes, [])

    def test_model_failure_stops_the_pass(self):
        lines = [(i, "x" * 100) for i in range(1, 7)]
        files = [
            pc.FileDiff(
                path="a.py",
                hunks=[pc.Hunk("@@", 1, 1, [pc.DiffLine("+", t, None, n) for n, t in lines])],
            )
        ]
        calls = []

        def fake(prompt, model, host, timeout):
            calls.append(prompt)
            return None

        notes, skipped, failed = pc.model_review(files, max_bytes=250, generate=fake)
        self.assertEqual(len(calls), 1)
        self.assertEqual(failed, 1)
        self.assertEqual(notes, [])

    def test_model_present(self):
        models = ["qwen3:4b", "llama3:8b"]
        self.assertTrue(pc.model_present(models, "qwen3:4b"))
        self.assertTrue(pc.model_present(models, "qwen3"))
        self.assertFalse(pc.model_present(models, "mistral:7b"))
        self.assertFalse(pc.model_present([], "qwen3:4b"))


class TestCli(unittest.TestCase):
    def write_diff(self, directory, text):
        path = os.path.join(directory, "sample.diff")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_json_output(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write_diff(d, make_diff("a.py", ["# TODO: later"]))
            code, out, err = run_cli(["--diff-file", path, "--rules-only", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["files"], 1)
        self.assertEqual(payload["findings"][0]["rule"], "CRIT004")

    def test_block_exit_code(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write_diff(d, make_diff("a.py", ["# TODO: later"]))
            code, out, err = run_cli(["--diff-file", path, "--rules-only", "--block"])
        self.assertEqual(code, 1)

    def test_clean_diff_exits_zero(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.write_diff(d, make_diff("a.py", ["x = 1"]))
            code, out, err = run_cli(["--diff-file", path, "--rules-only", "--block"])
        self.assertEqual(code, 0)
        self.assertIn("0 rule finding(s)", out)

    def test_rules_only_makes_no_network_call(self):
        def boom(*args, **kwargs):
            raise AssertionError("network was called")

        saved = pc.list_models, pc.ollama_available, pc.ollama_generate
        pc.list_models = pc.ollama_available = pc.ollama_generate = boom
        try:
            with tempfile.TemporaryDirectory() as d:
                path = self.write_diff(d, make_diff("a.py", ["x = 1"]))
                code, out, err = run_cli(["--diff-file", path, "--rules-only"])
        finally:
            pc.list_models, pc.ollama_available, pc.ollama_generate = saved
        self.assertEqual(code, 0)

    def test_missing_model_prints_one_note(self):
        old = pc.list_models
        pc.list_models = lambda *a, **k: None
        try:
            with tempfile.TemporaryDirectory() as d:
                path = self.write_diff(d, make_diff("a.py", ["x = 1"]))
                code, out, err = run_cli(["--diff-file", path])
        finally:
            pc.list_models = old
        self.assertEqual(code, 0)
        self.assertEqual(err.count("note:"), 1)
        self.assertIn("rules only", err)

    def test_uninstalled_model_prints_pull_hint(self):
        old = pc.list_models
        pc.list_models = lambda *a, **k: ["llama3:8b"]
        try:
            with tempfile.TemporaryDirectory() as d:
                path = self.write_diff(d, make_diff("a.py", ["x = 1"]))
                code, out, err = run_cli(["--diff-file", path, "--model", "qwen3:4b"])
        finally:
            pc.list_models = old
        self.assertEqual(code, 0)
        self.assertIn("ollama pull qwen3:4b", err)

    def test_help_exits_zero(self):
        with self.assertRaises(SystemExit) as ctx:
            pc.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)

    def test_bad_diff_file_exits_two(self):
        code, out, err = run_cli(["--diff-file", "/nonexistent/file.diff", "--rules-only"])
        self.assertEqual(code, 2)


class TestHook(unittest.TestCase):
    def test_install_and_uninstall(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            code, out, err = run_cli(["install"], cwd=d)
            self.assertEqual(code, 0)
            path = os.path.join(d, ".git", "hooks", "pre-commit")
            self.assertTrue(os.path.exists(path))
            self.assertTrue(os.access(path, os.X_OK))
            with open(path, encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn(pc.MARKER, content)
            self.assertIn("--staged", content)

            code, out, err = run_cli(["uninstall"], cwd=d)
            self.assertEqual(code, 0)
            self.assertFalse(os.path.exists(path))

    def test_install_refuses_foreign_hook(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            hooks = os.path.join(d, ".git", "hooks")
            os.makedirs(hooks, exist_ok=True)
            path = os.path.join(hooks, "pre-commit")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho mine\n")
            code, out, err = run_cli(["install"], cwd=d)
            self.assertEqual(code, 1)
            with open(path, encoding="utf-8") as fh:
                self.assertIn("echo mine", fh.read())

            code, out, err = run_cli(["install", "--force"], cwd=d)
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as fh:
                self.assertIn(pc.MARKER, fh.read())

    def test_uninstall_leaves_foreign_hook(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            hooks = os.path.join(d, ".git", "hooks")
            os.makedirs(hooks, exist_ok=True)
            path = os.path.join(hooks, "pre-commit")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\necho mine\n")
            code, out, err = run_cli(["uninstall"], cwd=d)
            self.assertEqual(code, 1)
            self.assertTrue(os.path.exists(path))

    def test_install_outside_repo(self):
        with tempfile.TemporaryDirectory() as d:
            code, out, err = run_cli(["install"], cwd=d)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
