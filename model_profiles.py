"""Per-user profile metadata. Generic credentials are bound to an exact provider endpoint."""

import ctypes as ct
import hashlib
import json
import uuid
import os
from pathlib import Path
from ctypes import wintypes as wt

from PySide6.QtCore import QThread, Signal, QSettings
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import assistant_flow as ai

NAMESPACE = "ProjectAtlas"
PRESETS = {
    "OpenRouter": ("https://openrouter.ai/api/v1", "qwen/qwen3.5-35b-a3b"),
    "智谱 GLM": ("https://open.bigmodel.cn/api/paas/v4", "glm-5.3-flash"),
    "DeepSeek": ("https://api.deepseek.com", "deepseek-flash"),
    "本机兼容接口": ("http://127.0.0.1:1234/v1", ""),
}
TASKS = ["通用任务", "旧版本归集", "批量整理", "回收站", "失败复核", *ai.SKILLS]


class Credential(ct.Structure):
    _fields_ = [
        ("Flags", wt.DWORD),
        ("Type", wt.DWORD),
        ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR),
        ("LastWritten", wt.FILETIME),
        ("CredentialBlobSize", wt.DWORD),
        ("CredentialBlob", ct.c_void_p),
        ("Persist", wt.DWORD),
        ("AttributeCount", wt.DWORD),
        ("Attributes", ct.c_void_p),
        ("TargetAlias", wt.LPWSTR),
        ("UserName", wt.LPWSTR),
    ]


def credential(profile, action="read", value=""):
    ident = uuid.UUID(profile["id"]).hex
    target = (
        NAMESPACE
        + "/models/"
        + ident
        + "/"
        + hashlib.sha256(str(ai.endpoint(profile["url"])).encode()).hexdigest()
    )
    api = ct.WinDLL("Advapi32", use_last_error=True)
    if action == "write":
        raw = value.encode("utf8")
        if (
            not 1 <= len(raw) <= 2560
            or not value.isascii()
            or not value.isprintable()
            or " " in value
        ):
            raise ValueError("密钥长度或字符不合法")
        blob = ct.create_string_buffer(raw)
        c = Credential(
            Type=1,
            TargetName=target,
            UserName=NAMESPACE,
            Persist=2,
            CredentialBlobSize=len(raw),
            CredentialBlob=ct.addressof(blob),
        )
        if api.CredWriteW(ct.byref(c), 0):
            return
    elif action == "delete":
        if api.CredDeleteW(ct.c_wchar_p(target), 1, 0) or ct.get_last_error() == 1168:
            return
    else:
        ptr = ct.POINTER(Credential)()
        if api.CredReadW(ct.c_wchar_p(target), 1, 0, ct.byref(ptr)):
            try:
                return ct.string_at(
                    ptr.contents.CredentialBlob, ptr.contents.CredentialBlobSize
                ).decode("utf8")
            finally:
                api.CredFree(ptr)
    raise ValueError(
        "Windows 凭据管理器操作失败，请重新输入密钥。错误码 " + str(ct.get_last_error())
    )


PROFILE_FILE = Path(__file__).resolve().parent / "config" / "models.json"


def desktop(settings):
    return (
        settings.organizationName() == "ProjectAtlas"
        and settings.applicationName() == "Layout"
    )


def external_key(p):
    host = ai.endpoint(p["url"])[1]
    variable = {
        ai.ROUTER_HOST: "OPENROUTER_API_KEY",
        ai.GLM_HOST: "GLM_API_KEY",
        ai.DEEPSEEK_HOST: "DEEPSEEK_API_KEY",
    }.get(host)
    if not variable or p.get("external") != variable:
        raise ValueError("外部密钥与服务商不匹配")
    value = os.environ.get(variable)
    if not value and host == ai.ROUTER_HOST:
        profiles, _ = load(QSettings("ProjectAtlas", "Layout"))
        keys = [
            v
            for v in profiles.values()
            if v.get("has_key") and ai.endpoint(v["url"]) == ai.endpoint(p["url"])
        ]
        if len(keys) == 1:
            return credential(keys[0])
        if len(keys) > 1:
            raise ValueError(
                "有多个 OpenRouter 凭据，请为此模型指定密钥或设置 OPENROUTER_API_KEY"
            )
        raise ValueError(
            "请在任一 OpenRouter 预设中保存一次 API Key，或设置 OPENROUTER_API_KEY"
        )
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError("未找到有效的服务商密钥，请在模型管理中填写")
    return value


def load(settings):
    try:
        if desktop(settings) and PROFILE_FILE.exists():
            obj = json.loads(PROFILE_FILE.read_text("utf8"))
            if obj.get("inherit_legacy"):
                prior = json.loads(settings.value("model_profiles_v1", "{}"))
                obj["profiles"].update(prior.get("profiles", {}))
                obj["routes"].update(prior.get("routes", {}))
        else:
            obj = json.loads(settings.value("model_profiles_v1", "{}"))
        profiles = obj.get("profiles", {})
        for name, p in profiles.items():
            ai.endpoint(p["url"])
            uuid.UUID(p["id"])
            if (
                not p["model"]
                or not 1 <= p["tokens"] <= ai.MAX_TOKENS_LIMIT
                or not 0 <= p["temperature"] <= 2
            ):
                raise ValueError()
        routes = obj.get("routes", {})
        if not isinstance(routes, dict) or any(
            n not in profiles for n in routes.values()
        ):
            raise ValueError()
        return profiles, routes
    except (OSError, TypeError, AttributeError, KeyError, ValueError):
        raise ValueError("本机模型配置损坏，请检查设置")


def persist(settings, profiles, routes):
    if desktop(settings) and PROFILE_FILE.exists():
        from PySide6.QtCore import QSaveFile, QIODevice

        out = QSaveFile(str(PROFILE_FILE))
        allowed = {
            "url",
            "model",
            "id",
            "has_key",
            "provider",
            "tokens",
            "temperature",
            "external",
        }
        clean = {
            k: {a: b for a, b in p.items() if a in allowed} for k, p in profiles.items()
        }
        data = json.dumps(
            dict(profiles=clean, routes=routes), ensure_ascii=False, indent=2
        ).encode()
        if (
            not out.open(QIODevice.WriteOnly)
            or out.write(data) != len(data)
            or not out.commit()
        ):
            raise ValueError("模型配置文件保存失败")
        return
    settings.setValue(
        "model_profiles_v1",
        json.dumps(dict(profiles=profiles, routes=routes), ensure_ascii=False),
    )
    settings.sync()
    if settings.status() != settings.Status.NoError:
        raise ValueError("保存模型设置失败")


def resolve(settings, task, url, model):
    profiles, routes = load(settings)
    name = (
        routes.get(task)
        or (routes.get("通用任务") if task == "失败复核" else "")
        or routes.get("默认")
    )
    if not name:
        return dict(url=url, model=model)
    if name not in profiles:
        raise ValueError("任务指定的模型已不存在，请重新分配")
    return profiles[name]


def key_for(p):
    if "id" not in p:
        return None
    if p.get("external") and not p["has_key"]:
        return external_key(p)
    return credential(p) if p["has_key"] else ""


def adapter(p):
    if "id" not in p:
        return ai.adapter(p["url"], p["model"])
    return ai.adapter(
        p["url"],
        p["model"],
        key=key_for(p),
        tokens=p["tokens"],
        temperature=p["temperature"],
    )


class Fetch(QThread):
    result = Signal(object)

    def run(self):
        try:
            self.result.emit(ai.models(self.url, key=self.secret))
        except Exception as exc:
            self.result.emit(str(exc) if isinstance(exc, ValueError) else "读取失败")
        finally:
            self.secret = ""


class Manager(QDialog):
    def __init__(self, owner, task):
        super().__init__(owner)
        self.setWindowTitle("模型管理")
        self.resize(660, 535)
        self.settings = owner.preferences
        self.profiles, self.routes = load(self.settings)
        self.task = task
        self.worker = None
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        editor = QWidget()
        self.tabs.addTab(editor, "模型配置")
        form = QFormLayout(editor)
        self.pick = QComboBox()
        self.provider = QComboBox()
        self.provider.addItems(PRESETS)
        self.name = QLineEdit()
        self.name.setPlaceholderText("例如 Qwen 35B")
        self.url = QLineEdit()
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.secret = QLineEdit()
        self.secret.setEchoMode(QLineEdit.Password)
        self.tokens = QSpinBox()
        self.tokens.setRange(1, ai.MAX_TOKENS_LIMIT)
        self.temp = QDoubleSpinBox()
        self.temp.setRange(0, 2)
        self.temp.setSingleStep(0.1)
        for title, w in [
            ("已保存", self.pick),
            ("服务商", self.provider),
            ("配置名", self.name),
            ("API 地址", self.url),
            ("模型 ID", self.model),
            ("API Key", self.secret),
            ("最大输出 tokens", self.tokens),
            ("Temperature", self.temp),
        ]:
            form.addRow(title, w)
        self.info = QLabel("密钥仅保存在当前用户的 Windows 凭据管理器。")
        self.info.setWordWrap(True)
        form.addRow(self.info)
        controls = QHBoxLayout()
        for text, fn in [
            ("测试并读取模型", self.fetch),
            ("删除配置", self.remove),
            ("保存配置", self.save),
            ("保存并设为默认", lambda: self.save(True)),
        ]:
            b = QPushButton(text)
            b.clicked.connect(lambda _, f=fn: f())
            controls.addWidget(b)
        form.addRow(controls)
        routes = QWidget()
        self.tabs.addTab(routes, "按任务分配")
        layout2 = QFormLayout(routes)
        self.selectors = {}
        for t in ["默认"] + TASKS:
            c = QComboBox()
            self.selectors[t] = c
            layout2.addRow(t, c)
        layout2.addRow(QLabel("专用配置优先。失败复核可沿用通用任务模型。"))
        apply = QPushButton("保存任务分配")
        apply.clicked.connect(self.apply)
        layout2.addRow(apply)
        self.pick.currentIndexChanged.connect(self.fill)
        self.provider.currentTextChanged.connect(self.preset)
        self.refresh(self.routes.get(task) or self.routes.get("默认", ""))
        close = QPushButton("完成")
        close.clicked.connect(self.accept)
        layout.addWidget(close)
        self.close_btn = close

    def refresh(self, name):
        self.pick.blockSignals(True)
        self.pick.clear()
        self.pick.addItem("＋ 新建配置", "")
        for k in self.profiles:
            self.pick.addItem(k, k)
        self.pick.setCurrentIndex(max(0, self.pick.findData(name)))
        self.pick.blockSignals(False)
        self.fill()
        for t, c in self.selectors.items():
            c.clear()
            c.addItem(
                "使用分析助手手填值"
                if t == "默认"
                else "跟随通用任务"
                if t == "失败复核"
                else "跟随默认",
                "",
            )
            for k in self.profiles:
                c.addItem(k, k)
            c.setCurrentIndex(max(0, c.findData(self.routes.get(t, ""))))

    def fill(self, *_):
        name = self.pick.currentData()
        self.name.setText(name)
        self.name.setReadOnly(bool(name))
        p = self.profiles.get(name, {})
        self.provider.setCurrentText(p.get("provider", "OpenRouter"))
        self.preset()
        self.secret.setPlaceholderText(
            "已保存，留空沿用；更换地址请新建配置"
            if p.get("has_key")
            else "留空共用唯一的 OpenRouter 密钥或环境变量"
            if p.get("external") == "OPENROUTER_API_KEY"
            else "留空沿用服务商环境变量"
            if p.get("external")
            else self.secret.placeholderText()
        )
        if p:
            self.url.setText(p["url"])
            self.model.setEditText(p["model"])
        self.tokens.setValue(p.get("tokens", 8192))
        self.temp.setValue(p.get("temperature", 0.1))

    def preset(self, *_):
        url, model = PRESETS[self.provider.currentText()]
        self.url.setText(url)
        self.model.clear()
        self.model.setEditText(model)
        self.secret.clear()
        self.secret.setPlaceholderText(
            "本机可留空" if url.startswith("http:") else "填写当前服务商的 API Key"
        )

    def fields(self):
        name = self.name.text().strip()
        if not name or len(name) > 64 or name.startswith("sk-"):
            raise ValueError("请填写有效的配置名")
        if not self.pick.currentData() and name in self.profiles:
            raise ValueError("配置名已存在，请选中它再编辑")
        old = self.profiles.get(name, {})
        url = self.url.text().strip().rstrip("/")
        provider = self.provider.currentText()
        ep = ai.endpoint(url)
        expected = ai.endpoint(PRESETS[provider][0])
        if ep[0] != expected[0] or (ep[0] == "https" and ep[1] != expected[1]):
            raise ValueError("服务商与地址不匹配")
        if old and ep != ai.endpoint(old["url"]):
            raise ValueError("变更接口请新建配置，避免沿用原密钥")
        secret = self.secret.text().strip()
        if secret and ep[2] == 18038:
            raise ValueError("此转发端口不接收密钥")
        if (
            not secret
            and not old.get("has_key")
            and not old.get("external")
            and ep[0] == "https"
        ):
            raise ValueError("请填写此服务商的 API Key")
        p = dict(
            id=old.get("id", uuid.uuid4().hex),
            provider=provider,
            url=url,
            model=self.model.currentText().strip(),
            temperature=self.temp.value(),
            tokens=self.tokens.value(),
            has_key=bool(secret or old.get("has_key")),
        )
        if not secret and old.get("external"):
            p["external"] = old["external"]
        if any(x.startswith("sk-") for x in [name, p["model"]]):
            raise ValueError("密钥只能填在 API Key 一栏")
        return name, p, secret

    def save(self, default=False):
        try:
            name, p, key = self.fields()
            if not p["model"]:
                raise ValueError("请填写模型 ID")
            if key:
                credential(p, "write", key)
            if p["has_key"]:
                credential(p)
            current = dict(self.profiles)
            current[name] = p
            routes = dict(self.routes)
            if default:
                routes["默认"] = name
            persist(self.settings, current, routes)
            self.profiles, self.routes = current, routes
            self.refresh(name)
            self.info.setText("已保存。可在「按任务分配」选择专用模型。")
        except ValueError as exc:
            self.info.setText(str(exc))

    def apply(self):
        self.routes = {
            t: c.currentData() for t, c in self.selectors.items() if c.currentData()
        }
        try:
            persist(self.settings, self.profiles, self.routes)
        except ValueError as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.accept()

    def remove(self):
        name = self.pick.currentData()
        if (
            not name
            or QMessageBox.question(
                self,
                "删除模型配置",
                "同时清除该凭据并让关联任务恢复默认？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        p = self.profiles[name]
        try:
            if p["has_key"]:
                credential(p, "delete")
        except ValueError as exc:
            self.info.setText(str(exc))
            return
        del self.profiles[name]
        self.routes = {t: n for t, n in self.routes.items() if n != name}
        try:
            persist(self.settings, self.profiles, self.routes)
        except ValueError as exc:
            self.info.setText(str(exc))
            return
        self.refresh("")
        self.info.setText("已删除配置")

    def fetch(self):
        try:
            _, p, secret = self.fields()
            w = Fetch(self)
            w.url = p["url"]
            w.secret = secret or key_for(p)
        except ValueError as exc:
            self.info.setText(str(exc))
            return
        self.worker = w
        self.tabs.setEnabled(False)
        self.close_btn.setEnabled(False)
        self.info.setText("正在读取模型列表…")

        def ready(result):
            if isinstance(result, str):
                self.info.setText(result)
                return
            current = self.model.currentText()
            self.model.clear()
            self.model.addItems(result)
            if current:
                self.model.setEditText(current)
            self.info.setText(
                f"接口返回 {len(result)} 个模型。列表可读不代表已有推理额度。"
            )

        w.result.connect(ready)
        w.finished.connect(
            lambda: (self.tabs.setEnabled(True), self.close_btn.setEnabled(True))
        )
        w.start()

    def reject(self):
        if not self.worker or not self.worker.isRunning():
            super().reject()
