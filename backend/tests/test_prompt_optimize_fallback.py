from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.services.prompt_optimize_service import optimize_prompt


def _config(config_id: int, name: str) -> SimpleNamespace:
    return SimpleNamespace(id=config_id, name=name)


class _Response:
    def __init__(self, status_code: int, payload: object = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _ClientFactory:
    def __init__(self, responses: list[object]):
        self.responses = list(responses)
        self.urls: list[str] = []

    def __call__(self, *args, **kwargs):
        factory = self

        class _Client:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def post(self, url, **kwargs):
                factory.urls.append(url)
                item = factory.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        return _Client()


class _Database:
    def __init__(self, user: SimpleNamespace):
        self.user = user
        self.added = None
        self.committed = False

    def query(self, model):
        database = self

        class _Query:
            def filter(self, *args, **kwargs):
                return self

            def first(self):
                return database.user

        return _Query()

    def add(self, row):
        self.added = row

    def commit(self):
        self.committed = True


class PromptOptimizeFallbackTests(unittest.TestCase):
    def _run(
        self,
        responses: list[object],
        *,
        backup: SimpleNamespace | None,
        role: str = "user",
    ):
        primary = _config(1, "primary")
        database = _Database(SimpleNamespace(id=7, role=role))
        client_factory = _ClientFactory(responses)
        credit_calls: list[dict] = []

        def render_config(config, variables):
            return SimpleNamespace(request_url=f"https://api.test/{config.id}")

        def change_balance(*args, **kwargs):
            credit_calls.append(kwargs)

        with (
            patch(
                "app.services.prompt_optimize_service.resolve_scene_generation_configs",
                return_value=(primary, backup, None),
            ),
            patch("app.services.prompt_optimize_service.get_scene_credit_cost", return_value=1),
            patch("app.services.prompt_optimize_service.get_user_credit_balance", return_value=10),
            patch("app.services.prompt_optimize_service.build_secret_variables", return_value={}),
            patch("app.services.prompt_optimize_service.render_config", side_effect=render_config),
            patch("app.services.prompt_optimize_service.build_external_request_kwargs", return_value={"json": {}}),
            patch("app.services.prompt_optimize_service.change_user_credit_balance", side_effect=change_balance),
            patch("app.services.prompt_optimize_service.httpx.Client", side_effect=client_factory),
        ):
            result = optimize_prompt(
                database,
                7,
                "一只猫",
                style_name="写实",
                style_prompt="写实风格",
            )
        return result, client_factory.urls, credit_calls, database

    def test_primary_http_failure_uses_backup(self):
        result, urls, credit_calls, database = self._run(
            [
                _Response(500, {"error": "upstream"}),
                _Response(200, {"text": "优化后的猫"}),
            ],
            backup=_config(2, "backup"),
        )

        self.assertEqual(result, "优化后的猫")
        self.assertEqual(urls, ["https://api.test/1", "https://api.test/2"])
        self.assertEqual(len(credit_calls), 1)
        self.assertEqual(credit_calls[0]["delta"], -1)
        self.assertTrue(database.committed)
        self.assertEqual(database.added.optimized_prompt, "优化后的猫")

    def test_primary_timeout_uses_backup(self):
        result, urls, credit_calls, _database = self._run(
            [
                httpx.TimeoutException("timed out"),
                _Response(200, {"text": "超时后的备用结果"}),
            ],
            backup=_config(2, "backup"),
        )

        self.assertEqual(result, "超时后的备用结果")
        self.assertEqual(urls, ["https://api.test/1", "https://api.test/2"])
        self.assertEqual(len(credit_calls), 1)

    def test_primary_empty_content_uses_backup(self):
        result, urls, _credit_calls, _database = self._run(
            [
                _Response(200, {}),
                _Response(200, {"text": "空内容后的备用结果"}),
            ],
            backup=_config(2, "backup"),
        )

        self.assertEqual(result, "空内容后的备用结果")
        self.assertEqual(urls, ["https://api.test/1", "https://api.test/2"])

    def test_primary_success_does_not_call_backup(self):
        result, urls, credit_calls, _database = self._run(
            [_Response(200, {"text": "主接口结果"})],
            backup=_config(2, "backup"),
        )

        self.assertEqual(result, "主接口结果")
        self.assertEqual(urls, ["https://api.test/1"])
        self.assertEqual(len(credit_calls), 1)

    def test_primary_failure_without_backup_raises_and_skips_credit(self):
        with self.assertRaises(HTTPException) as caught:
            self._run([_Response(500, {"error": "upstream"})], backup=None)

        self.assertEqual(caught.exception.status_code, 502)
        self.assertIn("提示词优化失败", str(caught.exception.detail))

    def test_all_configs_fail_keeps_last_error_and_skips_credit(self):
        with self.assertRaises(HTTPException) as caught:
            self._run(
                [
                    _Response(500, {"error": "primary"}),
                    httpx.TimeoutException("timed out"),
                ],
                backup=_config(2, "backup"),
            )

        self.assertEqual(caught.exception.status_code, 504)
        self.assertEqual(caught.exception.detail, "提示词优化请求超时，请稍后重试")


if __name__ == "__main__":
    unittest.main()
