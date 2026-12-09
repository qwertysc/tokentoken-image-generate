from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "tokentoken_image.py"
SPEC = importlib.util.spec_from_file_location("tokentoken_image", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class MockHandler(BaseHTTPRequestHandler):
    state = {
        "requests": [],
    }

    def log_message(self, _format, *_args):
        return

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.state["requests"].append(
            {
                "method": "POST",
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "content_type": self.headers.get("Content-Type"),
                "body": body,
            }
        )
        if self.path in ("/v1/images/generations", "/v1/images/edits"):
            self._json(self.state.get("status", 200), self.state["response"])
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_GET(self):
        self.state["requests"].append(
            {
                "method": "GET",
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
            }
        )
        if self.path == "/download/image.png":
            body = b"local-http-image"
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._json(404, {"error": {"message": "not found"}})


class SyncImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.environment = patch.dict(os.environ, {
            "TOKENTOKEN_IMAGE_HOME": "", "TOKENTOKEN_IMAGE_CONFIG_DIR": "",
            "TOKENTOKEN_IMAGE_DATA_DIR": "", "TOKENTOKEN_IMAGE_API_KEY": "",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        MockHandler.state["requests"] = []
        MockHandler.state["status"] = 200
        MockHandler.state["response"] = {"data": [{"b64_json": "aW1hZ2UtYnl0ZXM="}]}
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.root = MODULE._prepare_data_root(Path(self.temporary.name) / "data")
        self.config_root = self.base / "home" / MODULE.SKILL_NAME
        self.config = MODULE.validate_config(
            {
                "base_url": f"http://127.0.0.1:{self.server.server_address[1]}",
                "api_key": "test-secret-key",
                "model": "gpt-image-2",
                "sync_timeout_seconds": 2,
            }
        )
        MODULE.atomic_write_json(self.config_root / "config.json", self.config)

    def run_cli(self, arguments, *, data_root=None):
        output = io.StringIO()
        with redirect_stdout(output):
            code = MODULE.main([
                *arguments, "--quiet-progress", "--config-dir", str(self.config_root),
                "--data-dir", str(data_root or self.root), "--json",
            ])
        return code, json.loads(output.getvalue())

    def test_normalizes_default_base_url(self):
        self.assertEqual(
            MODULE.normalize_api_base_url("https://edge.1token-store.com"),
            "https://edge.1token-store.com/v1",
        )

    def test_default_and_per_request_model_selection(self):
        self.assertEqual(MODULE.DEFAULT_MODEL, "gpt-image-2.6")
        self.assertEqual(MODULE.DEFAULT_CONFIG["model"], "gpt-image-2.6")
        self.assertEqual(list(MODULE.RECOMMENDED_MODELS), [
            "gpt-image-2.6", "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
            "gpt-image-2.5", "gpt-image-2.5-flare", "gpt-image-2.5-sunburst", "gpt-image-2",
        ])

        for command in ("generate", "edit"):
            arguments = [command]
            if command == "edit":
                arguments.extend(["--image", "reference.png"])
            for model in (*MODULE.RECOMMENDED_MODELS, "custom-image-model"):
                parsed = MODULE.build_parser().parse_args([*arguments, "--prompt", "draw a cat", "--model", model])
                parameters = MODULE._request_parameters(parsed, self.config)
                self.assertEqual(parameters["model"], model)

    def test_generation_failure_lists_models_without_retrying(self):
        output = io.StringIO()
        failure = MODULE.RequestFailure("model unavailable", status=400, retryable=False)
        with patch.object(MODULE, "request_images", side_effect=failure) as submit:
            with redirect_stdout(output):
                exit_code = MODULE.main(
                    [
                        "generate",
                        "--prompt",
                        "draw a cat",
                        "--model",
                        "gpt-image-2.5",
                        "--data-dir",
                        str(self.root),
                        "--config-dir",
                        str(self.config_root),
                        "--json",
                    ]
                )
        self.assertEqual(exit_code, MODULE.RequestFailure.exit_code)
        self.assertEqual(submit.call_count, 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["model"], "gpt-image-2.5")
        self.assertEqual(result["recommended_models"], list(MODULE.RECOMMENDED_MODELS))
        self.assertEqual(result["suggested_model"], "gpt-image-2")
        self.assertEqual(
            MODULE.normalize_api_base_url("https://edge.1token-store.com/v1/"),
            "https://edge.1token-store.com/v1",
        )

    def test_default_paths_are_separate_and_resolution_does_not_write(self):
        home, project = self.base / "missing-home", self.base / "missing-project"
        config_root = MODULE.resolve_config_root(home=home)
        data_root = MODULE.resolve_data_root(cwd=project, config_root=config_root)
        self.assertEqual(config_root, home / MODULE.SKILL_NAME)
        self.assertEqual(data_root, project / MODULE.SKILL_NAME)
        self.assertFalse(home.exists())
        self.assertFalse(project.exists())

    def test_text_generation_uses_one_sync_post_and_decodes_images(self):
        MockHandler.state["response"]["data"].append({"b64_json": "Yg=="})
        code, result = self.run_cli(["generate", "--prompt", "上海", "-n", "2",
                                     "--output-format", "webp", "--output-compression", "80"])
        self.assertEqual(code, 0, result)
        request, = MockHandler.state["requests"]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/v1/images/generations")
        self.assertEqual(request["authorization"], "Bearer test-secret-key")
        self.assertEqual(json.loads(request["body"]), {
            "model": "gpt-image-2", "prompt": "上海", "size": "auto", "quality": "auto",
            "output_format": "webp", "moderation": "auto", "n": 2, "output_compression": 80,
            "response_format": "b64_json",
        })
        files = list(map(Path, result["outputs"]))
        self.assertEqual([p.read_bytes() for p in files], [b"image-bytes", b"b"])
        self.assertTrue(all(p.suffix == ".webp" for p in files))
        self.assertEqual({p.name for p in self.root.iterdir()}, {"outputs"})

    def test_sync_edit_sends_multiple_references_and_mask(self):
        image, mask = self.base / "参考.png", self.base / "mask.png"
        image.write_bytes(b"reference")
        mask.write_bytes(b"mask")
        code, result = self.run_cli(["edit", "--image", str(image), "--image", str(image),
                                     "--mask", str(mask), "--prompt", "edit", "--output-compression", "50"])
        self.assertEqual(code, 0, result)
        request, = MockHandler.state["requests"]
        self.assertEqual(request["path"], "/v1/images/edits")
        self.assertIn("multipart/form-data; boundary=", request["content_type"])
        body = request["body"]
        self.assertEqual(body.count(b'name="image[]"'), 2)
        self.assertIn(b'name="mask"', body)
        self.assertIn(b'name="response_format"\r\n\r\nb64_json', body)
        for field in (b'n', b'output_compression', b'stream'):
            self.assertNotIn(b'name="' + field + b'"', body)
        self.assertEqual(Path(result["outputs"][0]).read_bytes(), b"image-bytes")

    def test_task_only_reply_is_an_error_without_further_requests(self):
        MockHandler.state["response"] = {"task_id": "obsolete", "status": "pending"}
        code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertNotEqual(code, 0)
        self.assertEqual(result["error_stage"], "result")
        self.assertEqual(len(MockHandler.state["requests"]), 1)

    def test_partial_results_return_saved_paths_on_failure(self):
        MockHandler.state["response"]["data"].append({"b64_json": "invalid!"})
        MockHandler.state["response"]["data"].append({"url": "data:image/webp;base64,Yg=="})
        code, result = self.run_cli(["generate", "--prompt", "cat", "-n", "3"])
        self.assertNotEqual(code, 0)
        self.assertEqual([Path(p).read_bytes() for p in result["outputs"]], [b"image-bytes", b"b"])
        self.assertEqual(Path(result["outputs"][1]).suffix, ".webp")
        self.assertEqual(len(MockHandler.state["requests"]), 1)

    def test_uncertain_response_does_not_repeat_post_or_expose_key(self):
        MockHandler.state.update(status=504, response={"error": {"message": "timeout test-secret-key"}})
        code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertNotEqual(code, 0)
        self.assertIn("timeout", result["error"])
        self.assertNotIn("test-secret-key", str(result))
        self.assertIn("未确认", result["hint"])
        self.assertEqual(len(MockHandler.state["requests"]), 1)

    def test_removed_task_commands_and_flags_fail_before_any_request(self):
        for arguments in (["wait", "old-id"], ["status", "old-id"],
                          ["generate", "--prompt", "cat", "--detach"],
                          ["generate", "--prompt", "cat", "--yield-after", "2"]):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                MODULE.main(arguments)
        self.assertEqual(MockHandler.state["requests"], [])

    def test_old_submission_timeout_does_not_limit_sync_request(self):
        config = MODULE.validate_config({"api_key": "example", "request_timeout_seconds": 60})
        self.assertEqual(config["sync_timeout_seconds"], 600)
        parser = MODULE.build_parser()
        args = parser.parse_args(["generate", "--prompt", "cat"])
        with patch.object(MODULE, "request_json", side_effect=MODULE.RequestFailure("timeout", retryable=True)) as post:
            with self.assertRaises(MODULE.RequestFailure):
                MODULE.request_images(args, config, MODULE._request_parameters(args, config))
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["timeout"], 600)

    def test_api_key_can_be_redacted_from_error_text(self):
        self.assertEqual(
            MODULE._redact_secret("upstream echoed test-secret-key", "test-secret-key"),
            "upstream echoed [REDACTED]",
        )

    def test_config_file_is_private_and_environment_key_is_supported(self):
        config_path = self.root / "config.json"
        MODULE.atomic_write_json(config_path, {**MODULE.DEFAULT_CONFIG, "api_key": "saved"})
        if os.name == "posix":
            self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        previous = os.environ.get("TOKENTOKEN_IMAGE_API_KEY")
        os.environ["TOKENTOKEN_IMAGE_API_KEY"] = "environment-key"
        try:
            loaded = MODULE.load_config(self.root)
        finally:
            if previous is None:
                os.environ.pop("TOKENTOKEN_IMAGE_API_KEY", None)
            else:
                os.environ["TOKENTOKEN_IMAGE_API_KEY"] = previous
        self.assertEqual(loaded["api_key"], "environment-key")

    def test_agent_can_configure_from_stdin_without_echoing_key(self):
        data_root = Path(self.temporary.name) / "chat-config"
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT_PATH),
                "configure",
                "--from-stdin",
                "--config-dir",
                str(data_root),
                "--json",
            ],
            input="chat-secret-key\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("chat-secret-key", result.stdout)
        saved = json.loads((data_root / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["api_key"], "chat-secret-key")
        self.assertEqual(saved["base_url"], "https://edge.1token-store.com")
        self.assertNotIn("model", saved)
        self.assertEqual(json.loads(result.stdout)["model"], "gpt-image-2.6")
        self.assertEqual({p.name for p in data_root.iterdir()}, {"config.json"})

    def test_doctor_is_read_only_even_when_directories_are_missing(self):
        new_root = self.base / "never-created" / MODULE.SKILL_NAME
        config_before = (self.config_root / "config.json").read_bytes()
        with patch.object(Path, "mkdir", side_effect=AssertionError("doctor must not create directories")):
            with patch.object(MODULE.tempfile, "NamedTemporaryFile", side_effect=AssertionError("doctor must not probe writes")):
                code, result = self.run_cli(["doctor"], data_root=new_root)
        self.assertEqual(code, 0)
        self.assertFalse(result["data_dir_write_checked"])
        self.assertFalse(new_root.parent.exists())
        self.assertEqual((self.config_root / "config.json").read_bytes(), config_before)
        self.assertEqual(MockHandler.state["requests"], [])

    def test_missing_configuration_does_not_create_home_or_workspace(self):
        config_root = self.base / "absent-config"
        data_root = self.base / "absent-data"
        for command in (["doctor"], ["generate", "--prompt", "cat"]):
            output = io.StringIO()
            with redirect_stdout(output):
                code = MODULE.main([*command, "--config-dir", str(config_root), "--data-dir", str(data_root), "--json"])
            self.assertEqual(code, 2)
            self.assertFalse(json.loads(output.getvalue())["ok"])
        self.assertFalse(config_root.exists())
        self.assertFalse(data_root.exists())
        self.assertEqual(MockHandler.state["requests"], [])

    def test_read_only_home_supports_generation_and_edit(self):
        config_file = self.config_root / "config.json"
        before = config_file.read_bytes()
        reference = self.base / "参考 图.png"
        reference.write_bytes(b"reference")
        real_write = MODULE.atomic_write_json

        def guard_home(path, value, private=True):
            self.assertNotIn(self.config_root, path.resolve().parents)
            return real_write(path, value, private)

        if os.name == "posix":
            config_file.chmod(0o400)
            self.config_root.chmod(0o500)
        try:
            with patch.object(MODULE, "atomic_write_json", side_effect=guard_home):
                code, completed = self.run_cli(["generate", "--prompt", "cat"])
                self.assertEqual(code, 0)
                self.assertTrue(completed["completed"])
                code, edited = self.run_cli(["edit", "--image", str(reference), "--prompt", "snow"])
                self.assertEqual(code, 0)
                self.assertTrue(edited["completed"])
        finally:
            if os.name == "posix":
                self.config_root.chmod(0o700)
                config_file.chmod(0o600)
        self.assertEqual(config_file.read_bytes(), before)
        self.assertEqual({p.name for p in self.config_root.iterdir()}, {"config.json"})
        self.assertFalse((self.root / "config.json").exists())
        for path in completed["outputs"] + edited["outputs"]:
            self.assertTrue(Path(path).is_relative_to(self.root))

    def test_sessions_default_to_their_own_directories(self):
        config_before = (self.config_root / "config.json").read_bytes()
        outputs = []
        for folder in ("会话 A", "会话 B"):
            workspace = self.base / folder
            workspace.mkdir()
            output = io.StringIO()
            with patch.object(Path, "cwd", return_value=workspace), redirect_stdout(output):
                code = MODULE.main([
                    "generate", "--prompt", "cat",
                    "--config-dir", str(self.config_root), "--json",
                ])
            self.assertEqual(code, 0)
            result = json.loads(output.getvalue())
            expected = workspace / MODULE.SKILL_NAME
            self.assertEqual(result["data_dir"], str(expected))
            self.assertTrue(Path(result["outputs"][0]).is_relative_to(expected))
            outputs.extend(result["outputs"])
            self.assertFalse((expected / "config.json").exists())
        self.assertNotEqual(outputs[0], outputs[1])
        self.assertEqual((self.config_root / "config.json").read_bytes(), config_before)

    def test_explicit_data_dir_works_from_skill_directory(self):
        selected = self.base / "会话 空格" / MODULE.SKILL_NAME
        result = subprocess.run([
            sys.executable, "-B", str(SCRIPT_PATH), "generate", "--prompt", "cat",
            "--config-dir", str(self.config_root), "--data-dir", str(selected),
            "--json",
        ], cwd=SCRIPT_PATH.parent, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["data_dir"], str(selected))
        self.assertTrue(Path(payload["outputs"][0]).is_relative_to(selected))

    def test_unwritable_output_directory_prevents_paid_submission(self):
        real_probe = MODULE.tempfile.NamedTemporaryFile

        def probe(*args, **kwargs):
            if Path(kwargs["dir"]).name == "outputs":
                raise PermissionError("read-only outputs")
            return real_probe(*args, **kwargs)

        with patch.object(MODULE.tempfile, "NamedTemporaryFile", side_effect=probe):
            code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertEqual(code, 2)
        self.assertIn("outputs", result["error"])
        self.assertEqual(MockHandler.state["requests"], [])

    @unittest.skipUnless(os.name == "posix", "directory symlink creation requires extra privileges on Windows")
    def test_output_symlink_cannot_write_back_into_home(self):
        (self.root / "outputs").rmdir()
        (self.root / "outputs").symlink_to(self.config_root, target_is_directory=True)
        before = {p.name: p.read_bytes() for p in self.config_root.iterdir()}
        code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertEqual(code, 2)
        self.assertIn("链接", result["error"])
        self.assertEqual(MockHandler.state["requests"], [])
        self.assertEqual({p.name: p.read_bytes() for p in self.config_root.iterdir()}, before)

    def test_invalid_data_path_does_not_fall_back_to_home(self):
        blocked = self.base / "not-a-directory"
        blocked.write_text("file", encoding="utf-8")
        code, result = self.run_cli(["generate", "--prompt", "cat", "--allow-project-fallback"], data_root=blocked)
        self.assertEqual(code, 2)
        self.assertFalse((self.config_root / "outputs").exists())
        self.assertTrue(result["warnings"])
        self.assertEqual(MockHandler.state["requests"], [])

    def test_config_directory_and_skill_code_cannot_be_runtime_storage(self):
        for root in (self.config_root, self.config_root / "nested", SCRIPT_PATH.parent / "outputs"):
            code, result = self.run_cli(["generate", "--prompt", "cat"], data_root=root)
            self.assertEqual(code, 2)
            self.assertFalse(result["ok"])
        self.assertEqual(MockHandler.state["requests"], [])

    def test_legacy_home_environment_is_only_a_config_alias(self):
        project = self.base / "project"
        with patch.dict(os.environ, {"TOKENTOKEN_IMAGE_HOME": str(self.config_root)}):
            self.assertEqual(MODULE.resolve_config_root(), self.config_root)
            self.assertEqual(MODULE.resolve_data_root(cwd=project), project / MODULE.SKILL_NAME)
            output = io.StringIO()
            with redirect_stdout(output):
                code = MODULE.main(["doctor", "--data-dir", str(self.root), "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(output.getvalue())["warnings"])
        self.assertFalse(project.exists())

    def test_explicit_paths_override_new_and_legacy_environment(self):
        with patch.dict(os.environ, {
            "TOKENTOKEN_IMAGE_HOME": str(self.base / "legacy"),
            "TOKENTOKEN_IMAGE_CONFIG_DIR": str(self.base / "new-config"),
            "TOKENTOKEN_IMAGE_DATA_DIR": str(self.base / "new-data"),
        }):
            self.assertEqual(MODULE.resolve_config_root(), self.base / "new-config")
            self.assertEqual(MODULE.resolve_config_root(self.config_root), self.config_root)
            self.assertEqual(MODULE.resolve_data_root(), self.base / "new-data")
            self.assertEqual(MODULE.resolve_data_root(self.root), self.root)

    def test_unpinned_config_uses_new_default_in_api_request(self):
        raw = {key: value for key, value in self.config.items() if key != "model"}
        MODULE.atomic_write_json(self.config_root / "config.json", raw)
        before = (self.config_root / "config.json").read_bytes()
        code, result = self.run_cli(["generate", "--prompt", "cat"])
        self.assertEqual(code, 0)
        request = next(r for r in MockHandler.state["requests"] if r["method"] == "POST")
        self.assertEqual(json.loads(request["body"])["model"], "gpt-image-2.6")
        self.assertEqual((self.config_root / "config.json").read_bytes(), before)

    def test_old_model_is_preserved_until_explicitly_reset(self):
        raw = {**self.config, "model": "gpt-image-2.5", "custom_setting": "keep-me"}
        config_file = self.config_root / "config.json"
        MODULE.atomic_write_json(config_file, raw)
        before = config_file.read_bytes()
        code, result = self.run_cli(["doctor"])
        self.assertEqual(code, 0)
        self.assertEqual(result["model"], "gpt-image-2.5")
        self.assertEqual(result["default_model"], "gpt-image-2.6")
        self.assertEqual(result["model_source"], "config")
        self.assertEqual(config_file.read_bytes(), before)
        output = io.StringIO()
        with redirect_stdout(output):
            code = MODULE.main([
                "configure", "--keep-key", "--use-default-model",
                "--config-dir", str(self.config_root), "--json",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["model"], "gpt-image-2.6")
        self.assertNotIn("test-secret-key", output.getvalue())
        saved = json.loads(config_file.read_text(encoding="utf-8"))
        self.assertNotIn("model", saved)
        self.assertEqual(saved["api_key"], "test-secret-key")
        self.assertEqual(saved["custom_setting"], "keep-me")

    def test_configuration_can_pin_any_supported_model(self):
        for model in MODULE.RECOMMENDED_MODELS:
            args = MODULE.build_parser().parse_args(["configure", "--keep-key", "--model", model])
            result = MODULE.configure(self.config_root, args)
            self.assertEqual(result["model"], model)
            self.assertEqual(result["model_source"], "config")
            self.assertEqual(MODULE.load_config(self.config_root)["model"], model)

    def test_old_configure_data_dir_fails_with_clear_migration_guidance(self):
        target = self.base / "do-not-place-key-here"
        code, result = self.run_cli(["configure", "--from-stdin"], data_root=target)
        self.assertEqual(code, 2)
        self.assertIn("--config-dir", result["error"])
        self.assertFalse(target.exists())

    def test_stdin_configuration_does_not_save_an_environment_key_by_accident(self):
        args = MODULE.build_parser().parse_args(["configure", "--from-stdin"])
        with patch.dict(os.environ, {"TOKENTOKEN_IMAGE_API_KEY": "environment-secret"}):
            with patch.object(sys, "stdin", io.StringIO("intended-secret\n")):
                MODULE.configure(self.config_root, args)
        saved = json.loads((self.config_root / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["api_key"], "intended-secret")

if __name__ == "__main__":
    unittest.main()
