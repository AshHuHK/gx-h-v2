"""Regression checks for the pinned OAuth launcher and role effort selection."""

from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from gx_core.p0 import codex_runtime, deployment, profiles


def profile_environment(**values):
    # All settings, including bypass-list examples, stay out of the process environment.
    return patch.object(profiles, "os", SimpleNamespace(environ=values))


class DeploymentTests(unittest.TestCase):
    def test_native_app_server_uses_the_current_release_binary(self):
        with patch.object(codex_runtime, "resolve_text", return_value="/release/vendor/codex") as installed:
            with profile_environment(GX_P0_CODEX="/opt/gx/bin/other-codex"):
                self.assertEqual(profiles.app_server_argv(provider="openai")[0], "/release/vendor/codex")
            installed.assert_called_once_with()

    def test_status_reuses_verified_version_for_unchanged_executable(self):
        from hashlib import sha256
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            binary = Path(tmp) / codex_runtime.BUNDLED_BINARY
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"fixture")
            binary.chmod(0o700)
            response = SimpleNamespace(returncode=0, stdout=f"codex-cli {profiles.CODEX_VERSION}\n")
            with patch.object(codex_runtime, "_release_root", return_value=Path(tmp)), \
                 patch.object(codex_runtime.codex_pin, "BINARY_SHA256", sha256(b"fixture").hexdigest()), \
                 patch.object(codex_runtime.subprocess, "run", return_value=response) as launch:
                self.assertEqual(deployment._version({}), profiles.CODEX_VERSION)
                self.assertEqual(deployment._version({}), profiles.CODEX_VERSION)
                self.assertEqual(launch.call_count, 1)
                binary.write_bytes(b"changed binary")
                with self.assertRaises(codex_runtime.CodexRuntimeUnavailable):
                    deployment._version({})
                self.assertEqual(launch.call_count, 1)

    def test_candidate_verifies_binary_before_start(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tempdir:
            binary = Path(tempdir) / "codex"
            binary.write_bytes(b"untrusted bytes")
            with patch.object(codex_runtime, "observed_version") as version:
                with self.assertRaises(codex_runtime.CodexRuntimeUnavailable):
                    codex_runtime._check_version(binary, (1,), profiles.CODEX_VERSION)
                version.assert_not_called()

    def test_kimi_test_argv_preserves_model_agent_generation(self):
        with patch.object(codex_runtime, "resolve_text", return_value="/test/vendor/codex"):
            argv = profiles.app_server_argv(test_mode=True, provider="kimi")
            self.assertIn("features.multi_agent_v2={enabled=false}", argv)
            self.assertIn("respect_system_proxy", argv)
            self.assertIn("system_proxy_fallback", argv)

    def test_roles_and_task_classes(self):
        expected = {
            "main": "ultra", "role.coordinator": "ultra", "team-lead": "ultra",
            "PLANNING": "max", "REASONING": "max", "coding": "max", "adapter_author": "max",
            "evidence_reviewer": "max", "VERIFICATION": "max", "simple": "xhigh",
            "EXECUTION": "xhigh", "TESTING": "xhigh",
        }
        with profile_environment():
            for role, effort in expected.items():
                self.assertEqual(profiles.role_profile(role), {"effort": effort, "model": "gpt-6.2-astra"})
            self.assertEqual(profiles.provider_name(), "openai")
        with profile_environment(GX_P0_TEST="1", GX_P0_TEST_PROVIDER="local", GX_P0_MODEL="fixture"):
            for role in expected:
                self.assertEqual(profiles.role_profile(role), {"model": "fixture", "effort": "xhigh"})
            argv = profiles.app_server_argv()
            self.assertIn('model_provider="local"', argv)
            self.assertIn('agents.default_subagent_reasoning_effort="xhigh"', argv)
            self.assertTrue(any("expose_spawn_agent_model_overrides=false" in flag for flag in argv))
        with profile_environment(GX_P0_TEST_PROVIDER="local"):
            with self.assertRaisesRegex(ValueError, "GX_P0_TEST=1"):
                profiles.codex_argv()
        with profile_environment(GX_P0_TEST="1", GX_P0_TEST_PROVIDER="local"):
            argv = profiles.app_server_argv(test_mode=False, provider="openai")
            self.assertNotIn('model_reasoning_effort="xhigh"', argv)
            self.assertIn('model_provider="openai"', argv)
            self.assertEqual(profiles.effort_for("main", test_mode=False), "ultra")
        with profile_environment():
            self.assertIn('model_provider="local"', profiles.app_server_argv(test_mode=True, provider="local"))

    def test_proxy_settings_preserve_restrictions_and_fail_closed(self):
        with profile_environment(NO_PROXY="localhost,example.invalid", no_proxy="localhost,127.0.0.1"):
            env = profiles.proxy_settings()
            self.assertEqual(env["NO_PROXY"], "localhost")
            self.assertEqual(env["no_proxy"], env["NO_PROXY"])
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                self.assertEqual(env[key], "http://127.0.0.1:7890")
            for key in ("ALL_PROXY", "all_proxy"):
                self.assertEqual(env[key], "socks5h://127.0.0.1:7891")
        with patch.object(profiles.socket, "create_connection", side_effect=ConnectionRefusedError) as connect:
            with self.assertRaisesRegex(ConnectionError, "127.0.0.1:7890"):
                profiles.clash_env()
            connect.assert_called_once_with(("127.0.0.1", 7890), timeout=2)

    def test_native_http_requires_both_protocol_routes_and_preserves_every_proxy(self):
        with patch.object(profiles.socket, "create_connection") as connect:
            settings = profiles.clash_env(native_http=True)
            connect.assert_called_once_with(("127.0.0.1", 7890), timeout=2)
            self.assertEqual(settings["ALL_PROXY"], "socks5h://127.0.0.1:7891")
            self.assertEqual(settings["all_proxy"], settings["ALL_PROXY"])
            self.assertEqual(settings["HTTPS_PROXY"], settings["HTTP_PROXY"])
        with patch.object(profiles, "proxy_settings", return_value={"HTTP_PROXY": "http://127.0.0.1:7890"}):
            with self.assertRaisesRegex(ConnectionError, "HTTPS_PROXY"):
                profiles.clash_env(native_http=True)
        with patch.object(profiles.socket, "create_connection", side_effect=ConnectionRefusedError):
            with self.assertRaisesRegex(ConnectionError, "127.0.0.1:7890"):
                profiles.clash_env(native_http=True)

    def test_status_reports_only_predefined_modes(self):
        for output, rc, expected in [
            ("Logged in using ChatGPT", 0, "chatgpt"),
            ("API key configured - [masked fixture]", 0, "other_auth"),
            ("Not logged in", 1, "signed_out"),
            ("A storage error with private details", 1, "unavailable"),
        ]:
            with self.subTest(state=expected), patch.object(deployment.subprocess, "run") as invoked:
                invoked.return_value = SimpleNamespace(stdout="", stderr=output, returncode=rc)
                self.assertEqual(deployment._login_state({}), expected)
                self.assertEqual(invoked.call_args.args[0][-2:], ["login", "status"])

    def test_existing_oauth_login_reuses_authorization(self):
        with profile_environment(), patch.object(deployment, "clash_env", return_value={}), \
             patch.object(deployment, "_version", return_value=profiles.CODEX_VERSION), \
             patch.object(deployment, "_login_state", return_value="chatgpt"), \
             patch.object(deployment.subprocess, "run") as invoked, redirect_stdout(StringIO()) as out:
            self.assertEqual(deployment._login(Namespace(command="login")), 0)
            self.assertEqual(json.loads(out.getvalue()), {"chatgpt_oauth": True, "login": "chatgpt"})
            invoked.assert_not_called()

    def test_account_or_model_mismatch_stops_before_inference(self):
        env = {"HTTP_PROXY": "http://127.0.0.1:7890", "ALL_PROXY": "socks5h://127.0.0.1:7891",
               "NO_PROXY": "localhost"}
        for account, models in [("apiKey", []), ("chatgpt", ["xhigh"])]:
            with self.subTest(account=account), profile_environment(), \
                 patch.object(deployment, "clash_env", return_value=env), \
                 patch.object(deployment, "_version", return_value=profiles.CODEX_VERSION), \
                 patch.object(deployment, "AppServerClient") as factory, redirect_stdout(StringIO()) as out:
                client = factory.return_value.__enter__.return_value
                rows = [{"model": profiles.DEFAULT_MODEL,
                         "supportedReasoningEfforts": [{"reasoningEffort": v} for v in models]}]
                client.request.side_effect = [{}, {"account": {"type": account}}, {"data": rows}]
                self.assertEqual(deployment._doctor(Namespace(smoke=True)), 1)
                self.assertFalse(json.loads(out.getvalue())["ready"])
                self.assertNotIn("turn/start", [call.args[0] for call in client.request.call_args_list])

    def test_smoke_checks_selected_thread_turn_and_final_message(self):
        client = Mock()
        client.request.side_effect = [
            {"thread": {"id": "t"}, "reasoningEffort": "xhigh", "model": "model", "modelProvider": "openai"},
            {"turn": {"id": "r"}},
        ]
        def receive(predicate, *, timeout):
            for thread, turn, text in [("another", "r", "GX_P0_OAUTH_OK"), ("t", "r", "GX_P0_OAUTH_OK"),
                                       ("t", "r", "different final text")]:
                message = {"method": "item/completed", "params": {"threadId": thread, "turnId": turn,
                           "item": {"type": "agentMessage", "text": text}}}
                self.assertFalse(predicate(SimpleNamespace(message=message)))
            self.assertTrue(predicate(SimpleNamespace(message={"method": "turn/completed", "params": {
                "threadId": "t", "turn": {"id": "r", "status": "completed"}}})))
        client.run_until.side_effect = receive
        result = deployment._smoke(client, "/tmp", "openai", "model")
        self.assertFalse(result["matched"])
        self.assertEqual(client.request.call_args_list[1].args[1]["effort"], "xhigh")


if __name__ == "__main__":
    unittest.main()
