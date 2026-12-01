#!/usr/bin/env python3
"""Regression tests for webhook auth and seen-state handling. No network."""
import hashlib
import hmac
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import watcher

SECRET = "webhook-secret-do-not-print"
BAD_ID = "2127595955298214018"
KEPT_LAST = "2127331139803381799"
REPO = os.path.dirname(os.path.abspath(__file__))


def _post(id_, text):
    return watcher._post(id_, text, 1_700_000_000)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class _Resp:
    def __init__(self, status, body=""):
        self.status_code = status
        self.reason = "Unauthorized" if status == 401 else "OK"
        self.ok = 200 <= status < 300
        self.text = body
        self.content = body.encode()


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self._old_state = watcher.STATE_FILE
        watcher.STATE_FILE = self.state_path
        keys = (
            "WEBHOOK_URL",
            "WEBHOOK_SECRET",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "X_BEARER_TOKEN",
        )
        self._saved_env = {k: os.environ.get(k) for k in keys}
        os.environ["WEBHOOK_URL"] = "https://webhook.example.test/hook"
        os.environ["WEBHOOK_SECRET"] = SECRET
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        os.environ.pop("TELEGRAM_CHAT_ID", None)
        os.environ.pop("X_BEARER_TOKEN", None)

    def tearDown(self):
        watcher.STATE_FILE = self._old_state
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _write_state(self, seen, last_id):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({"seen": seen, "last_id": last_id}, f)

    def _read_state(self):
        with open(self.state_path, encoding="utf-8") as f:
            return json.load(f)

    def _run(self, posts, response=None, post_side_effect=None, argv=None):
        calls = []

        def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            calls.append(
                {
                    "url": url,
                    "data": data,
                    "headers": headers,
                    "allow_redirects": allow_redirects,
                }
            )
            if post_side_effect is not None:
                effect = post_side_effect
                if isinstance(effect, list):
                    item = effect.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return item
                if isinstance(effect, Exception):
                    raise effect
                if callable(effect):
                    return effect(
                        url,
                        data=data,
                        headers=headers,
                        timeout=timeout,
                        allow_redirects=allow_redirects,
                    )
                return effect
            return response

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", argv or ["watcher.py", "-v"]):
            with mock.patch.object(watcher, "fetch", return_value=("fxtwitter", posts)):
                with mock.patch.object(watcher, "full_text", side_effect=lambda p: p):
                    with mock.patch.object(watcher.requests, "post", side_effect=fake_post):
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            try:
                                watcher.main()
                                code = 0
                            except SystemExit as e:
                                code = e.code
        return code, stdout.getvalue(), stderr.getvalue(), calls

    def test_repo_state_rolls_back_failed_post_and_keeps_other_ids(self):
        with open(os.path.join(REPO, "state.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertNotIn(BAD_ID, data["seen"])
        self.assertEqual(data["last_id"], KEPT_LAST)
        self.assertIn(KEPT_LAST, data["seen"])
        previous = json.loads(
            """
            ["2127331139803381799","2127310251850641834","2127304220538003732",
             "2126565980063269222","2126547742914740448","2126216024689393846",
             "2126001291466043715","2125793711070261579","2125781862459253065",
             "2125431785266073740","2125212060481093834","2125133933792969132",
             "2125118836169167330"]
            """
        )
        self.assertEqual(data["seen"], previous)

    def test_workflow_pins_actions_and_saves_state_only_after_success(self):
        yml = _read(os.path.join(REPO, ".github/workflows/watch.yml"))
        self.assertIn("actions/checkout@v5", yml)
        self.assertIn("actions/setup-python@v6", yml)
        self.assertIn("if: success()", yml)
        self.assertNotIn("if: always()", yml)
        self.assertNotIn("actions/checkout@v4", yml)
        self.assertNotIn("actions/setup-python@v5", yml)

    def test_bearer_and_hmac_headers_on_2xx_then_mark_seen(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        post = _post(BAD_ID, "testnet voucher is live")
        code, out, err, calls = self._run([post], response=_Resp(200, "ok"))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 1)
        headers = calls[0]["headers"]
        self.assertEqual(headers["Authorization"], "Bearer " + SECRET)
        raw = calls[0]["data"]
        digest = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-Signature"], digest)
        self.assertEqual(headers["X-Hub-Signature-256"], "sha256=" + digest)
        self.assertFalse(calls[0]["allow_redirects"])
        self.assertNotIn(SECRET, out)
        self.assertNotIn(SECRET, err)
        saved = self._read_state()
        self.assertIn(BAD_ID, saved["seen"])
        self.assertEqual(saved["last_id"], BAD_ID)

    def test_secret_already_prefixed_is_not_doubled(self):
        os.environ["WEBHOOK_SECRET"] = "bearer " + SECRET
        self._write_state([KEPT_LAST], KEPT_LAST)
        code, out, err, calls = self._run(
            [_post(BAD_ID, "testnet is live")], response=_Resp(204)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer " + SECRET)
        self.assertNotIn("Bearer Bearer", calls[0]["headers"]["Authorization"])
        raw = calls[0]["data"]
        digest = hmac.new(("bearer " + SECRET).encode(), raw, hashlib.sha256).hexdigest()
        self.assertEqual(calls[0]["headers"]["X-Hub-Signature-256"], "sha256=" + digest)
        self.assertNotIn(SECRET, out + err)

    def test_401_does_not_mark_seen_and_hides_body(self):
        self._write_state([KEPT_LAST, "2127310251850641834"], KEPT_LAST)
        before = _read(self.state_path)
        body = "Missing Authorization header. Use Authorization: Bearer " + SECRET
        code, out, err, calls = self._run(
            [_post(BAD_ID, "airdrop testnet update")],
            response=_Resp(401, body),
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("Webhook error 401", err)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(SECRET, err)
        self.assertNotIn("Missing Authorization", err)
        self.assertEqual(_read(self.state_path), before)
        self.assertNotIn(BAD_ID, self._read_state()["seen"])
        self.assertEqual(self._read_state()["last_id"], KEPT_LAST)

    def test_failure_does_not_advance_past_matching_post_when_newer_skip_exists(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        newer_skip = "2127600000000000000"
        posts = [
            _post(newer_skip, "good morning everyone"),
            _post(BAD_ID, "the testnet is open"),
        ]
        code, out, err, calls = self._run(posts, response=_Resp(500, SECRET))
        self.assertEqual(code, 1)
        self.assertNotIn(SECRET, err)
        saved = self._read_state()
        self.assertEqual(saved["seen"], [KEPT_LAST])
        self.assertEqual(saved["last_id"], KEPT_LAST)
        self.assertNotIn(newer_skip, saved["seen"])

    def test_success_records_skip_and_delivery_and_watermark(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        newer_skip = "2127600000000000000"
        posts = [
            _post(newer_skip, "good morning everyone"),
            _post(BAD_ID, "the testnet is open"),
        ]
        code, _, err, calls = self._run(posts, response=_Resp(200))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 1)
        self.assertIn(BAD_ID, calls[0]["data"].decode())
        self.assertNotIn(newer_skip, calls[0]["data"].decode())
        saved = self._read_state()
        self.assertEqual(saved["seen"][0], KEPT_LAST)
        self.assertCountEqual(saved["seen"], [KEPT_LAST, BAD_ID, newer_skip])
        self.assertEqual(saved["last_id"], newer_skip)

    def test_non_matching_is_saved_without_a_post(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        skip = "2127400000000000000"
        code, _, err, calls = self._run(
            [_post(skip, "good morning everyone")], response=_Resp(500)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [])
        saved = self._read_state()
        self.assertIn(skip, saved["seen"])
        self.assertEqual(saved["last_id"], skip)

    def test_redirect_is_not_delivery(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        code, _, err, _ = self._run(
            [_post(BAD_ID, "testnet")], response=_Resp(302, "found")
        )
        self.assertEqual(code, 1)
        self.assertIn("Webhook error 302", err)
        self.assertNotIn(BAD_ID, self._read_state()["seen"])

    def test_dry_run_does_not_send_or_save_and_hides_secret(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        before = _read(self.state_path)

        def fail_if_called(*args, **kwargs):
            raise AssertionError("dry run must not POST")

        code, out, err, calls = self._run(
            [_post(BAD_ID, "testnet voucher")],
            post_side_effect=fail_if_called,
            argv=["watcher.py", "--dry-run", "-v"],
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [])
        self.assertIn("Authorization: Bearer <redacted>", out)
        self.assertIn("X-Hub-Signature-256:", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(SECRET, err)
        self.assertEqual(_read(self.state_path), before)

    def test_fetch_failure_exits_0_and_leaves_state(self):
        self._write_state([KEPT_LAST], KEPT_LAST)
        before = _read(self.state_path)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["watcher.py", "-v"]):
            with mock.patch.object(watcher, "fetch", side_effect=watcher.FetchError("fxtwitter: down")):
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    try:
                        watcher.main()
                        code = 0
                    except SystemExit as e:
                        code = e.code
        self.assertEqual(code, 0)
        err = stderr.getvalue()
        self.assertIn("fxtwitter: down", err)
        self.assertIn("Leaving state unchanged", err)
        self.assertEqual(_read(self.state_path), before)

    def test_missing_secret_does_not_send_or_mark_seen(self):
        os.environ.pop("WEBHOOK_SECRET", None)
        self._write_state([KEPT_LAST], KEPT_LAST)
        code, out, err, calls = self._run(
            [_post(BAD_ID, "testnet")], response=_Resp(200)
        )
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])
        self.assertIn("WEBHOOK_SECRET must be set", err)
        self.assertNotIn(BAD_ID, self._read_state()["seen"])

    def test_telegram_failure_after_2xx_still_marks_seen_without_leaking_token(self):
        token = "telegram-token-do-not-print"
        os.environ["TELEGRAM_BOT_TOKEN"] = token
        os.environ["TELEGRAM_CHAT_ID"] = "123"
        self._write_state([KEPT_LAST], KEPT_LAST)

        def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=None):
            if "telegram" in url:
                raise watcher.requests.RequestException("failed " + token + " " + url)
            return _Resp(200, "ok")

        code, out, err, _ = self._run(
            [_post(BAD_ID, "testnet")], post_side_effect=fake_post
        )
        # _run's fake_post wrapper also records; post_side_effect raises for telegram.
        self.assertEqual(code, 0, err)
        self.assertIn(BAD_ID, self._read_state()["seen"])
        self.assertNotIn(token, out)
        self.assertNotIn(token, err)
        self.assertNotIn("api.telegram.org", err)
        self.assertIn("telegram failed", err)

    def test_xapi_errors_do_not_include_the_bearer_token(self):
        token = "x-bearer-token-do-not-print"
        os.environ["X_BEARER_TOKEN"] = token
        try:
            with mock.patch.object(
                watcher.requests,
                "get",
                side_effect=watcher.requests.RequestException("boom " + token),
            ):
                with self.assertRaises(RuntimeError) as cm:
                    watcher.fetch_xapi()
            self.assertNotIn(token, str(cm.exception))
        finally:
            os.environ.pop("X_BEARER_TOKEN", None)

    def test_corrupt_state_is_not_treated_as_first_run(self):
        with open(self.state_path, "w", encoding="utf-8") as f:
            f.write("{")
        code, _, err, calls = self._run(
            [_post(BAD_ID, "testnet")], response=_Resp(200)
        )
        self.assertEqual(code, 1)
        self.assertEqual(calls, [])
        self.assertEqual(_read(self.state_path), "{")
        self.assertIn("check failed", err)


if __name__ == "__main__":
    unittest.main()
