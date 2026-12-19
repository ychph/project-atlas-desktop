import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

import assistant_flow as ai
import harness
import model_profiles as mp

URL, MODEL = mp.PRESETS["OpenRouter"]


class TestModels(unittest.TestCase):
    def test_router(self):
        with patch.object(ai.http.client, "HTTPSConnection") as conn:
            c = conn.return_value
            r = c.getresponse.return_value
            r.status = 200
            r.read.return_value = b'{"choices":[{"message":{"content":"OK"}}]}'
            self.assertEqual(
                ai.adapter(URL, MODEL, key="demo", tokens=456, temperature=0.6)(
                    "sys", "hello"
                ),
                "OK",
            )
            method, path, raw, headers = c.request.call_args.args
            self.assertEqual(
                (method, path, headers["Authorization"]),
                ("POST", "/api/v1/chat/completions", "Bearer demo"),
            )
            body = json.loads(raw)
            self.assertEqual(
                (body["max_tokens"], body["temperature"], body["model"]),
                (456, 0.6, MODEL),
            )
            self.assertFalse({"chat_template_kwargs", "thinking"} & body.keys())

    def test_key_isolation(self):
        with (
            patch.dict(
                os.environ,
                {"ATLAS_MODEL_KEY": "legacy", "OPENROUTER_API_KEY": "other"},
                clear=True,
            ),
            patch.object(ai.http.client, "HTTPConnection") as conn,
        ):
            r = conn.return_value.getresponse.return_value
            r.status = 200
            r.read.return_value = b"{}"
            ai.request("http://localhost:9000/v1", "models")
            self.assertNotIn(
                "Authorization", conn.return_value.request.call_args.args[3]
            )
            with self.assertRaises(ValueError):
                ai.request(URL, "models", key="")
            with self.assertRaises(ValueError):
                ai.endpoint("https://openrouter.ai.example.com/api/v1")

    def test_local_key_is_never_used_for_cloud_providers(self):
        with (
            patch.dict(os.environ, {"ATLAS_MODEL_KEY": "local-only"}, clear=True),
            patch.object(ai.http.client, "HTTPSConnection") as connection,
        ):
            for provider in ("OpenRouter", "DeepSeek", "智谱 GLM"):
                with self.subTest(provider=provider), self.assertRaises(ValueError):
                    ai.models(mp.PRESETS[provider][0])
            connection.assert_not_called()

    def test_review_and_long_answer(self):
        msg = "文" * 20000
        reviewer = Mock(return_value="retry")
        invoke = Mock(
            side_effect=["invalid", json.dumps({"tool": "answer", "message": msg})]
        )
        result = harness.execute("", "", "hello", False, invoke, reviewer=reviewer)
        self.assertEqual(result["message"], msg)
        reviewer.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows credential manager")
    def test_profile_ui(self):
        self.app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as d:
            w = QWidget()
            path = str(Path(d) / "prefs.ini")
            w.preferences = QSettings(path, QSettings.IniFormat)
            m = mp.Manager(w, "通用任务")
            token = uuid.uuid4().hex
            m.name.setText("router")
            m.secret.setText(token)
            next(
                b for b in m.findChildren(QPushButton) if b.text() == "保存并设为默认"
            ).click()
            self.assertIn("router", m.profiles, m.info.text())
            p = m.profiles["router"]
            try:
                self.assertEqual(mp.key_for(p), token)
                self.assertFalse(m.secret.text())
                with self.assertRaises(ValueError):
                    mp.key_for(dict(p, url="https://api.deepseek.com"))
                m.pick.setCurrentIndex(0)
                m.provider.setCurrentText("本机兼容接口")
                m.name.setText("local")
                m.model.setEditText("qwen")
                m.save()
                self.assertIn("local", m.profiles, m.info.text())
                m.selectors["通用任务"].setCurrentText("local")
                m.selectors["项目概览"].setCurrentText("local")
                m.selectors["失败复核"].setCurrentText("router")
                m.apply()
                settings = QSettings(path, QSettings.IniFormat)
                self.assertNotIn(token, settings.value("model_profiles_v1"))
                for t in mp.TASKS:
                    self.assertEqual(
                        mp.resolve(settings, t, "", "")["model"],
                        "qwen" if t in ("通用任务", "项目概览") else MODEL,
                    )
            finally:
                mp.credential(p, "delete")
            w.close()
