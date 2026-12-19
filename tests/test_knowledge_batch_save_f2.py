"""F2 UI save orchestration: plain Python only, no Qt imports or widgets."""
import ast
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def receipt(entry_id, text):
    return (f"Knowledge saved to 'Knowledge Base': id={entry_id}; saved_chars={len(text)}; "
            f"saved_utf8_bytes={len(text.encode('utf-8'))}; complete=true. "
            f"Read with read_knowledge(entry_id={entry_id}).")


class BatchSaveTests(unittest.TestCase):
    def setUp(self):
        from core.knowledge_batches import save_knowledge_batch
        self.save_batch = save_knowledge_batch

    def test_all_success_preserves_chunks_titles_and_ids(self):
        for size in (2000, 2001, 4000):
            with self.subTest(size=size):
                calls = []
                def save(category, text, title):
                    calls.append((category, text, title))
                    return receipt(len(calls), text)
                text = "🧭" * size
                result = self.save_batch("notes", text, "Reference", save=save)
                self.assertTrue(result.complete)
                self.assertEqual("".join(c[1] for c in calls), text)
                self.assertEqual(result.saved_ids, tuple(range(1, len(calls) + 1)))
                self.assertEqual(result.failed_chunks, 0)
                self.assertEqual(result.unattempted_chunks, 0)
                self.assertEqual(calls[0][2], "Reference" if size == 2000 else "Reference (part 1)")

    def test_stop_on_first_failure_preserves_prior_ids_without_retries(self):
        calls = []
        def save(category, text, title):
            calls.append(text)
            return receipt(51, text) if len(calls) == 1 else "[Tool error: Knowledge save refused.]"
        result = self.save_batch("notes", "x" * 4000, None, save=save)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result.saved_ids, (51,))
        self.assertEqual(result.failed_chunk, 2)
        self.assertEqual(result.failed_chunks, 1)
        self.assertEqual(result.unattempted_chunks, 1)
        self.assertFalse(result.complete)
        self.assertIn("51", result.summary)
        self.assertIn("No automatic retry", result.summary)

    def test_whitespace_only_chunk_is_reported_not_silently_skipped(self):
        calls = []
        def save(category, text, title):
            calls.append(text)
            return receipt(7, text) if text.strip() else "[Tool error: Knowledge save refused: whitespace.]"
        result = self.save_batch("files", "a" * 1800 + " " * 1800 + "c" * 400, "file", save=save)
        self.assertEqual(calls, ["a" * 1800, " " * 1800])
        self.assertEqual(result.saved_ids, (7,))
        self.assertEqual(result.unattempted_chunks, 1)
        self.assertFalse(result.complete)

    def test_empty_and_whitespace_inputs_are_attempted_and_fail(self):
        for text in ("", " \n"):
            with self.subTest(text=text):
                calls = []
                def save(category, chunk, title):
                    calls.append(chunk)
                    return "[Tool error: Knowledge save refused: empty.]"
                result = self.save_batch("files", text, "file", save=save)
                self.assertEqual(calls, [text])
                self.assertEqual(result.total_chunks, 1)
                self.assertEqual(result.failed_chunks, 1)
                self.assertFalse(result.complete)

    def test_unconfirmed_error_does_not_echo_exception_or_retry(self):
        calls = []
        def save(category, text, title):
            calls.append(text)
            raise sqlite3.OperationalError("PRIVATE_DATABASE_PATH")
        result = self.save_batch("files", "x" * 4000, "file", save=save)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.saved_ids, ())
        self.assertEqual(result.unattempted_chunks, 2)
        self.assertIn("unconfirmed", result.summary)
        self.assertIn("may already exist", result.summary)
        self.assertNotIn("PRIVATE_DATABASE_PATH", result.summary)

    def test_only_exact_complete_receipts_with_matching_counts_confirm_a_save(self):
        for value in (None, {}, "saved", receipt(1, "wrong length"),
                      receipt(1, "text").replace("entry_id=1", "entry_id=2")):
            with self.subTest(value=value):
                result = self.save_batch("notes", "text", None, save=lambda *args: value)
                self.assertFalse(result.complete)
                self.assertEqual(result.saved_ids, ())


class UIReceiptTests(unittest.TestCase):
    """Execute actual method ASTs with scalar stand-ins; never import the UI."""

    def run_method(self, name, save, *, text="owner text", file_text=None):
        events = []
        editor = types.SimpleNamespace(toPlainText=lambda: text, clear=lambda: events.append(("clear",)))
        form = types.SimpleNamespace(new_content=editor,
            new_cat=types.SimpleNamespace(text=lambda: "notes"),
            new_title=types.SimpleNamespace(text=lambda: "title"),
            _load=lambda: events.append(("load",)))
        box = types.SimpleNamespace(
            warning=lambda *args: events.append(("warning", args[-1])),
            information=lambda *args: events.append(("information", args[-1])))
        tree = ast.parse((ROOT / "ui/settings/knowledge_tab.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "KnowledgeTab")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
        module = types.ModuleType("tools.knowledge")
        module.save_knowledge = save
        with tempfile.TemporaryDirectory(prefix="f2-ui-") as tmp:
            path = Path(tmp) / "reference.txt"
            path.write_text(file_text if file_text is not None else text)
            dialog = types.SimpleNamespace(getOpenFileName=lambda *args: (str(path), ""))
            env = {"os": os, "QMessageBox": box, "QFileDialog": dialog}
            exec(compile(ast.Module(body=[method], type_ignores=[]), "knowledge_tab.py", "exec"), env)
            with patch.dict(sys.modules, {"tools.knowledge": module}):
                env[name](form)
        return events

    def test_add_failure_keeps_editor_and_warns(self):
        events = self.run_method("_add_entry", lambda *args: "[Tool error: Knowledge save could not be confirmed.]")
        self.assertNotIn(("clear",), events)
        self.assertTrue(any(e[0] == "warning" for e in events))
        self.assertFalse(any(e[0] == "information" for e in events))

    def test_add_success_clears_only_after_confirmed_save(self):
        events = self.run_method("_add_entry", lambda category, text, title: receipt(3, text))
        self.assertIn(("clear",), events)
        self.assertIn(("load",), events)
        self.assertFalse(any(e[0] == "warning" for e in events))

    def test_upload_refusal_never_displays_success(self):
        events = self.run_method("_upload_file", lambda *args: "[Tool error: Knowledge save refused.]", file_text=" \n")
        self.assertFalse(any(e[0] == "information" for e in events))
        self.assertTrue(any(e[0] == "warning" for e in events))

    def test_upload_partial_failure_reports_saved_id_and_stops(self):
        calls = []
        def save(category, text, title):
            calls.append(text)
            return receipt(73, text) if len(calls) == 1 else "[Tool error: Knowledge save could not be confirmed.]"
        events = self.run_method("_upload_file", save, file_text="x" * 4000)
        self.assertEqual(len(calls), 2)
        self.assertFalse(any(e[0] == "information" for e in events))
        warning = next(e[1] for e in events if e[0] == "warning")
        self.assertIn("73", warning)
        self.assertIn("unattempted: 1", warning)


if __name__ == "__main__":
    unittest.main()
