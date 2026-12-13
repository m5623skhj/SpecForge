"""Offline checks for the public Actions entry points. No live credentials."""
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

from specforge import core, service, workflows


class ConnectionTests(unittest.TestCase):
    @patch.dict(os.environ, OPENAI_API_KEY="01000000d08c9ddf-test-only")
    @patch("urllib.request.urlopen")
    def test_encrypted_file_is_never_sent_as_a_bearer_token(self, request):
        with self.assertRaisesRegex(ValueError, "DPAPI"):
            service.smoke(core.load()["model"])
        request.assert_not_called()

    @patch.dict(os.environ, OPENAI_API_KEY="")
    @patch("urllib.request.urlopen")
    def test_missing_secret_stops_before_request(self, request):
        with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
            service.smoke(core.load()["model"])
        request.assert_not_called()

    @patch.dict(os.environ, OPENAI_API_KEY="offline-only")
    @patch("urllib.request.urlopen")
    def test_smoke_uses_skill_once_without_logging_payload(self, request):
        model = core.load()["model"]
        response = dict(choices=[dict(finish_reason="stop", message=dict(content='{"findings":[]}'))],
                        model="mock", usage=dict(prompt_tokens=10, completion_tokens=5, total_tokens=15))
        request.return_value = io.BytesIO(json.dumps(response).encode())
        with redirect_stdout(io.StringIO()) as logs:
            service.smoke(model)
        request.assert_called_once()
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(req.get_header("Authorization"), "Bearer offline-only")
        payload = json.loads(req.data)
        self.assertFalse(payload["store"])
        self.assertEqual(payload["model"], model["name"])
        self.assertEqual(payload["messages"][0]["content"], service.skill("review"))
        self.assertIn("sample.py", payload["messages"][1]["content"])
        self.assertNotIn("offline-only", logs.getvalue())
        self.assertNotIn("sample.py", logs.getvalue())

    @patch.dict(os.environ, OPENAI_API_KEY="offline-only")
    @patch("urllib.request.urlopen")
    def test_api_error_does_not_echo_body_or_retry(self, request):
        request.side_effect = HTTPError("https://api.openai.com", 401, "sensitive", {}, None)
        with self.assertRaisesRegex(RuntimeError, "HTTP 401") as err:
            service.smoke(core.load()["model"])
        self.assertNotIn("sensitive", str(err.exception))
        request.assert_called_once()

    def test_mask_prefixed_credentials(self):
        for name in ("OPENAI_API_KEY", "GITHUB_TOKEN", "APP_PASSWORD"):
            self.assertNotIn("example-value", service.redact(f"+{name}=example-value"))

    @patch.dict(os.environ, GITHUB_RUN_ID="24", GITHUB_REPOSITORY="org/repo")
    @patch("specforge.workflows.save")
    @patch("specforge.workflows.comment")
    @patch("specforge.workflows.review")
    @patch("specforge.workflows.diff", return_value="diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -0,0 +1 @@\n+x\n")
    def test_review_event_and_feedback_command(self, diff, review, comment, save):
        review.return_value = dict(findings=[])
        cfg = core.load()
        cfg["targets"]["code"].update(enabled=True, patterns=["*.py"])
        workflows.collect(dict(pull_request=dict(number=9, base=dict(sha="A"), head=dict(sha="B"))), cfg)
        diff.assert_called_once_with("A", "B")
        self.assertEqual(save.call_args.args[0]["run"], 24)
        self.assertIn("/specforge triage 24", comment.call_args.args[1])

    @patch("specforge.workflows.api")
    def test_unrelated_feedback_run_cannot_start_verification(self, api):
        workflows.verify(dict(workflow_run=dict(event="issue_comment")), core.load())
        api.assert_not_called()
