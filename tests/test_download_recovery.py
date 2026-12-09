from __future__ import annotations

import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from email.utils import formatdate
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import test_tokentoken_image as existing

MODULE = existing.MODULE


class FakeClock:
    def __init__(self):
        self.now = 1000000.0

    def read(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@contextmanager
def clock():
    value = FakeClock()
    with patch.object(MODULE.time, "time", value.read), patch.object(MODULE.time, "monotonic", value.read), patch.object(MODULE.time, "sleep", value.sleep):
        yield value


def transport_error():
    return MODULE.DownloadRequestFailure("SSL EOF", retryable=True, transport=True)


class DownloadRecoveryTests(unittest.TestCase):
    setUpClass = classmethod(existing.SyncImageTests.setUpClass.__func__)
    tearDownClass = classmethod(existing.SyncImageTests.tearDownClass.__func__)
    setUp = existing.SyncImageTests.setUp
    run_cli = existing.SyncImageTests.run_cli

    def test_download_retries_only_get_after_transport_failure(self):
        existing.MockHandler.state["response"] = {"data": [{"url": "https://images.test/a"}]}
        with clock(), patch.object(MODULE, "_uses_proxy", return_value=True):
            with patch.object(MODULE, "_download_http_image", side_effect=[transport_error(), (b"image", "image/png")]) as get:
                code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertEqual(code, 0, result)
        self.assertEqual([call.kwargs["network"] for call in get.call_args_list], ["system", "direct"])
        self.assertEqual(len(existing.MockHandler.state["requests"]), 1)

    def test_expired_image_url_does_not_retry_generation(self):
        existing.MockHandler.state["response"] = {"data": [{"url": "https://images.test/a"}]}
        with patch.object(MODULE, "_download_http_image", side_effect=MODULE.DownloadRequestFailure("HTTP 403", status=403)) as get:
            code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertNotEqual(code, 0)
        self.assertEqual(result["error_stage"], "download")
        self.assertEqual(len(existing.MockHandler.state["requests"]), 1)
        self.assertEqual(get.call_count, 1)

    def test_certificate_and_permission_failures_are_not_retryable(self):
        for reason in (ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED"), PermissionError(13, "denied")):
            opener = Mock()
            opener.open.side_effect = URLError(reason)
            with patch.object(MODULE, "build_opener", return_value=opener):
                with self.assertRaises(MODULE.DownloadRequestFailure) as raised:
                    MODULE._download_http_image("https://images.test/a", 10000, 1)
            self.assertFalse(raised.exception.retryable)
            self.assertFalse(raised.exception.transport)

    def test_download_has_no_api_authorization_and_does_not_disable_tls(self):
        response = Mock()
        response.headers = {"Content-Type": "image/png"}
        response.read1.side_effect = [b"image", b""]
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch.object(MODULE, "build_opener", return_value=opener) as builder:
            data, mime = MODULE._download_http_image("https://images.test/a?signature=private", 10000, 1, network="direct")
        self.assertEqual(data, b"image")
        request = opener.open.call_args.args[0]
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(builder.call_args.args[0].proxies, {})
        self.assertEqual(len(builder.call_args.args), 1)

    def test_http_retry_after_accepts_seconds_and_http_date(self):
        with clock() as timer:
            for header in ("7", formatdate(timer.now + 7, usegmt=True)):
                opener = Mock()
                opener.open.side_effect = HTTPError("https://images.test/a", 429, "limited", {"Retry-After": header}, None)
                with patch.object(MODULE, "build_opener", return_value=opener):
                    with self.assertRaises(MODULE.DownloadRequestFailure) as raised:
                        MODULE._download_http_image("https://images.test/a", 10000, 1)
                self.assertEqual(raised.exception.retry_after, 7)
                self.assertFalse(raised.exception.transport)

    def test_signed_url_and_proxy_credentials_are_removed_from_errors(self):
        safe = MODULE._safe_error("request https://images.test/a?signature=private via http://user:password@proxy.test:8080 failed")
        self.assertNotIn("signature", safe)
        self.assertNotIn("password", safe)
        self.assertIn("images.test", safe)
        self.assertIn("proxy.test", safe)

    def test_configure_network_policy_preserves_key_and_other_settings(self):
        args = MODULE.build_parser().parse_args(["configure", "--keep-key", "--download-network", "system"])
        MODULE.configure(self.config_root, args)
        saved = MODULE.read_config_file(self.config_root)
        self.assertEqual(saved["download_network"], "system")
        self.assertEqual(saved["api_key"], self.config["api_key"])
        self.assertEqual(saved["model"], self.config["model"])

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "macOS sandbox-exec required")
    def test_real_sandbox_allows_writes_only_inside_session_runtime(self):
        skill = self.base / "installed-skill" / "scripts"
        skill.mkdir(parents=True)
        script = skill / "tokentoken_image.py"
        shutil.copy2(existing.SCRIPT_PATH, script)
        before = (self.config_root / "config.json").read_bytes()
        profile = '(version 1) (allow default) (deny file-write*) (allow file-write* (subpath ' + json.dumps(str(self.root)) + '))'
        env = dict(os.environ)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        existing.MockHandler.state["response"] = {"data": [{"url": self.config["base_url"] + "/download/image.png"}]}
        prefix = ["sandbox-exec", "-p", profile, sys.executable, "-B", str(script)]
        options = ["--data-dir", str(self.root), "--config-dir", str(self.config_root), "--json", "--quiet-progress"]
        run = subprocess.run([*prefix, "generate", "--prompt", "cat", *options], capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(json.loads(run.stdout)["completed"])
        self.assertEqual((self.config_root / "config.json").read_bytes(), before)
        self.assertFalse((skill / "__pycache__").exists())
        self.assertEqual({p.name for p in self.config_root.iterdir()}, {"config.json"})
        downloads = [r for r in existing.MockHandler.state["requests"] if r["path"] == "/download/image.png"]
        self.assertEqual(len(downloads), 1)
        self.assertIsNone(downloads[0]["authorization"])


if __name__ == "__main__":
    unittest.main()
