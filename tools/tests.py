"""Integration of the Bescheid-Check evaluation (bescheidcheck-evaluation, #518).

``ProductionInterfaceTests``: the production names the evaluation imports or
observes. Renaming one breaks the evaluation; this test makes that visible here.

``LauncherTests``: ``tools/bceval.py`` with a stub evaluation repository (no
evaluation repository needed). ``InstalledEvaluationTests`` runs the real CLI
through the launcher and is skipped when the evaluation repository is absent.
"""

import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import resolve

LAUNCHER = Path(__file__).resolve().parent / "bceval.py"
ROOT = LAUNCHER.parents[1]

_spec = importlib.util.spec_from_file_location("bceval_launcher", LAUNCHER)
launcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launcher)

STUB = """import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "executable": sys.executable}))
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
"""


class ProductionInterfaceTests(SimpleTestCase):
    def test_names_used_by_the_evaluation_exist(self):
        from integreat_chat.bescheidcheck import views
        from integreat_chat.bescheidcheck.services import (
            classification,
            extraction,
            ocr,
            taxonomy,
        )
        from integreat_chat.bescheidcheck.static.prompts import Prompts
        from integreat_chat.chatanswers.services import llmapi

        for module, names in (
            (views, ["analyze", "_extract_all_text", "_validate_files", "_run_ocr"]),
            (classification, ["classify_bescheid", "_text_from_html",
                              "_build_json_schema"]),
            (extraction, ["extract_structured_data", "get_extraction_schema",
                          "_text_from_html"]),
            (ocr, ["convert_page", "split_pdf_pages", "OcrPage"]),
            (taxonomy, ["render_classification_taxonomy_context"]),
        ):
            for name in names:
                with self.subTest(f"{module.__name__}.{name}"):
                    self.assertTrue(callable(getattr(module, name, None)))
        self.assertIsInstance(views.ALLOWED_PDF_EXT, str)
        self.assertTrue(views.ALLOWED_IMAGE_EXTS)
        self.assertTrue(classification._TYPE_ALLOWLIST)
        self.assertIsInstance(extraction._EXTRACTION_SCHEMA, dict)
        for module in (classification, extraction):
            max_chars = inspect.signature(module._text_from_html).parameters["max_chars"]
            self.assertIsInstance(max_chars.default, int)
        self.assertIsInstance(Prompts.BESCHEID_CLASSIFICATION, str)
        self.assertIsInstance(Prompts.BESCHEID_EXTRACTION, str)
        self.assertTrue(inspect.iscoroutinefunction(llmapi.LlmApiClient.chat_prompt))
        self.assertTrue(issubclass(llmapi.LlmClientError, Exception))
        self.assertTrue(inspect.isclass(llmapi.LlmResponse))

    def test_llm_call_sites_observed_by_the_evaluation_exist(self):
        for name in ("classification", "extraction", "page_order", "translation",
                     "counselor", "explanation"):
            with self.subTest(name):
                module = f"integreat_chat.bescheidcheck.services.{name}"
                self.assertIsNotNone(importlib.util.find_spec(module))

    def test_settings_and_url_used_by_the_evaluation_exist(self):
        for name in ("BESCHEID_CLASSIFICATION_MODEL", "BESCHEID_SUPPORTED_TYPES",
                     "BESCHEID_EXTRACTION_ENABLED", "BESCHEID_MAX_UPLOAD_BYTES",
                     "BESCHEID_MAX_PDF_PAGES", "BESCHEID_MAX_IMAGES", "LLM_SERVER"):
            with self.subTest(name):
                self.assertTrue(hasattr(settings, name))
        # The app's own URL configuration: the project one also loads the search
        # app, which needs integreat_chat/ on sys.path (as manage.py arranges).
        match = resolve("/analyze/de/", urlconf="integreat_chat.bescheidcheck.urls")
        self.assertEqual(match.url_name, "bescheidcheck_analyze_language")


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.evaluation = self.tmp / "bescheidcheck-evaluation"
        cli = self.evaluation / "evaluation" / "pilot" / "bceval.py"
        cli.parent.mkdir(parents=True)
        cli.write_text(STUB, encoding="utf-8")
        self.cwd = self.tmp / "work"
        self.cwd.mkdir()

    def launch(self, *args, env=None):
        env = {**{k: v for k, v in os.environ.items() if k != launcher.ENV}, **(env or {})}
        return subprocess.run([sys.executable, str(LAUNCHER), *args], cwd=self.cwd,
                              env=env, capture_output=True, text=True, check=False)

    def test_arguments_exit_code_and_directory_are_passed_through(self):
        result = self.launch("--evaluation-dir", str(self.evaluation), "--debug", "run",
                             "--config", "rel/cfg.json", "--dry-run",
                             env={"STUB_EXIT": "3"})
        self.assertEqual(result.returncode, 3, result.stderr)
        seen = json.loads(result.stdout)
        self.assertEqual(seen["argv"], ["--integreat-chat", str(ROOT), "--debug", "run",
                                        "--config", "rel/cfg.json", "--dry-run"])
        self.assertEqual(Path(seen["cwd"]), self.cwd.resolve())
        self.assertEqual(seen["executable"], sys.executable)

    def test_evaluation_directory_from_the_environment(self):
        result = self.launch("status", "x", env={launcher.ENV: str(self.evaluation)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["argv"][-2:], ["status", "x"])

    def test_missing_evaluation_repository_is_reported(self):
        result = self.launch("--evaluation-dir", str(self.tmp / "absent"), "--help")
        self.assertEqual(result.returncode, launcher.EXIT_FAILED)
        self.assertIn("bescheidcheck-evaluation not found", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_invalid_launcher_arguments_are_usage_errors(self):
        self.assertEqual(self.launch("--evaluation-dir").returncode, launcher.EXIT_USAGE)
        result = self.launch("--evaluation-dir", str(self.evaluation),
                             "--integreat-chat", "/elsewhere", "run")
        self.assertEqual(result.returncode, launcher.EXIT_USAGE)
        self.assertIn("set by the launcher", result.stderr)


@unittest.skipUnless((launcher.DEFAULT / launcher.CLI).is_file()
                     or os.environ.get(launcher.ENV),
                     "bescheidcheck-evaluation is not installed next to this checkout")
class InstalledEvaluationTests(unittest.TestCase):
    def test_help_runs_through_the_launcher(self):
        result = subprocess.run([sys.executable, str(LAUNCHER), "--help"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--integreat-chat PATH", result.stdout)
