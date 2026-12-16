"""代理池、防风控熔断、环境自检与导出中心的离线单元测试。"""
from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402


def _fake_jwt(claims: dict) -> str:
    def enc(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{enc({'alg': 'none', 'typ': 'JWT'})}.{enc(claims)}.sig"


def _sample_token(email="user@example.com", account_id="acct-1"):
    claims = {
        "email": email,
        "exp": 1893456000,
        "sub": "user-1",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": "user-1",
            "organization_id": "org-1",
            "chatgpt_plan_type": "plus",
        },
    }
    return {
        "type": "codex",
        "id_token": _fake_jwt(claims),
        "access_token": _fake_jwt(claims),
        "refresh_token": "rt_test_token",
        "account_id": account_id,
        "last_refresh": "2026-12-16T00:00:00Z",
        "email": email,
        "_email": email,
        "_password": "Pw-Test-1",
        "_totp": "JBSWY3DPEHPK3PXP",
    }


class ProxyPoolTests(unittest.TestCase):
    def setUp(self):
        app.CFG = {"proxy": "auto", "proxy_pool": ""}
        app._proxy_state.update(at=0.0, url="", source="")
        app._proxy_pool_cursor["i"] = 0

    def test_normalize_host_port_user_pass(self):
        self.assertEqual(app._normalize_proxy_url("1.2.3.4:8000:u:p"), "http://u:p@1.2.3.4:8000")
        self.assertEqual(app._normalize_proxy_url("socks5://1.2.3.4:1080"), "socks5h://1.2.3.4:1080")

    def test_parse_proxy_pool(self):
        pool = app.parse_proxy_pool("127.0.0.1:7890\n# 注释\n\nsocks5://u:p@1.2.3.4:1080;direct\nauto\nhost:8000:user:pass")
        self.assertEqual(pool, [
            "http://127.0.0.1:7890",
            "socks5h://u:p@1.2.3.4:1080",
            "http://user:pass@host:8000",
        ])
        self.assertEqual(app.parse_proxy_pool(["1.1.1.1:8080", " "]), ["http://1.1.1.1:8080"])

    def test_pool_round_robin(self):
        app.CFG = {"proxy": "auto", "proxy_pool": "127.0.0.1:7890\n127.0.0.1:7891"}
        picks = [app.pick_pool_proxy() for _ in range(4)]
        self.assertEqual(picks, [
            "http://127.0.0.1:7890", "http://127.0.0.1:7891",
            "http://127.0.0.1:7890", "http://127.0.0.1:7891",
        ])

    def test_empty_pool_returns_none(self):
        app.CFG = {"proxy": "auto", "proxy_pool": ""}
        self.assertIsNone(app.pick_pool_proxy())

    def test_task_proxy_for_precedence(self):
        app.CFG = {"proxy": "auto", "proxy_pool": "127.0.0.1:7890\n127.0.0.1:7891"}
        self.assertEqual(app.task_proxy_for({"proxy": "socks5://9.9.9.9:1080"}), "socks5h://9.9.9.9:1080")
        self.assertEqual(app.task_proxy_for({"proxy": "direct"}), "")
        self.assertEqual(app.task_proxy_for({}), "http://127.0.0.1:7890")
        self.assertEqual(app.task_proxy_for({"proxy": "auto"}), "http://127.0.0.1:7891")
        # None 表示运行时动态走 current_proxy()
        task = {"_proxy": None}
        with mock_patch_current_proxy("http://dynamic:1"):
            self.assertEqual(app.task_proxy(task), "http://dynamic:1")
        self.assertEqual(app.task_proxy({"_proxy": ""}), "")

    def test_mask_proxy_url(self):
        self.assertEqual(app._mask_proxy_url("http://user:pass@1.2.3.4:8000"), "http://user:***@1.2.3.4:8000")
        self.assertEqual(app._mask_proxy_url("socks5h://1.2.3.4:1080"), "socks5h://1.2.3.4:1080")


class mock_patch_current_proxy:
    """临时替换 app.current_proxy 的轻量上下文管理器。"""

    def __init__(self, value):
        self.value = value
        self.old = None

    def __enter__(self):
        self.old = app.current_proxy
        app.current_proxy = lambda force=False: self.value  # type: ignore
        return self

    def __exit__(self, *exc):
        app.current_proxy = self.old  # type: ignore
        return False


class RiskGuardTests(unittest.TestCase):
    def test_is_risk_message(self):
        self.assertTrue(app.is_risk_message("HTTP 429 Too Many Requests"))
        self.assertTrue(app.is_risk_message("Cloudflare challenge page detected"))
        self.assertTrue(app.is_risk_message("触发上游风控，请稍后重试"))
        self.assertTrue(app.is_risk_message("error: 403 Forbidden"))
        self.assertFalse(app.is_risk_message("invalid_username_or_password"))
        self.assertFalse(app.is_risk_message("验证码错误或已过期"))
        self.assertFalse(app.is_risk_message("token=abc429xyz"))

    def test_breaker_consecutive_reset(self):
        b = app.RiskBreaker()
        open1, c1 = b.record_risk("429", 2)
        self.assertFalse(open1)
        self.assertEqual(c1, 1)
        b.success()
        open2, _ = b.record_risk("429", 2)
        self.assertFalse(open2)
        open3, c3 = b.record_risk("cloudflare", 2)
        self.assertTrue(open3)
        self.assertEqual(c3, 2)
        self.assertTrue(b.open)

    def test_mark_circuit_remaining_and_apply(self):
        app.CFG = {"circuit_breaker_limit": 2}
        lock = threading.Lock()

        def make_task(tid, status):
            return {"id": tid, "status": status, "step": "等待中", "message": "", "created": 0, "started": None, "finished": None}

        tasks = {
            "a": make_task("a", "failed"),
            "b": make_task("b", "queued"),
            "c": make_task("c", "queued"),
            "d": make_task("d", "success"),
        }
        manager = SimpleNamespace(tasks=tasks, order=["a", "b", "c", "d"], lock=lock, breaker=app.RiskBreaker())
        tasks["a"]["message"] = "触发风控"
        app.apply_risk_result(manager, tasks["a"], "HTTP 429 Too Many Requests")
        self.assertEqual(manager.breaker.consec, 1)
        open_now, _ = manager.breaker.record_risk("cloudflare", app.circuit_limit())
        self.assertTrue(open_now)
        skipped = app.mark_circuit_remaining(manager, tasks["a"], "cloudflare")
        self.assertEqual(skipped, 2)
        self.assertEqual(tasks["b"]["status"], "failed")
        self.assertEqual(tasks["b"]["raw_code"], "CIRCUIT_OPEN")
        self.assertEqual(tasks["c"]["step"], "防风控熔断")
        self.assertEqual(tasks["d"]["status"], "success")

    def test_begin_task_aborts_when_breaker_open(self):
        app.CFG = {"delay_min_seconds": 0, "delay_max_seconds": 0, "circuit_breaker_limit": 1}
        task = {"id": "x", "status": "queued", "step": "", "message": "", "created": 0, "started": None, "finished": None}
        breaker = app.RiskBreaker()
        breaker.record_risk("429", 1)
        manager = SimpleNamespace(tasks={"x": task}, order=["x"], lock=threading.Lock(), breaker=breaker)
        self.assertTrue(app.begin_task_or_abort(manager, task))
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["raw_code"], "CIRCUIT_OPEN")

    def test_pacing_disabled_when_zero(self):
        app.CFG = {"delay_min_seconds": 0, "delay_max_seconds": 0}
        task = {"id": "x", "_seq": 1, "status": "running"}
        manager = SimpleNamespace(tasks={"x": task}, order=["x"], lock=threading.Lock(), breaker=app.RiskBreaker())
        self.assertFalse(app.begin_task_or_abort(manager, task))


class SettingsTests(unittest.TestCase):
    def test_apply_settings_clamps_and_persists(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps({"proxy": "auto", "port": 8000}), encoding="utf-8")
            app.CFG = {"proxy": "auto", "_config_path": str(cfg_path)}
            updates, saved = app.apply_settings({
                "proxy": "socks5://127.0.0.1:7897",
                "proxy_pool": "127.0.0.1:7890\n127.0.0.1:7891",
                "delay_min_seconds": 10,
                "delay_max_seconds": 2,
                "circuit_breaker_limit": 99,
            })
            self.assertTrue(saved)
            self.assertEqual(updates["proxy"], "socks5h://127.0.0.1:7897")
            self.assertEqual(updates["delay_min_seconds"], 10)
            self.assertEqual(updates["delay_max_seconds"], 10)  # max 提升到不小于 min
            self.assertEqual(updates["circuit_breaker_limit"], 20)
            saved_data = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_data["proxy"], "socks5h://127.0.0.1:7897")
            self.assertEqual(saved_data["port"], 8000)  # 保留其它字段

    def test_apply_settings_direct_and_auto(self):
        app.CFG = {"proxy": "auto"}
        updates, saved = app.apply_settings({"proxy": "direct"}, persist=False)
        self.assertEqual(updates["proxy"], "direct")
        self.assertFalse(saved)
        updates, _ = app.apply_settings({"proxy": ""}, persist=False)
        self.assertEqual(updates["proxy"], "auto")


class ExportCenterTests(unittest.TestCase):
    def setUp(self):
        self.tokens = [_sample_token()]
        self.tokens2 = [_sample_token("a@example.com", "acct-a"), _sample_token("b@example.com", "acct-b")]

    def test_cockpit_and_cpa_and_sub2api(self):
        out = app.build_export_bundle("cockpit", self.tokens)
        doc = json.loads(out["text"])
        self.assertEqual(doc["type"], "codex")
        self.assertEqual(doc["email"], "user@example.com")
        self.assertEqual(doc["account_structure"], "personal")

        out = app.build_export_bundle("cpa_json", self.tokens2)
        arr = json.loads(out["text"])
        self.assertEqual(len(arr), 2)
        self.assertEqual(arr[0]["type"], "codex")
        self.assertEqual(arr[0]["plan_type"], "plus")
        self.assertEqual(arr[0]["account_id"], "acct-a")
        self.assertEqual(arr[0]["expired"], "2030-01-01T00:00:00Z")

        out = app.build_export_bundle("cpa_jsonl", self.tokens2)
        lines = [l for l in out["text"].splitlines() if l.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["type"], "codex")

        out = app.build_export_bundle("sub2api", self.tokens)
        wrapper = json.loads(out["text"])
        self.assertEqual(wrapper["type"], "sub2api-data")
        self.assertEqual(wrapper["version"], 1)
        self.assertEqual(wrapper["proxies"], [])
        acc = wrapper["accounts"][0]
        self.assertEqual(acc["platform"], "openai")
        self.assertEqual(acc["type"], "oauth")
        self.assertEqual(acc["credentials"]["client_id"], app.SUB2API_CLIENT_ID)
        self.assertEqual(acc["credentials"]["chatgpt_account_id"], "acct-1")
        self.assertEqual(acc["credentials"]["plan_type"], "plus")

    def test_auth_json_single_and_zip(self):
        out = app.build_export_bundle("auth_json", self.tokens)
        doc = json.loads(out["text"])
        self.assertIsNone(doc["OPENAI_API_KEY"])
        self.assertEqual(doc["auth_mode"], "chatgpt")
        self.assertEqual(doc["tokens"]["account_id"], "acct-1")

        out = app.build_export_bundle("auth_json", self.tokens2)
        self.assertIn("base64", out)
        zf = zipfile.ZipFile(io.BytesIO(base64.b64decode(out["base64"])))
        names = sorted(zf.namelist())
        self.assertEqual(names, ["a@example.com.json", "b@example.com.json"])
        first = json.loads(zf.read("a@example.com.json").decode("utf-8"))
        self.assertEqual(first["tokens"]["refresh_token"], "rt_test_token")

    def test_cpa_dir_zip(self):
        out = app.build_export_bundle("cpa_dir", self.tokens2)
        zf = zipfile.ZipFile(io.BytesIO(base64.b64decode(out["base64"])))
        self.assertEqual(len(zf.namelist()), 2)
        entry = json.loads(zf.read(zf.namelist()[0]).decode("utf-8"))
        self.assertEqual(entry["type"], "codex")
        self.assertEqual(entry["expired"], "2030-01-01T00:00:00Z")

    def test_session_pat_tokens(self):
        doc = json.loads(app.build_export_bundle("session_json", self.tokens)["text"])
        self.assertEqual(doc["authProvider"], "openai")
        self.assertEqual(doc["account"]["id"], "acct-1")
        doc = json.loads(app.build_export_bundle("pat_json", self.tokens)["text"])
        self.assertEqual(doc["account_id"], "acct-1")
        self.assertIn("personal_access_token", doc)
        self.assertEqual(app.build_export_bundle("refresh_tokens", self.tokens)["text"].strip(), "rt_test_token")
        self.assertTrue(app.build_export_bundle("access_tokens", self.tokens)["text"].strip().startswith("eyJ"))

    def test_materials_and_task_results(self):
        out = app.build_export_bundle("materials_txt", self.tokens)
        self.assertEqual(out["text"].strip(), "user@example.com----Pw-Test-1----JBSWY3DPEHPK3PXP")
        out = app.build_export_bundle("materials_csv", self.tokens)
        self.assertTrue(out["text"].startswith("\ufeff"))
        self.assertIn("邮箱,密码,2FA密钥,account_id", out["text"])
        out = app.build_export_bundle("rotate_txt", [], rotate_tasks=[
            {"email": "u@example.com", "password": "pw", "new_secret": "NEWSECRET", "status": "success"},
            {"email": "x@example.com", "password": "pw", "new_secret": "", "status": "failed"},
        ])
        self.assertEqual(out["text"].strip(), "u@example.com----pw----NEWSECRET")
        out = app.build_export_bundle("rebind_txt", [], rebind_tasks=[
            {"new_email": "new@example.com", "old_email": "old@example.com", "status": "success"},
        ])
        self.assertEqual(out["text"].strip(), "new@example.com----old@example.com")

    def test_export_errors(self):
        with self.assertRaises(ValueError):
            app.build_export_bundle("unknown", self.tokens)
        with self.assertRaises(ValueError):
            app.build_export_bundle("cockpit", [])
        with self.assertRaises(ValueError):
            app.build_export_bundle("rotate_txt", [], rotate_tasks=[])

    def test_formats_catalog(self):
        keys = {f["key"] for f in app.EXPORT_FORMATS}
        for k in ("cockpit", "auth_json", "sub2api", "cpa_json", "cpa_jsonl", "cpa_dir",
                  "session_json", "pat_json", "refresh_tokens", "access_tokens",
                  "materials_txt", "materials_csv", "rotate_txt", "rebind_txt"):
            self.assertIn(k, keys)


class DoctorTests(unittest.TestCase):
    def test_doctor_report_without_egress(self):
        app.CFG = {
            "proxy": "auto", "_config_path": str(ROOT / "config.example.json"),
            "to_sub2_dir": str(ROOT / "extras" / "toSub2"),
            "rotate_dir": str(ROOT / "extras" / "rotate-2fa"),
            "rebind_script": str(ROOT / "extras" / "toSub2" / "rebind-tosub2.mjs"),
            "proxy_pool": "127.0.0.1:7890\n127.0.0.1:7891",
            "delay_min_seconds": 3, "delay_max_seconds": 8, "circuit_breaker_limit": 2,
        }
        app._proxy_state.update(at=0.0, url="", source="")
        rep = app.build_doctor_report(include_egress=False)
        ids = {c["id"] for c in rep["checks"]}
        for cid in ("python", "curl_cffi", "node", "node_modules", "to_sub2",
                    "protocol_login", "rebind_script", "rotate_script", "logout_script",
                    "config", "proxy"):
            self.assertIn(cid, ids)
        self.assertIn(rep["overall"], ("ok", "warn", "error"))
        self.assertEqual(rep["ok"] + rep["warn"] + rep["error"], len(rep["checks"]))
        proxy_check = next(c for c in rep["checks"] if c["id"] == "proxy")
        self.assertIn("代理池 2 个", proxy_check["detail"])

    def test_node_env_strips_host_preload(self):
        old = {k: app.os.environ.get(k) for k in ("NODE_OPTIONS", "ELECTRON_RUN_AS_NODE")}
        app.os.environ["NODE_OPTIONS"] = "--require=some-host-preload.js"
        app.os.environ["ELECTRON_RUN_AS_NODE"] = "1"
        try:
            env = app._node_env({"EXTRA": "1"})
            self.assertNotIn("NODE_OPTIONS", env)
            self.assertNotIn("ELECTRON_RUN_AS_NODE", env)
            self.assertEqual(env.get("EXTRA"), "1")
            self.assertEqual(env.get("TOSUB2_PYTHON"), app.sys.executable)
            self.assertEqual(env.get("PYTHONUTF8"), "1")
        finally:
            for k, v in old.items():
                if v is None:
                    app.os.environ.pop(k, None)
                else:
                    app.os.environ[k] = v

    def test_node_candidates_prefer_override_then_bundled_runtime(self):
        saved = {k: app.os.environ.get(k) for k in ("NODE_BIN", "TOSUB2_NODE_BIN")}
        app.os.environ["NODE_BIN"] = r"C:\custom\node.exe"
        try:
            cands = app._node_exe_candidates()
            self.assertEqual(cands[0], r"C:\custom\node.exe")
            self.assertIn("runtime", cands[1])
            self.assertTrue(cands[1].endswith("node.exe") or cands[1].endswith("node"))
            # PATH 里的 node（若本机存在）也应出现在候选里
            if app.shutil.which("node"):
                self.assertIn(app.shutil.which("node"), cands)
        finally:
            for k, v in saved.items():
                if v is None:
                    app.os.environ.pop(k, None)
                else:
                    app.os.environ[k] = v
        found = app.find_node()
        if found:
            self.assertTrue(app.os.path.isfile(found))
            self.assertEqual(app.node_exe(), found)
        else:
            self.assertEqual(app.node_exe(), "node")


if __name__ == "__main__":
    unittest.main()
