"""Raw LLM reply capture in the evaluation runner (#518, NEW-V2-1 trace).

No model calls: the LLM client method is replaced by a fake for the test.
"""
import asyncio
import dataclasses
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "integreat_chat.core.settings")

import run_extractor

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_run_extractor as tre


class CaptureTests(unittest.TestCase):
    def setUp(self):
        from integreat_chat.chatanswers.services import llmapi

        self.llmapi = llmapi
        self.original = llmapi.LlmApiClient.chat_prompt
        self.addCleanup(setattr, llmapi.LlmApiClient, "chat_prompt", self.original)

        async def fake(client, session, prompt):
            return {"model": "m", "usage": {"total_tokens": 3},
                    "choices": [{"finish_reason": "stop",
                                 "message": {"content": '{"appointment": ":{"}'}}]}

        llmapi.LlmApiClient.chat_prompt = fake

    def test_records_raw_content_once_and_is_idempotent(self):
        take = run_extractor._capture_raw_replies()
        self.assertIs(run_extractor._capture_raw_replies(), take)
        client = self.llmapi.LlmApiClient.__new__(self.llmapi.LlmApiClient)

        raw = asyncio.run(self.llmapi.LlmApiClient.chat_prompt(client, None, None))

        self.assertEqual(raw["choices"][0]["message"]["content"], '{"appointment": ":{"}')
        self.assertEqual(take(), {"content": '{"appointment": ":{"}',
                                  "reasoning_content": None, "finish_reason": "stop",
                                  "model": "m", "usage": {"total_tokens": 3}})
        self.assertIsNone(take())


class RunWritesRawReplyTests(unittest.TestCase):
    setUp = tre.RunExtractorTests.setUp
    run_once = tre.RunExtractorTests.run_once

    def test_raw_reply_is_saved_next_to_response(self):
        fake = tre.FakeExtractor()
        bundle = dataclasses.replace(fake.bundle(), take_raw=iter(
            [None, {"content": "{}"}]).__next__)
        run = run_extractor.run_extractor("DOC", self.text, "type-a", bundle, self.dataset)
        meta = json.loads((run / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(meta["raw_response_captured"])
        self.assertEqual(json.loads((run / "raw_response.json").read_text()),
                         {"content": "{}"})

    def test_without_capture_no_raw_file(self):
        run, meta = self.run_once(tre.FakeExtractor())
        self.assertFalse(meta["raw_response_captured"])
        self.assertFalse((run / "raw_response.json").exists())


if __name__ == "__main__":
    unittest.main()
