"""Test a Windows self-extracting EXE without using real account credentials.

The application must support --background, --data-dir and --extract-only.
The embedded portable archive is identified by its SHA256 cache directory.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(command, cwd, *, env=None, timeout=90):
    with tempfile.TemporaryFile(mode="w+b") as errors:
        result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=errors,
                                timeout=timeout, creationflags=NO_WINDOW)
        if result.returncode:
            errors.seek(0)
            details = errors.read().decode("utf-8", errors="replace")
            if details.strip():
                print("Executable diagnostic: " + details[-2000:], flush=True)
    return result.returncode


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def verify(executable, archive, *, timeout=90):
    if os.name != "nt":
        raise RuntimeError("Single EXE smoke verification requires Windows")
    manifest = executable.with_name("SINGLE_EXE_SHA256SUMS.txt").read_text(encoding="utf-8").strip()
    if manifest != digest(executable) + "  " + executable.name:
        raise RuntimeError("Single EXE checksum mismatch")
    # SHGetFolderPath may use the profile independently of environment overrides.
    local_appdata = os.environ["LOCALAPPDATA"]
    cache = Path(local_appdata) / "ChatGPTAccountConsole" / "versions" / digest(archive)
    python = cache / "runtime/python/python.exe"

    def owned_pids():
        probe = subprocess.run([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
            "Where-Object { $_.ExecutablePath -eq $env:SINGLE_EXE_SMOKE_PYTHON } | "
            "ForEach-Object { $_.ProcessId }"], capture_output=True, text=True, timeout=20,
            env={**os.environ, "SINGLE_EXE_SMOKE_PYTHON": str(python)}, creationflags=NO_WINDOW)
        if probe.returncode:
            raise RuntimeError("Cannot inspect isolated embedded runtime processes")
        return {int(line) for line in probe.stdout.split()}

    if owned_pids():
        raise RuntimeError("The test cache is already serving an application; refusing interference")

    def stop_owned():
        for process_id in owned_pids():
            subprocess.run(["taskkill.exe", "/PID", str(process_id), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=20, creationflags=NO_WINDOW)
        if owned_pids():
            raise RuntimeError("Embedded test service process remained alive")

    with tempfile.TemporaryDirectory(prefix="single-exe-smoke-") as temporary:
        root = Path(temporary)
        delivery = root / "仅单个 EXE"
        data = root / "持久 数据"
        delivery.mkdir()
        data.mkdir()
        first = delivery / "运维台 单文件.exe"
        shutil.copyfile(executable, first)
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        config = data / "config.json"
        config.write_text(json.dumps({"port": port, "proxy": "direct", "max_total_parallel": 2}), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("CONSOLE_")}
        env["CONSOLE_HOST"] = "127.0.0.1"

        def request(path, payload=None):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                client.request("GET" if payload is None else "POST", path,
                               body=None if payload is None else json.dumps(payload),
                               headers={} if payload is None else {"Content-Type": "application/json"})
                response = client.getresponse()
                content = response.read().decode("utf-8")
                if response.status != 200:
                    raise RuntimeError(f"Local request returned {response.status} for {path}")
                return content if path == "/" else json.loads(content)
            finally:
                client.close()

        def launch(path):
            if run([str(path), "--background", "--data-dir", str(data)], delivery, env=env, timeout=timeout):
                log = data / "work/launcher.log"
                raise RuntimeError("Single EXE startup failed. " + (log.read_text(encoding="utf-8")[-1600:] if log.exists() else ""))
            owners = owned_pids()
            if len(owners) != 1:
                raise RuntimeError("Single EXE must own exactly one embedded service")
            if request("/healthz") != {"status": "ok"}:
                raise RuntimeError("Single EXE health check failed")
            return owners

        try:
            print("Checking independent EXE extraction, custom port and modules...", flush=True)
            owners = launch(first)
            if set(path.name for path in delivery.iterdir()) != {first.name}:
                raise RuntimeError("The single-file delivery unexpectedly wrote adjacent files")
            if "batchDialog" not in request("/"):
                raise RuntimeError("The single-file homepage was not served")
            report = request("/api/doctor?egress=0")
            if report["error"]:
                raise RuntimeError("Embedded runtime doctor failed")
            if run([str(python), "-B", "-c", "import sqlite3,curl_cffi,cryptography; import app,task_history,history_service"], cache, env=env):
                raise RuntimeError("Single EXE bundled modules failed to import")
            if launch(first) != owners:
                raise RuntimeError("Repeated launch started a duplicate service")

            if not request("/api/settings", {"max_total_parallel": 3})["saved"]:
                raise RuntimeError("Single EXE settings were not saved")
            history_id = request("/api/rotate/submit", {})["task_id"]
            deadline = time.monotonic() + 30
            while True:
                page = request("/api/rotate/tasks?q=" + history_id)
                if page["tasks"] and page["tasks"][0]["status"] == "failed":
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Offline validation task did not finish")
                time.sleep(.1)
            stop_owned()

            print("Checking renamed EXE restart with retained configuration/history...", flush=True)
            second = delivery / "重命名后仍可运行.exe"
            first.rename(second)
            launch(second)
            if request("/api/config")["max_total_parallel"] != 3:
                raise RuntimeError("Persisted configuration did not survive restart")
            restored = request("/api/rotate/tasks?q=" + history_id)
            if restored["total"] != 1 or restored["tasks"][0]["status"] != "failed" or not restored["tasks"][0]["archived"]:
                raise RuntimeError("History did not survive single EXE restart")
            if (cache / "config.json").exists() or (cache / "work").exists():
                raise RuntimeError("Persistent data leaked into the versioned cache")
            stop_owned()

            print("Checking extracted cache tampering is rejected...", flush=True)
            page_file = cache / "index.html"
            original = page_file.read_bytes()
            try:
                page_file.write_bytes(original + b"\n<!-- synthetic tamper fixture -->")
                code = run([str(second), "--background", "--extract-only", "--data-dir", str(data)], delivery, env=env)
                if code == 0:
                    raise RuntimeError("Modified cache was accepted without verification")
            finally:
                page_file.write_bytes(original)
            if run([str(second), "--background", "--extract-only", "--data-dir", str(data)], delivery, env=env):
                raise RuntimeError("Restored cache failed its integrity check")
            print("Single EXE startup, independent delivery, restart, data persistence and integrity checks passed.", flush=True)
        finally:
            stop_owned()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--startup-timeout", type=int, default=90)
    args = parser.parse_args()
    verify(args.exe.resolve(strict=True), args.archive.resolve(strict=True), timeout=args.startup_timeout)


if __name__ == "__main__":
    main()
