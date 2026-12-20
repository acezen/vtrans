"""本地模型翻译（OpenAI 兼容服务）的桩测：不碰网络。

覆盖：本地模式无需 API Key 的配置校验、payload 差异、response_format 降级、
连接失败提示、本地默认参数、BatchOverflow 二分，以及云端路径不回归。

跑法：`.venv/bin/python -m unittest discover -s tests -v`
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from typer.testing import CliRunner

from vtrans import cli
from vtrans.config import DEFAULT_LOCAL_LLM_BASE, Config
from vtrans.state import State
from vtrans.subtitle import Cue
from vtrans.translate import BatchOverflow, TranslationError, Translator

_LLM_ENV_VARS = (
    "VTRANS_LLM_PROVIDER",
    "VTRANS_LLM_BASE",
    "VTRANS_LLM_KEY",
    "VTRANS_LLM_MODEL",
    "VTRANS_LLM_THINKING",
    "VTRANS_LLM_RESPONSE_FORMAT",
    "VTRANS_BATCH_SIZE",
    "VTRANS_MAX_OUTPUT_TOKENS",
    "VTRANS_LLM_RETRIES",
    "VTRANS_LLM_CONCURRENCY",
    "VTRANS_LLM_TIMEOUT",
    "VTRANS_LLM_CONNECT_TIMEOUT",
)


@contextlib.contextmanager
def llm_env(**overrides: object):
    """隔离测试期间的 VTRANS_LLM_* 环境变量（含项目根目录 .env 载入的值）。"""
    saved = {name: os.environ.get(name) for name in _LLM_ENV_VARS}
    try:
        for name in _LLM_ENV_VARS:
            os.environ.pop(name, None)
        for name, value in overrides.items():
            os.environ[name] = str(value)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _translator(config: Config, handler) -> Translator:
    """构造 Translator 并换上 MockTransport，确保不发真实网络请求。"""
    translator = Translator(config)
    translator.client.close()
    translator.client = httpx.Client(
        base_url=config.llm_base.rstrip("/"),
        transport=httpx.MockTransport(handler),
        trust_env=False,
    )
    return translator


def _chat_ok(request: httpx.Request, content: str = '{"items": []}') -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
        request=request,
    )


class LocalConfigTest(unittest.TestCase):
    def test_local_mode_does_not_require_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_BASE="http://127.0.0.1:11434/v1",
            VTRANS_LLM_MODEL="qwen2.5:14b",
        ):
            config = Config(home=Path(tmp))
            self.assertTrue(config.is_local)
            self.assertEqual(config.llm_key, "")
            config.require_llm()  # 不应抛错

    def test_local_base_defaults_and_missing_model_has_clear_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local"
        ):
            config = Config(home=Path(tmp))
            self.assertEqual(config.llm_base, DEFAULT_LOCAL_LLM_BASE)
            with self.assertRaises(RuntimeError) as ctx:
                config.require_llm()
            message = str(ctx.exception)
            self.assertIn("VTRANS_LLM_MODEL", message)
            self.assertIn("本地模式", message)
            self.assertIn("VTRANS_LLM_PROVIDER=local", message)
            self.assertIn("Ollama", message)
            self.assertIn("llama-server", message)
            self.assertIn("VTRANS_LLM_KEY=  # 可留空", message)

    def test_cloud_still_requires_base_key_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env():
            config = Config(home=Path(tmp))
            self.assertFalse(config.is_local)
            with self.assertRaises(RuntimeError) as ctx:
                config.require_llm()
            message = str(ctx.exception)
            for name in ("VTRANS_LLM_BASE", "VTRANS_LLM_KEY", "VTRANS_LLM_MODEL"):
                self.assertIn(name, message)

    def test_local_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
        ):
            config = Config(home=Path(tmp))
            self.assertEqual(config.batch_size, 20)
            self.assertEqual(config.llm_max_output_tokens, 2048)
            self.assertEqual(config.llm_max_retries, 3)
            self.assertEqual(config.llm_concurrency, 1)
            self.assertEqual(config.llm_timeout, 600.0)
            self.assertEqual(config.llm_connect_timeout, 15.0)
            self.assertFalse(config.should_send_response_format())

    def test_cloud_defaults_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_BASE="https://api.example.com/v1",
            VTRANS_LLM_KEY="sk-test",
            VTRANS_LLM_MODEL="deepseek-chat",
        ):
            config = Config(home=Path(tmp))
            self.assertFalse(config.is_local)
            self.assertEqual(config.batch_size, 50)
            self.assertEqual(config.llm_max_output_tokens, 8000)
            self.assertEqual(config.llm_max_retries, 4)
            self.assertEqual(config.llm_concurrency, 2)
            self.assertEqual(config.llm_timeout, 120.0)
            self.assertEqual(config.llm_connect_timeout, 15.0)
            self.assertTrue(config.should_send_response_format())

    def test_local_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
            VTRANS_BATCH_SIZE="7",
            VTRANS_MAX_OUTPUT_TOKENS="512",
            VTRANS_LLM_RETRIES="2",
            VTRANS_LLM_CONCURRENCY="3",
            VTRANS_LLM_TIMEOUT="900",
            VTRANS_LLM_CONNECT_TIMEOUT="5",
            VTRANS_LLM_RESPONSE_FORMAT="json",
        ):
            config = Config(home=Path(tmp))
            self.assertEqual(config.batch_size, 7)
            self.assertEqual(config.llm_max_output_tokens, 512)
            self.assertEqual(config.llm_max_retries, 2)
            self.assertEqual(config.llm_concurrency, 3)
            self.assertEqual(config.llm_timeout, 900.0)
            self.assertEqual(config.llm_connect_timeout, 5.0)
            self.assertTrue(config.should_send_response_format())

    def test_response_format_none_and_provider_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
            VTRANS_LLM_RESPONSE_FORMAT="none",
        ):
            self.assertFalse(Config(home=Path(tmp)).should_send_response_format())
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="bogus"
        ):
            with self.assertRaises(ValueError):
                Config(home=Path(tmp))

    def test_constructor_provider_override_uses_local_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(VTRANS_LLM_MODEL="m"):
            config = Config(home=Path(tmp), llm_provider="local")
            self.assertTrue(config.is_local)
            self.assertEqual(config.llm_base, DEFAULT_LOCAL_LLM_BASE)
            self.assertEqual(config.batch_size, 20)
            self.assertEqual(config.llm_concurrency, 1)


class PayloadTest(unittest.TestCase):
    def test_local_payload_omits_thinking_and_response_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_BASE="http://127.0.0.1:8080/v1",
            VTRANS_LLM_MODEL="local-model",
        ):
            config = Config(home=Path(tmp))
            with Translator(config) as translator:
                payload = translator._payload("system", "user", 0.2)

            self.assertNotIn("thinking", payload)
            self.assertNotIn("response_format", payload)
            self.assertEqual(payload["model"], "local-model")
            self.assertEqual(payload["max_tokens"], 2048)
            self.assertEqual(payload["messages"][0]["content"], "system")

    def test_local_never_sends_thinking_even_if_env_enables_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
            VTRANS_LLM_THINKING="enabled",
            VTRANS_LLM_RESPONSE_FORMAT="json",
        ):
            config = Config(home=Path(tmp))
            with Translator(config) as translator:
                payload = translator._payload("system", "user", 0.2)

            self.assertNotIn("thinking", payload)
            self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_cloud_payload_keeps_thinking_and_response_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_BASE="https://api.example.com/v1",
            VTRANS_LLM_KEY="sk-test",
            VTRANS_LLM_MODEL="deepseek-chat",
        ):
            config = Config(home=Path(tmp))
            with Translator(config) as translator:
                payload = translator._payload("system", "user", 0.2)

            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertEqual(payload["max_tokens"], 8000)

    def test_cloud_payload_omits_thinking_when_disabled_by_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_BASE="https://api.example.com/v1",
            VTRANS_LLM_KEY="sk-test",
            VTRANS_LLM_MODEL="deepseek-chat",
            VTRANS_LLM_THINKING="",
        ):
            config = Config(home=Path(tmp))
            with Translator(config) as translator:
                payload = translator._payload("system", "user", 0.2)

            self.assertNotIn("thinking", payload)
            self.assertEqual(payload["response_format"], {"type": "json_object"})


class ChatBehaviourTest(unittest.TestCase):
    def test_local_empty_key_sends_placeholder_bearer(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("authorization", "")
            return _chat_ok(request)

        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
        ):
            config = Config(home=Path(tmp))
            with _translator(config, handler) as translator:
                translator._chat("system", "user")

        self.assertEqual(seen["authorization"], "Bearer local")

    def test_cloud_request_keeps_real_key(self) -> None:
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("authorization", "")
            return _chat_ok(request)

        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_BASE="https://api.example.com/v1",
            VTRANS_LLM_KEY="sk-test",
            VTRANS_LLM_MODEL="deepseek-chat",
        ):
            config = Config(home=Path(tmp))
            with _translator(config, handler) as translator:
                translator._chat("system", "user")

        self.assertEqual(seen["authorization"], "Bearer sk-test")

    def test_response_format_rejected_falls_back_and_remembers(self) -> None:
        requests: list[dict] = []
        responses = [
            httpx.Response(
                400,
                json={"error": {"message": "response_format json_object is not supported"}},
            ),
            httpx.Response(200, json={"choices": [{"message": {"content": '{"items": []}'}}]}),
            httpx.Response(200, json={"choices": [{"message": {"content": '{"items": []}'}}]}),
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            requests.append(body)
            response = responses.pop(0)
            response.request = request
            return response

        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
            VTRANS_LLM_RESPONSE_FORMAT="json",
            VTRANS_LLM_RETRIES="1",
        ):
            config = Config(home=Path(tmp))
            with _translator(config, handler) as translator:
                first = translator._chat("system", "user")
                second = translator._chat("system", "user")

        self.assertEqual(first, '{"items": []}')
        self.assertEqual(second, '{"items": []}')
        self.assertEqual(len(requests), 3)
        self.assertIn("response_format", requests[0])
        self.assertNotIn("response_format", requests[1])
        self.assertNotIn("response_format", requests[2])
        self.assertNotIn("thinking", requests[0])

    def test_connection_failure_has_local_hint(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused", request=request)

        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_BASE="http://127.0.0.1:11434/v1",
            VTRANS_LLM_MODEL="qwen2.5:14b",
        ):
            config = Config(home=Path(tmp))
            with _translator(config, handler) as translator:
                with self.assertRaises(TranslationError) as ctx:
                    translator._chat("system", "user")

        message = str(ctx.exception)
        self.assertIn("无法连接本地模型服务", message)
        self.assertIn("http://127.0.0.1:11434/v1/chat/completions", message)
        self.assertIn("qwen2.5:14b", message)
        self.assertIn("是否已启动", message)
        self.assertIn("VTRANS_LLM_BASE", message)
        self.assertIn("VTRANS_LLM_MODEL", message)
        self.assertIn("Ollama", message)
        self.assertIn("llama-server", message)

    def test_timeout_has_actionable_hint(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
            VTRANS_LLM_TIMEOUT="900",
        ):
            config = Config(home=Path(tmp))
            with _translator(config, handler) as translator:
                with self.assertRaises(TranslationError) as ctx:
                    translator._chat("system", "user")

        message = str(ctx.exception)
        self.assertIn("本地模型服务响应超时", message)
        self.assertIn("900s", message)
        self.assertIn("VTRANS_LLM_TIMEOUT", message)

    def test_local_batch_overflow_still_splits(self) -> None:
        calls: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            user = body["messages"][1]["content"]
            count = int(re.search(r"共 (\d+) 条", user).group(1))
            calls.append(count)
            if count == 4:
                return httpx.Response(
                    400,
                    json={"error": {"message": "maximum context length exceeded"}},
                    request=request,
                )
            items = [{"id": i, "text": f"译文{i}"} for i in range(count)]
            content = json.dumps({"items": items}, ensure_ascii=False)
            return _chat_ok(request, content)

        with tempfile.TemporaryDirectory() as tmp, llm_env(
            VTRANS_LLM_PROVIDER="local",
            VTRANS_LLM_MODEL="local-model",
        ):
            config = Config(home=Path(tmp))
            with _translator(config, handler) as translator:
                cues = [Cue(float(i), float(i) + 1, f"line {i}") for i in range(4)]
                texts = translator._translate_batch(cues, "title", [])

        # 二分后的两个子批次各自从 id=0 重新编号，因此返回各自批内的译文
        self.assertEqual(texts, ["译文0", "译文1", "译文0", "译文1"])
        self.assertEqual(calls, [4, 2, 2])
        self.assertIsInstance(BatchOverflow("x"), TranslationError)


class CliOptionTest(unittest.TestCase):
    def test_run_accepts_llm_local_and_overrides(self) -> None:
        captured: dict = {}

        def fake_run_many(config, profile, urls, **kwargs):
            captured["config"] = config
            return [
                cli.runner.JobResult(
                    video_id="vid00000001",
                    source_url=urls[0],
                    state=State.DONE,
                )
            ]

        runner = CliRunner()
        with tempfile.TemporaryDirectory() as tmp, llm_env(), mock.patch.object(
            cli.runner, "run_many", fake_run_many
        ):
            result = runner.invoke(
                cli.app,
                [
                    "run",
                    "https://youtu.be/x",
                    "--home",
                    tmp,
                    "--llm",
                    "local",
                    "--llm-base",
                    "http://127.0.0.1:11434/v1",
                    "--llm-model",
                    "qwen2.5:14b",
                ],
            )

        self.assertEqual(result.exit_code, 0, result.output)
        config = captured["config"]
        self.assertTrue(config.is_local)
        self.assertEqual(config.llm_base, "http://127.0.0.1:11434/v1")
        self.assertEqual(config.llm_model, "qwen2.5:14b")
        self.assertEqual(config.batch_size, 20)

    def test_resume_accepts_local_llm_flag(self) -> None:
        captured: dict = {}

        def fake_resume_many(config, profile, video_ids, **kwargs):
            captured["config"] = config
            return []

        runner = CliRunner()
        with (
            tempfile.TemporaryDirectory() as tmp,
            llm_env(),
            mock.patch.object(cli.collection, "resume_collections", return_value=[]),
            mock.patch.object(cli.runner, "resume_many", fake_resume_many),
        ):
            result = runner.invoke(
                cli.app, ["resume", "--home", tmp, "--local-llm"]
            )

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(captured["config"].is_local)


if __name__ == "__main__":
    unittest.main()
