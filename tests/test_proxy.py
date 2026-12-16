"""代理自动检测逻辑的离线单元测试（不访问网络）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402


class ProxyTests(unittest.TestCase):
    def setUp(self):
        app.CFG = {"proxy": "auto"}
        app._proxy_state.update(at=0.0, url="", source="")

    def test_normalize_proxy_url(self):
        self.assertEqual(app._normalize_proxy_url(""), "")
        self.assertEqual(app._normalize_proxy_url("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(app._normalize_proxy_url("socks5://127.0.0.1:1080"), "socks5h://127.0.0.1:1080")
        self.assertEqual(app._normalize_proxy_url("socks5h://127.0.0.1:7897"), "socks5h://127.0.0.1:7897")
        self.assertEqual(app._normalize_proxy_url("http://127.0.0.1:7897"), "http://127.0.0.1:7897")

    def test_parse_system_proxy(self):
        self.assertEqual(app._parse_system_proxy(""), "")
        self.assertEqual(app._parse_system_proxy("127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(app._parse_system_proxy("http=127.0.0.1:7897;https=127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(app._parse_system_proxy("socks=127.0.0.1:1080"), "socks5h://127.0.0.1:1080")
        self.assertEqual(app._parse_system_proxy("http://127.0.0.1:7890/"), "http://127.0.0.1:7890")
        self.assertEqual(app._parse_system_proxy("socks=;"), "")

    def test_explicit_proxy_overrides_detection(self):
        app.CFG = {"proxy": "socks5://10.0.0.1:1080"}
        with mock.patch.object(app, "detect_proxy", side_effect=AssertionError("should not detect")):
            self.assertEqual(app.resolve_proxy(force=True), ("socks5h://10.0.0.1:1080", "配置文件"))

    def test_direct_values_force_direct(self):
        for value in ("direct", "none", "off", "直连"):
            app.CFG = {"proxy": value}
            url, source = app.resolve_proxy(force=True)
            self.assertEqual(url, "")
            self.assertIn("直连", source)

    def test_auto_detection_order(self):
        app.CFG = {"proxy": "auto"}
        with mock.patch.object(app, "_proxy_from_env", return_value=("http://env:1", "环境变量")), \
             mock.patch.object(app, "_proxy_from_system", return_value=("http://sys:2", "系统代理")), \
             mock.patch.object(app, "_proxy_from_local_ports", return_value=("socks5h://127.0.0.1:7897", "端口")):
            self.assertEqual(app.detect_proxy(force=True), ("http://env:1", "环境变量"))
        with mock.patch.object(app, "_proxy_from_env", return_value=("", "")), \
             mock.patch.object(app, "_proxy_from_system", return_value=("http://sys:2", "系统代理")):
            self.assertEqual(app.resolve_proxy(force=True), ("http://sys:2", "系统代理"))
        with mock.patch.object(app, "_proxy_from_env", return_value=("", "")), \
             mock.patch.object(app, "_proxy_from_system", return_value=("", "")), \
             mock.patch.object(app, "_proxy_from_local_ports", return_value=("socks5h://127.0.0.1:7890", "本机端口 7890")):
            self.assertEqual(app.resolve_proxy(force=True), ("socks5h://127.0.0.1:7890", "本机端口 7890"))
        with mock.patch.object(app, "_proxy_from_env", return_value=("", "")), \
             mock.patch.object(app, "_proxy_from_system", return_value=("", "")), \
             mock.patch.object(app, "_proxy_from_local_ports", return_value=("", "")):
            url, source = app.resolve_proxy(force=True)
            self.assertEqual(url, "")
            self.assertIn("直连", source)

    def test_detection_cache_respects_ttl(self):
        app.CFG = {"proxy": "auto"}
        app._proxy_state.update(at=0.0, url="", source="")
        with mock.patch.object(app, "_proxy_from_env", return_value=("http://cached:1", "环境变量")) as env, \
             mock.patch.object(app, "_proxy_from_system", return_value=("", "")):
            self.assertEqual(app.detect_proxy(), ("http://cached:1", "环境变量"))
            self.assertEqual(app.detect_proxy(), ("http://cached:1", "环境变量"))
            self.assertEqual(env.call_count, 1)
            app.detect_proxy(force=True)
            self.assertEqual(env.call_count, 2)


if __name__ == "__main__":
    unittest.main()
