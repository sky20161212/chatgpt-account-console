"""Verify a Windows portable release from an isolated extraction directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

PORT = 8000
TITLE = "ChatGPT 账号运维台"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def run(command, root, *, timeout=120, env=None):
    return subprocess.run(
        command, cwd=root, capture_output=True, encoding="utf-8", errors="replace",
        timeout=timeout, creationflags=NO_WINDOW, env=env,
    )


def require_success(result, label):
    if result.returncode:
        raise RuntimeError(
            f"{label} exited with code {result.returncode}.\n"
            f"{result.stdout[-2500:]}\n{result.stderr[-2500:]}"
        )


def verify_archive(archive, root):
    manifest = archive.with_name("SHA256SUMS.txt")
    with archive.open("rb") as reader:
        digest = hashlib.file_digest(reader, "sha256").hexdigest()
    if manifest.read_text(encoding="utf-8").splitlines() != [f"{digest}  {archive.name}"]:
        raise RuntimeError("SHA256SUMS.txt does not match the release archive.")

    forbidden = {".git", ".env", "config.json", "accounts.txt", "rebind_tasks.txt", "work"}
    with zipfile.ZipFile(archive) as package:
        paths = set()
        for entry in package.infolist():
            member = PurePosixPath(entry.filename)
            key = member.as_posix().casefold()
            if (
                member.is_absolute() or not member.parts or ".." in member.parts
                or "\\" in entry.filename or ":" in entry.filename or key in paths
                or member.parts[0].casefold() == "tests"
                or any(part.casefold() in forbidden or part.casefold().endswith(".log")
                       for part in member.parts)
            ):
                raise RuntimeError(f"Unexpected portable archive member: {entry.filename}")
            paths.add(key)
        package.extractall(root)


def get_local(path):
    with HTTP.open(f"http://127.0.0.1:{PORT}{path}", timeout=4) as response:
        return response.read().decode("utf-8")


def bundled_server_pids(root, python):
    # Work only with the exact interpreter from this freshly extracted package.
    result = run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
            "Where-Object { $_.ExecutablePath -eq $env:PORTABLE_SMOKE_PYTHON } | "
            "ForEach-Object { $_.ProcessId }",
        ],
        root, timeout=15, env={**os.environ, "PORTABLE_SMOKE_PYTHON": str(python)},
    )
    require_success(result, "Process inspection")
    return {int(pid) for pid in result.stdout.split()}


def verify_launcher(root, python, port=8000):
    global PORT
    PORT = port
    with socket.socket() as reservation:
        reservation.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            reservation.bind(("127.0.0.1", PORT))
        except OSError as exc:
            raise RuntimeError(f"Port {PORT} must be free for portable launcher verification.") from exc

    (root / "config.json").write_text(
        json.dumps({"proxy": "direct", "port": PORT}) + "\n", encoding="utf-8",
    )
    launcher = root / "ChatGPT账号运维台.exe"
    log = root / "work" / "launcher.log"
    if not launcher.is_file():
        raise RuntimeError("The portable launcher is missing.")

    try:
        # A detached server can inherit the launcher's outer pipe handles. Do not
        # capture those handles: communicate() would wait for the server to exit.
        launch = subprocess.run(
            [str(launcher), "--background"], cwd=root, timeout=45,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
        contents = log.read_text(encoding="utf-8") if log.is_file() else ""
        if launch.returncode:
            raise RuntimeError(f"Portable launcher exited {launch.returncode}.\n{contents[-2500:]}")
        owners = bundled_server_pids(root, python)
        if len(owners) != 1:
            raise RuntimeError("Expected one server process from the extracted interpreter.")
        repeat = subprocess.run([str(launcher), "--background"], cwd=root, timeout=15,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        if repeat.returncode or bundled_server_pids(root, python) != owners:
            raise RuntimeError("Repeated background startup did not reuse the existing server.")
        if str(python) not in contents or "账号运维网站已启动" not in contents:
            raise RuntimeError(f"Expected bundled interpreter and UTF-8 startup log.\n{contents[-2000:]}")
        if TITLE not in get_local("/"):
            raise RuntimeError("The portable homepage did not contain the expected title.")
        doctor = json.loads(get_local("/api/doctor?egress=0"))
        checks = {check["id"]: check for check in doctor["checks"]}
        if (
            doctor["error"] or "egress" in checks or checks["curl_cffi"]["status"] != "ok"
            or str(python) not in checks["python"]["detail"]
        ):
            raise RuntimeError(f"Portable environment diagnostics failed: {doctor}")
        for route in ("tasks", "rotate/tasks", "cockpit/tasks", "logout/tasks"):
            if json.loads(get_local(f"/api/{route}"))["tasks"] != []:
                raise RuntimeError(f"Unexpected startup tasks at /api/{route}.")
    finally:
        for pid in bundled_server_pids(root, python):
            result = run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], root, timeout=15)
            if result.returncode and pid in bundled_server_pids(root, python):
                require_success(result, "Portable process cleanup")
        if bundled_server_pids(root, python):
            raise RuntimeError("A process from the extracted interpreter remained after cleanup.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--tests-dir", type=Path, default=Path("tests"))
    parser.add_argument("--expected-tests", type=int)
    args = parser.parse_args()

    if os.name != "nt":
        raise RuntimeError("Portable smoke testing requires Windows.")
    with tempfile.TemporaryDirectory(prefix="console-smoke-") as temp:
        root = Path(temp) / "中文 空格"
        root.mkdir()
        print("Checking release checksum and extraction...", flush=True)
        verify_archive(args.archive.resolve(strict=True), root)
        python = root / "runtime" / "python" / "python.exe"
        options = [str(python), "-X", "utf8", "-B"]
        print("Checking embedded Python native dependencies...", flush=True)
        probe = run(options + [
            "-c",
            "import curl_cffi, curl_cffi.requests; "
            "from importlib.metadata import version; "
            "with_libcurl = curl_cffi.Curl(); with_libcurl.close(); print(version('curl_cffi'))",
        ], root)
        require_success(probe, "curl_cffi native import")
        build_info = json.loads((root / "build-info.json").read_text(encoding="utf-8"))
        if build_info["dependencies"]["curl_cffi"] != probe.stdout.strip():
            raise RuntimeError("Installed curl_cffi version did not match the build metadata.")
        print("Checking protocol command entry points...", flush=True)
        for script in ("extras/pyops.py", "extras/gpt2fa/logout_all.py"):
            help_result = run(options + [script, "--help"], root)
            require_success(help_result, script + " --help")

        test_copy = root / "_smoke_tests"
        test_copy.mkdir()
        for source in args.tests_dir.resolve(strict=True).glob("test_*.py"):
            shutil.copyfile(source, test_copy / source.name)
        # Count the same copied suite before running it; newly added regressions
        # must all run without a fragile hard-coded historical test count.
        count_probe = run(options + ["-c",
            "import sys, unittest; print(unittest.TestLoader().discover(sys.argv[1]).countTestCases())",
            str(test_copy)], root)
        require_success(count_probe, "Test discovery")
        expected_tests = args.expected_tests or int(count_probe.stdout.strip())
        if expected_tests < 45:
            raise RuntimeError("The copied regression suite unexpectedly lost tests.")
        print("Running offline tests with the embedded interpreter...", flush=True)
        tests = run(options + ["-m", "unittest", "discover", "-s", str(test_copy), "-v"], root)
        require_success(tests, "Offline unit tests")
        count = re.search(r"Ran\s+(\d+)\s+tests?", tests.stderr + tests.stdout)
        if count is None or int(count[1]) != expected_tests:
            raise RuntimeError(f"Expected {expected_tests} offline unit tests.\n{tests.stderr}")
        print("Checking EXE startup and local HTTP endpoints...", flush=True)
        verify_launcher(root, python)
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            custom_port = available.getsockname()[1]
        print("Checking EXE custom-port startup...", flush=True)
        verify_launcher(root, python, custom_port)
        print(f"Verified {args.archive.name}, curl_cffi {probe.stdout.strip()}, "
              f"{count[1]} offline tests, and the bundled launcher.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
