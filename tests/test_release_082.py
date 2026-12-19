import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings

import archive
import assistant_flow as ai
import catalog
import harness
import main
import task_agent
import task_history
from workspace import Workspace


class FakeResponse:
    def __init__(self, status=200, payload=b"{}", headers=None):
        self.status = status
        self.payload = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        self.headers = headers or {}

    def read(self, limit=-1):
        return self.payload

    def getheader(self, name):
        return self.headers.get(name)


class FakeConnection:
    def __init__(self, events, response):
        self.events = events
        self.response = response

    def request(self, method, route, body=None, headers=None):
        self.events.append(("request", method, route, body, headers))

    def getresponse(self):
        return self.response

    def close(self):
        self.events.append(("close",))


class AssistantApiTests(unittest.TestCase):
    def test_endpoint_allowlist(self):
        self.assertEqual(
            ai.endpoint("https://api.deepseek.com"),
            ("https", ai.DEEPSEEK_HOST, 443, ""),
        )
        self.assertEqual(
            ai.endpoint("https://api.deepseek.com/v1/"),
            ("https", ai.DEEPSEEK_HOST, 443, "/v1"),
        )
        self.assertEqual(
            ai.endpoint("https://api.deepseek.com:443/v1"),
            ("https", ai.DEEPSEEK_HOST, 443, "/v1"),
        )
        self.assertEqual(
            ai.endpoint("http://127.0.0.1:1234/v1/"),
            ("http", "127.0.0.1", 1234, "/v1"),
        )
        self.assertEqual(
            ai.endpoint("http://localhost:5678/v1"),
            ("http", "127.0.0.1", 5678, "/v1"),
        )
        self.assertEqual(
            ai.endpoint("http://[::1]:1234/v1"),
            ("http", "::1", 1234, "/v1"),
        )
        self.assertTrue(ai.is_cloud("https://api.deepseek.com/v1"))
        self.assertFalse(ai.is_cloud("http://127.0.0.1:1234/v1"))
        self.assertFalse(ai.is_cloud("https://example.com/v1"))
        for url in [
            "http://api.deepseek.com/v1",
            "https://api.deepseek.com.evil.test/v1",
            "https://user:pass@api.deepseek.com/v1",
            "https://api.deepseek.com/v1?x=1",
            "https://api.deepseek.com/v1#x",
            "https://api.deepseek.com:8443/v1",
            "https://api.deepseek.com/v2",
            "http://10.0.0.12:3000/v1",
            "http://127.0.0.1:1234/v2",
            "http://localhost@evil.net/v1",
        ]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                ai.endpoint(url)

    def test_https_request_auth_and_empty_body_post(self):
        events = []

        def https_factory(*args, **kwargs):
            events.append(("open", args, kwargs))
            return FakeConnection(events, FakeResponse(200, {"data": []}))

        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=False),
            patch.object(ai.http.client, "HTTPSConnection", side_effect=https_factory),
            patch.object(
                ai.http.client,
                "HTTPConnection",
                side_effect=AssertionError("应使用 HTTPS"),
            ),
        ):
            self.assertEqual(ai.models("https://api.deepseek.com/v1/"), [])
        opened = next(event for event in events if event[0] == "open")
        self.assertEqual(opened[1][:2], ("api.deepseek.com", 443))
        request = next(event for event in events if event[0] == "request")
        self.assertEqual(request[1:4], ("GET", "/v1/models", None))
        self.assertEqual(request[4]["Authorization"], "Bearer sk-test")

        events.clear()
        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=False),
            patch.object(ai.http.client, "HTTPSConnection", side_effect=https_factory),
        ):
            self.assertEqual(
                ai.request("https://api.deepseek.com", "chat/completions", {}),
                {"data": []},
            )
        request = next(event for event in events if event[0] == "request")
        self.assertEqual(request[1:4], ("POST", "/chat/completions", b"{}"))

    def test_missing_key_and_local_18038_without_auth(self):
        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False),
            patch.object(
                ai.http.client,
                "HTTPSConnection",
                side_effect=AssertionError("缺少密钥时不应连接"),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "DEEPSEEK_API_KEY"):
                ai.models("https://api.deepseek.com")

        events = []

        def http_factory(*args, **kwargs):
            events.append(("open", args, kwargs))
            return FakeConnection(
                events, FakeResponse(200, {"data": [{"id": "local-model"}]})
            )

        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=False),
            patch.object(ai.http.client, "HTTPConnection", side_effect=http_factory),
            patch.object(
                ai.http.client,
                "HTTPSConnection",
                side_effect=AssertionError("本机应使用 HTTP"),
            ),
        ):
            self.assertEqual(ai.models("http://127.0.0.1:18038/v1"), ["local-model"])
        request = next(event for event in events if event[0] == "request")
        self.assertNotIn("Authorization", request[4])

    def test_retry_transient_statuses(self):
        events = []
        responses = [
            FakeResponse(429, b"{}", {"Retry-After": "0"}),
            FakeResponse(503, b"busy"),
            FakeResponse(200, {"ok": True}),
        ]

        def https_factory(*args, **kwargs):
            return FakeConnection(events, responses.pop(0))

        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=False),
            patch.object(ai.http.client, "HTTPSConnection", side_effect=https_factory),
            patch.object(ai.time, "sleep") as sleep,
        ):
            self.assertEqual(
                ai.request(
                    "https://api.deepseek.com/v1",
                    "chat/completions",
                    {"model": "deepseek-flash"},
                ),
                {"ok": True},
            )
        self.assertEqual(len([event for event in events if event[0] == "request"]), 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.0, 2.0])

    def test_adapter_deepseek_options_and_untruncated_output(self):
        captured = {}

        def fake_request(url, path, body=None):
            captured.update(url=url, path=path, body=body)
            return {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "字" * 5200},
                    }
                ]
            }

        with (
            patch.dict(
                os.environ,
                {"DEEPSEEK_API_KEY": "sk-test", "ATLAS_MODEL_MAX_TOKENS": "12345"},
                clear=False,
            ),
            patch.object(ai, "request", side_effect=fake_request),
        ):
            answer = ai.adapter("https://api.deepseek.com/v1", "deepseek-flash")(
                "系统", "问题"
            )
        self.assertEqual(len(answer), 5200)
        self.assertEqual(captured["path"], "chat/completions")
        body = captured["body"]
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["max_tokens"], 12345)
        self.assertEqual(body["temperature"], 0.1)

    def test_local_qwen_default_limit_and_thinking_option(self):
        captured = {}

        def fake_request(url, path, body=None):
            captured.update(body=body)
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]
            }

        with (
            patch.dict(os.environ, {"ATLAS_MODEL_MAX_TOKENS": ""}, clear=False),
            patch.object(ai, "request", side_effect=fake_request),
        ):
            self.assertEqual(
                ai.adapter("http://127.0.0.1:1234/v1", "qwen3")("s", "u"),
                "ok",
            )
        self.assertEqual(captured["body"]["max_tokens"], 8192)
        self.assertEqual(
            captured["body"]["chat_template_kwargs"], {"enable_thinking": False}
        )
        self.assertNotIn("thinking", captured["body"])

    def test_adapter_reports_length_filter_and_reasoning_only(self):
        def invoke(response):
            with (
                patch.dict(os.environ, {"ATLAS_MODEL_MAX_TOKENS": "8192"}, clear=False),
                patch.object(ai, "request", return_value=response),
            ):
                return ai.adapter("https://api.deepseek.com", "deepseek-flash")(
                    "s", "u"
                )

        with self.assertRaisesRegex(ValueError, "ATLAS_MODEL_MAX_TOKENS"):
            invoke(
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": "partial"},
                        }
                    ]
                }
            )
        with self.assertRaisesRegex(ValueError, "内容策略"):
            invoke(
                {
                    "choices": [
                        {
                            "finish_reason": "content_filter",
                            "message": {"content": ""},
                        }
                    ]
                }
            )
        with self.assertRaisesRegex(ValueError, "只收到推理内容"):
            invoke(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": "",
                                "reasoning_content": "hidden reasoning",
                            },
                        }
                    ]
                }
            )
        with patch.dict(os.environ, {"ATLAS_MODEL_MAX_TOKENS": "invalid"}, clear=False):
            with self.assertRaisesRegex(ValueError, "整数"):
                ai.adapter("https://api.deepseek.com", "deepseek-flash")

    def test_error_detail_redacts_secret(self):
        events = []

        def https_factory(*args, **kwargs):
            return FakeConnection(
                events,
                FakeResponse(
                    400,
                    {"error": {"message": "bad sk-abcdefghijklmnop"}},
                ),
            )

        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}, clear=False),
            patch.object(ai.http.client, "HTTPSConnection", side_effect=https_factory),
        ):
            with self.assertRaises(ValueError) as error:
                ai.request("https://api.deepseek.com", "models")
        self.assertIn("HTTP 400", str(error.exception))
        self.assertNotIn("abcdefghijklmnop", str(error.exception))


class ParseTests(unittest.TestCase):
    def test_fenced_json_and_bom(self):
        self.assertEqual(
            task_agent.parse('\ufeff```json\n{"tool":"finish","message":"ok"}\n```'),
            {"tool": "finish", "message": "ok"},
        )
        self.assertEqual(
            task_agent.parse('```JSON\n{"tool":"ask","message":"补充"}\n```'),
            {"tool": "ask", "message": "补充"},
        )
        with self.assertRaises(task_agent.MoveHold):
            task_agent.parse('{"tool":"finish","tool":"ask"}')


class HarnessReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir()
        self.dst.mkdir()
        for obj, name, value in [
            (archive, "STORE", self.base / "store"),
            (task_agent, "SEAL", self.base / "key"),
        ]:
            patcher = patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_actions(self, *actions, goal="测试", allow=True, readable=True, budget=16):
        steps = iter([*actions, {"tool": "finish", "message": "完成"}])

        def respond(system, user):
            if "独立核查" in system:
                return "请依据回执继续处理。"
            return json.dumps(next(steps), ensure_ascii=False)

        return harness.execute(
            self.src,
            self.dst,
            goal,
            allow,
            respond,
            readable=readable,
            budget=budget,
        )

    def failed_receipts(self, result):
        return [receipt for receipt in result["receipts"] if not receipt["ok"]]

    def test_multipage_reading_requires_complete_chain(self):
        path = self.src / "multi.md"
        original = "page line\n" * 500
        self.assertEqual(len(original.encode("utf-8")), 5000)
        path.write_text(original, encoding="utf-8")
        partial = self.run_actions(
            {"tool": "search", "query": "multi.md"},
            {"tool": "read", "id": 1},
            {"tool": "read", "id": 1, "offset": 2200},
            {"tool": "edit", "id": 1, "content": "不应写入"},
        )
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(
            self.failed_receipts(partial)[-1]["error"], "仅限先完整读过的短文稿"
        )
        self.assertEqual(path.read_text(encoding="utf-8"), original)

        full = self.run_actions(
            {"tool": "search", "query": "multi.md"},
            {"tool": "read", "id": 1},
            {"tool": "read", "id": 1, "offset": 2200},
            {"tool": "read", "id": 1, "offset": 4400},
            {"tool": "edit", "id": 1, "content": "complete edit\n"},
        )
        self.assertEqual(full["status"], "finished", full)
        self.assertEqual(path.read_text(encoding="utf-8"), "complete edit\n")

    def test_hidden_marker_across_page_boundary_blocks_edit(self):
        path = self.src / "hidden.md"
        raw = "word " * 879 + "abc" + "sk-" + "a" * 20
        path.write_bytes(raw.encode("ascii"))
        result = self.run_actions(
            {"tool": "search", "query": "hidden.md"},
            {"tool": "read", "id": 1},
            {"tool": "read", "id": 1, "offset": 2200},
            {"tool": "read", "id": 1, "offset": 4400},
            {"tool": "edit", "id": 1, "content": "不应写入"},
        )
        self.assertEqual(result["status"], "partial")
        reads = [
            receipt
            for receipt in result["receipts"]
            if receipt["tool"] == "read" and receipt["ok"]
        ]
        self.assertEqual([receipt["offset"] for receipt in reads], [0, 2200, 4400])
        self.assertTrue(reads[1]["excerpt"].endswith("[已"))
        self.assertTrue(reads[2]["excerpt"].startswith("隐藏]"))
        self.assertNotIn("[已隐藏]", reads[1]["excerpt"])
        self.assertNotIn("[已隐藏]", reads[2]["excerpt"])
        self.assertEqual(
            self.failed_receipts(result)[-1]["error"], "仅限先完整读过的短文稿"
        )
        self.assertEqual(path.read_bytes(), raw.encode("ascii"))

    def test_empty_text_can_be_read_and_edited(self):
        path = self.src / "empty.md"
        path.write_bytes(b"")
        result = self.run_actions(
            {"tool": "search", "query": "empty.md"},
            {"tool": "read", "id": 1},
            {"tool": "edit", "id": 1, "content": "已填写\n"},
        )
        self.assertEqual(result["status"], "finished", result)
        read = next(
            receipt for receipt in result["receipts"] if receipt["tool"] == "read"
        )
        self.assertEqual(read["excerpt"], "")
        self.assertIsNone(read["next"])
        self.assertEqual(path.read_text(encoding="utf-8"), "已填写\n")

    def test_encoding_newlines_and_invalid_bytes(self):
        bom = self.src / "bom.md"
        bom.write_bytes(b"\xef\xbb\xbfold\r\nline\r\n")
        result = self.run_actions(
            {"tool": "search", "query": "bom.md"},
            {"tool": "read", "id": 1},
            {"tool": "edit", "id": 1, "content": "第一行\n第二行\n"},
        )
        self.assertEqual(result["status"], "finished", result)
        self.assertEqual(
            bom.read_bytes(),
            b"\xef\xbb\xbf" + "第一行\r\n第二行\r\n".encode("utf-8"),
        )

        gbk = self.src / "gbk.txt"
        gbk.write_bytes("旧内容\r\n".encode("gb18030"))
        result = self.run_actions(
            {"tool": "search", "query": "gbk.txt"},
            {"tool": "read", "id": 1},
            {"tool": "edit", "id": 1, "content": "新内容\n"},
        )
        self.assertEqual(result["status"], "finished", result)
        self.assertEqual(gbk.read_bytes(), "新内容\r\n".encode("gb18030"))

        invalid = self.src / "invalid.txt"
        invalid.write_bytes(b"\xff\xff")
        result = self.run_actions(
            {"tool": "search", "query": "invalid.txt"},
            {"tool": "read", "id": 1},
            {"tool": "edit", "id": 1, "content": "不应写入"},
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(self.failed_receipts(result)[-1]["error"], "无法识别文稿编码")
        self.assertEqual(invalid.read_bytes(), b"\xff\xff")

    def test_failed_write_does_not_hide_previous_undo(self):
        original = self.src / "a.md"
        original.write_text("initial", encoding="utf-8")
        first = self.run_actions(
            {"tool": "search", "query": "a.md"},
            {"tool": "rename", "id": 1, "name": "b.md"},
        )
        self.assertEqual(first["status"], "finished", first)
        renamed = self.src / "b.md"
        rename_record = task_history.latest()
        self.assertIsNotNone(rename_record)

        original_rename = Path.rename

        def fail_vault_rename(self, target):
            if self.parent.name == ".atlas-recovery":
                raise OSError("simulated disk failure")
            return original_rename(self, target)

        with patch.object(Path, "rename", fail_vault_rename):
            second = self.run_actions(
                {"tool": "search", "query": "b.md"},
                {"tool": "write", "name": "new.md", "content": "should fail"},
            )
        self.assertEqual(second["status"], "partial", second)
        self.assertEqual(self.failed_receipts(second)[-1]["error"], "OSError")
        self.assertFalse((self.src / "new.md").exists())
        self.assertEqual(task_history.latest(), rename_record)
        history = self.base / "store" / "physical-history"
        self.assertEqual(len(list(history.glob("*.aborted"))), 1)

        task_history.resolve(rename_record)
        self.assertTrue(original.exists())
        self.assertFalse(renamed.exists())
        self.assertEqual(original.read_text(encoding="utf-8"), "initial")
        self.assertIsNone(task_history.latest())

    def test_collision_retry_restores_retried_status(self):
        source = self.src / "a.md"
        occupied = self.src / "c.md"
        source.write_text("initial", encoding="utf-8")
        occupied.write_text("occupied", encoding="utf-8")
        result = self.run_actions(
            {"tool": "search", "query": "a.md"},
            {"tool": "rename", "id": 1, "name": "c.md"},
            {"tool": "rename", "id": 1, "name": "b.md"},
        )
        self.assertEqual(result["status"], "retried", result)
        failed = self.failed_receipts(result)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["collision_id"], 1)
        self.assertIsInstance(failed[0].get("retried_at"), int)
        self.assertFalse(source.exists())
        self.assertEqual(occupied.read_text(encoding="utf-8"), "occupied")
        self.assertEqual((self.src / "b.md").read_text(encoding="utf-8"), "initial")

    def test_corrupt_zip_is_controlled_failure(self):
        bad = self.src / "bad.zip"
        bad.write_bytes(b"not a zip")
        result = self.run_actions(
            {"tool": "search", "query": "bad.zip"},
            {"tool": "pack", "ids": [1]},
        )
        self.assertEqual(result["status"], "partial", result)
        pack = [receipt for receipt in result["receipts"] if receipt["tool"] == "pack"]
        self.assertEqual(len(pack), 1)
        self.assertFalse(pack[0]["ok"])
        self.assertEqual(pack[0]["error"], "文件损坏或无法解析")
        self.assertEqual(list(self.dst.iterdir()), [])


class ModelUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = main.QApplication.instance() or main.app()

    def test_cloud_confirmation_only_for_deepseek(self):
        temp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        with patch.object(Workspace, "load", return_value=None):
            window = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
        self.addCleanup(window.close)

        window.url.setText("https://api.deepseek.com")
        with patch.object(
            main.QMessageBox, "question", return_value=main.QMessageBox.No
        ) as question:
            self.assertFalse(window.confirm_model_send("测试数据"))
        args = question.call_args.args
        self.assertEqual(args[1], "DeepSeek 云端 API")
        self.assertIn("测试数据", args[2])
        self.assertIn("DeepSeek", args[2])

        window.url.setText("http://127.0.0.1:1234/v1")
        with patch.object(
            main.QMessageBox,
            "question",
            side_effect=AssertionError("本机接口不应弹确认"),
        ):
            self.assertTrue(window.confirm_model_send("测试数据"))


if __name__ == "__main__":
    unittest.main()
