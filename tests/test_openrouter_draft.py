import hashlib
from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from demo import run_demo
from draft import draft_with_openrouter, main
from github_client import GitHub
from openrouter_draft import ENDPOINT, MAX_RESPONSE_BYTES, OpenRouter, OpenRouterError
from provider_preview import demo as run_provider_preview
import test_sources

KEY = "fixture-router-key-0000"


def completion(answer, finish_reason="stop"):
    return json.dumps({
        "model": "example/fixed-model:free",
        "choices": [{
            "finish_reason": finish_reason,
            "message": {"content": json.dumps(answer)},
        }],
    }).encode()


class HostedDraftTests(unittest.TestCase):
    def setUp(self):
        src = b'value = "old"\nother = "keep-local"\n'
        self.api, self.config, repo, responses = test_sources.SourceTests().fixture(raw=src)
        self.api.token = "fixture-github-read-token"
        self.config["mode"] = "active"
        self.repo = "/repos/" + repo
        self.branch = self.repo + "/branches/main"
        self.public = {path: value for path, value in responses.items() if path != "/user"}
        self.public[self.repo] = {"full_name": repo, "visibility": "public", "private": False}
        self.public[self.branch] = {"name": "main", "commit": {"sha": "a" * 40}}
        self.api.get_public.side_effect = self.public.__getitem__
        self.request = {
            "incident_id": "b" * 64, "base_sha": "a" * 40,
            "paths": ["app.py"], "allowed_paths": ["app.py"],
            "scope": {
                "operation": "test_only", "base_branch": "main",
                "test_profile": "fixture", "test_profile_sha256": "c" * 64,
            },
        }
        candidate = {
            "incident_id": self.request["incident_id"], "repo": repo,
            "app": self.config["apps"][0]["id"], "detail": "private scan detail",
            "status": "fail",
        }
        self.plan = self.enterContext(patch("draft.plan_cycle", return_value={
            "repair_candidates": [candidate],
        }))
        self.context = {
            "symptom": "Fixture emits the old value",
            "excerpts": [{"path": "app.py", "start": 1, "end": 1}],
        }
        self.answer = {
            "summary": "Use the expected value", "explanation": "Update the fixture's value.",
            "edits": [{
                "path": "app.py", "base_sha256": hashlib.sha256(src).hexdigest(),
                "old_text": 'value = "old"\n', "new_text": 'value = "new"\n',
            }],
        }
        self.opener = self.enterContext(patch("openrouter_draft.build_opener")).return_value
        self.router = OpenRouter(KEY)

    def draft(self):
        return draft_with_openrouter(
            self.config, self.api, 7, self.request, self.context, self.router
        )

    def test_requests_once_and_builds_the_existing_review_proposal(self):
        self.opener.open.return_value = BytesIO(completion(self.answer))
        proposal, model = self.draft()
        self.assertIn('+value = "new"\n', proposal["diff"])
        self.assertEqual(proposal["scope"], self.request["scope"])
        self.assertEqual(proposal["incident_id"], self.request["incident_id"])
        self.assertEqual(model, "example/fixed-model:free")
        self.opener.open.assert_called_once()
        request = self.opener.open.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method()), (ENDPOINT, "POST"))
        body = json.loads(request.data)
        self.assertEqual(body["model"], "openrouter/free")
        self.assertEqual(body["max_tokens"], 4096)
        self.assertFalse(body["provider"]["allow_fallbacks"])
        public_context = json.loads(body["messages"][1]["content"])
        self.assertEqual(public_context["excerpts"]["app.py"], {
            "text": 'value = "old"\n',
            "base_sha256": self.answer["edits"][0]["base_sha256"],
        })
        for secret in ("keep-local", "private scan detail", KEY, self.api.token,
                       self.request["incident_id"], self.config["control_repo"]):
            self.assertNotIn(secret.encode(), request.data)
        self.api.get.assert_called_once_with("/user")
        self.api.create_issue.assert_not_called()
        self.api.update_issue_body.assert_not_called()

    def test_private_repo_and_moved_base_stop_before_source_or_model(self):
        metadata = self.public[self.repo]
        head = self.public[self.branch]
        for repo, branch in (({**metadata, "private": True}, head),
                             (metadata, {**head, "commit": {"sha": "d" * 40}})):
            self.api.get_public.reset_mock()
            self.public[self.repo], self.public[self.branch] = repo, branch
            with self.subTest(repo=repo, branch=branch), self.assertRaises(ValueError):
                self.draft()
            endpoints = [call.args[0] for call in self.api.get_public.call_args_list]
            self.assertFalse(set(endpoints) - {self.repo, self.branch})
        self.opener.open.assert_not_called()

    def test_non_candidate_and_wrong_owner_make_no_model_request(self):
        report = self.plan.return_value
        self.plan.return_value = {"repair_candidates": []}
        with self.assertRaises(ValueError):
            self.draft()
        self.api.get_public.assert_not_called()
        self.plan.return_value = report
        self.api.get.side_effect = None
        self.api.get.return_value = {"id": 0, "login": "another-owner"}
        with self.assertRaises(ValueError):
            self.draft()
        self.api.get_public.assert_not_called()
        self.opener.open.assert_not_called()

    def test_stale_or_out_of_scope_edits_leave_no_proposal(self):
        edit = self.answer["edits"][0]
        for change in (
            {"base_sha256": "0" * 64}, {"path": "another.py"},
            {"old_text": 'other = "keep-local"\n'},
        ):
            self.opener.open.reset_mock()
            self.opener.open.return_value = BytesIO(completion({
                **self.answer, "edits": [{**edit, **change}],
            }))
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.draft()
            self.opener.open.assert_called_once()
            self.api.create_issue.assert_not_called()
            self.api.update_issue_body.assert_not_called()

    def test_failed_or_invalid_completion_is_never_retried(self):
        for failure in (
            HTTPError(ENDPOINT, 402, "secret body", {}, BytesIO(b"secret body")),
            HTTPError(ENDPOINT, 429, "secret body", {}, BytesIO(b"secret body")),
            URLError("secret body"),
            b"invalid json",
            b"x" * (MAX_RESPONSE_BYTES + 1),
            completion(self.answer, finish_reason="length"),
        ):
            self.opener.open.reset_mock(side_effect=True)
            if isinstance(failure, bytes):
                self.opener.open.return_value = BytesIO(failure)
            else:
                self.opener.open.side_effect = failure
            with self.subTest(kind=type(failure).__name__), self.assertRaises(OpenRouterError) as caught:
                self.draft()
            self.opener.open.assert_called_once()
            self.assertNotIn("secret body", str(caught.exception))
            self.api.update_issue_body.assert_not_called()

    def test_incomplete_completion_reports_only_safe_metadata(self):
        for reason, label in (
            ("length", "length"), ("content_filter", "content_filter"),
            ("error", "error"), ("tool_calls", "tool_calls"),
            (None, "unknown"), ("private provider detail", "unknown"),
        ):
            self.opener.open.reset_mock()
            response = json.loads(completion(self.answer, finish_reason=reason))
            response["usage"] = {
                "completion_tokens": 4096,
                "completion_tokens_details": {"reasoning_tokens": 4096},
            }
            self.opener.open.return_value = BytesIO(json.dumps(response).encode())
            with self.subTest(reason=reason), self.assertRaises(OpenRouterError) as caught:
                self.draft()
            self.assertEqual(
                str(caught.exception),
                f"Incomplete OpenRouter completion (finish_reason={label}, "
                "completion_tokens=4096, reasoning_tokens=4096)",
            )
            self.opener.open.assert_called_once()
            self.api.update_issue_body.assert_not_called()

    def test_manual_cli_and_offline_scans_do_not_initialize_openrouter(self):
        with (
            patch("draft.OpenRouter") as router,
            patch("draft.load", side_effect=[self.config, self.request, self.answer]),
            patch("draft.GitHub", return_value=self.api),
            patch("draft.draft_for_incident", return_value={"revision": "fixture"}) as manual,
            patch("sys.stdout", new_callable=StringIO),
        ):
            for scenario in ("healthy", "failed", "unavailable"):
                run_demo(scenario)
            run_provider_preview()
            self.assertEqual(main(["--state-issue", "7", "--request", "request.json",
                                  "--answer", "answer.json"]), 0)
        manual.assert_called_once_with(self.config, self.api, 7, self.request, self.answer)
        router.assert_not_called()
        self.opener.open.assert_not_called()


class PublicGitHubTests(unittest.TestCase):
    def test_public_reads_omit_the_owner_credential(self):
        with patch("github_client.build_opener") as factory:
            result = factory.return_value.open.return_value
            response = result.__enter__.return_value
            response.read.return_value = b'{"visibility":"public"}'
            response.headers = {}
            api = GitHub("fixture-github-read-token")
            api.get_public("/repos/example-owner/example-app")
        request = factory.return_value.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "https://api.github.com/repos/example-owner/example-app")
        self.assertIsNone(request.get_header("Authorization"))
