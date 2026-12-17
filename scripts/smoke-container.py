"""Check read-only HTTP access controls on an isolated, loopback-published service.

Use a synthetic password via CONSOLE_SMOKE_PASSWORD. No external hosts are contacted.
"""
import argparse
import base64
import http.client
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path


def basic_auth(username, password):
    token = base64.b64encode(f"{username}:{password}".encode("utf-8"))
    return "Basic " + token.decode("ascii")


def verify_local(port, expected_text=()):
    """Read-only checks for the explicitly loopback-only, unauthenticated mode."""
    def read(path):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f"GET {path} returned {response.status}")
            return response.read().decode("utf-8")
        finally:
            connection.close()
    if json.loads(read("/healthz")) != {"status": "ok"}:
        raise ValueError("Unexpected health response")
    html = read("/")
    if any(value not in html for value in expected_text):
        raise ValueError("Expected application content was absent")
    report = json.loads(read("/api/doctor?egress=0"))
    if report.get("error") or any(check.get("id") == "egress" for check in report.get("checks", [])):
        raise ValueError("Offline runtime diagnostics failed")
    print("Local health, application content and offline runtime diagnostics passed.")


def verify_idle(port):
    """Only read redacted task states. Refuse maintenance while work is active."""
    active = 0
    for route in ("tasks", "rotate/tasks", "cockpit/tasks", "logout/tasks"):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            connection.request("GET", "/api/" + route)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Cannot confirm local service idle")
            tasks = json.loads(response.read())["tasks"]
            active += sum(task.get("status") in ("queued", "running") for task in tasks)
        finally:
            connection.close()
    if active:
        raise ValueError(f"Service still has {active} running or queued tasks")
    print("All four task queues are idle.")


def verify(port, username, password, health_path="/healthz", private_path="/"):
    """Verify Basic auth, Host/Origin rejection, and a minimal health response."""
    def check(path, expected_status, *, read_health=False, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            if response.status != expected_status:
                raise ValueError(f"GET {path} expected {expected_status}, got {response.status}")
            if expected_status == 401:
                scheme = response.getheader("WWW-Authenticate", "").split(" ", 1)[0]
                if scheme.lower() != "basic":
                    raise ValueError("Missing HTTP Basic challenge")
            if read_health:
                body = response.read(1025)
                if len(body) > 1024 or json.loads(body) != {"status": "ok"}:
                    raise ValueError("Unexpected public health payload")
        finally:
            connection.close()

    credentials = basic_auth(username, password)
    check(health_path, 200, read_health=True)
    check(private_path, 401)
    check(private_path, 401, Authorization=basic_auth(username, secrets.token_urlsafe()))
    check(private_path, 200, Authorization=credentials)
    check(private_path, 403, Host="untrusted.invalid", Authorization=credentials)
    check(health_path, 403, Host="untrusted.invalid")
    check(private_path, 403, Origin="https://untrusted.invalid", Authorization=credentials)


def verify_container(image, platform=None, with_history=False):
    """Start only owned containers, exercise synthetic config/recovery, then remove them."""
    identity = "console-smoke-" + secrets.token_hex(6)
    password = secrets.token_urlsafe(32)
    volume = identity + "-data"
    containers = [identity + "-first", identity + "-restart"]
    history_task_id = None

    def docker(*args, check=True):
        return subprocess.run(["docker", *args], check=check, capture_output=True,
                              text=True, timeout=180)

    def request(port, path, body=None):
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            headers = {"Authorization": basic_auth("admin", password)}
            if body is not None:
                headers["Content-Type"] = "application/json"
            client.request("GET" if body is None else "POST", path,
                           body=None if body is None else json.dumps(body), headers=headers)
            response = client.getresponse()
            payload = json.loads(response.read())
            if response.status != 200:
                raise RuntimeError(f"Synthetic HTTP check failed with {response.status}")
            return payload
        finally:
            client.close()

    with tempfile.TemporaryDirectory(prefix="console-smoke-") as temporary:
        envfile = Path(temporary) / "container.env"
        envfile.write_text("CONSOLE_PASSWORD=" + password + "\n", encoding="utf-8")
        try:
            docker("volume", "create", volume)
            for index, name in enumerate(containers):
                args = ["run", "-d", "--name", name, "--read-only", "--cap-drop=ALL",
                        "--security-opt=no-new-privileges:true", "--tmpfs", "/tmp:mode=1777",
                        "--env-file", str(envfile), "-v", volume + ":/data", "-p", "127.0.0.1::8000"]
                if platform:
                    args += ["--platform", platform]
                docker(*args, image)
                port = int(docker("port", name, "8000/tcp").stdout.strip().rsplit(":", 1)[1])
                deadline = time.monotonic() + 120
                while True:
                    try:
                        verify(port, "admin", password)
                        break
                    except (OSError, http.client.HTTPException):
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Container startup exceeded 120 seconds")
                        time.sleep(1)
                if index == 0:
                    result = request(port, "/api/settings", {"delay_min_seconds": 7, "delay_max_seconds": 9})
                    if not result.get("saved"):
                        raise RuntimeError("Settings were not persisted")
                    docker("exec", name, "python", "-c",
                           "import platform,curl_cffi,cryptography; from cryptography.fernet import Fernet; "
                           "from recovery_store import EncryptedStore; "
                           "s=EncryptedStore('/data/smoke-recovery'); s.write('a'*12, {'fixture':'offline-only'}); "
                           "print('Native dependencies verified on',platform.machine())")
                    if with_history:
                        # Missing credentials fail validation before any upstream
                        # operation. This exercises production history hooks.
                        history_task_id = request(port, "/api/rotate/submit", {})["task_id"]
                        deadline = time.monotonic() + 30
                        while True:
                            page = request(port, "/api/rotate/tasks?q=" + history_task_id)
                            if page["tasks"] and page["tasks"][0]["status"] == "failed":
                                break
                            if time.monotonic() >= deadline:
                                raise RuntimeError("Synthetic validation task did not finish")
                            time.sleep(.2)
                        # A saved queued record without an executor simulates an
                        # abrupt stop. It must remain unexecuted after restart.
                        docker("exec", name, "python", "-c",
                               "from task_history import TaskHistoryStore; from recovery_store import EncryptedStore; "
                               "s=TaskHistoryStore('/data/work/history'); "
                               "c=EncryptedStore('/data/work/history/keys'); "
                               "s.upsert('logout','smoke-interrupted',{'status':'queued','email':'fixture@example.invalid','created':1},c._protect(b'{}')); s.close()")
                else:
                    if request(port, "/api/config").get("delay_min_seconds") != 7:
                        raise RuntimeError("Settings did not survive restart")
                    docker("exec", name, "python", "-c",
                           "from recovery_store import EncryptedStore; "
                           "assert EncryptedStore('/data/smoke-recovery').read('a'*12)=={'fixture':'offline-only'}")
                    if with_history:
                        page = request(port, "/api/rotate/tasks?q=" + history_task_id)
                        if page["total"] != 1 or page["tasks"][0]["status"] != "failed" or not page["tasks"][0]["archived"]:
                            raise RuntimeError("History did not survive restart")
                        interrupted = request(port, "/api/logout/tasks?status=interrupted&q=smoke-interrupted")
                        if interrupted["total"] != 1 or request(port, "/api/config")["scheduler"]["queued"] != 0:
                            raise RuntimeError("Interrupted history was not preserved without replay")
                        preview = request(port, "/api/history/cleanup-preview?kind=rotate&q=" + history_task_id)
                        cleared = request(port, "/api/history/cleanup", {"kind": "rotate", "ids": preview["ids"]})
                        if cleared["deleted"] != 1 or request(port, "/api/rotate/tasks?q=" + history_task_id)["total"]:
                            raise RuntimeError("History cleanup did not remove the selected completed record")
                if request(port, "/api/doctor?egress=0").get("ok") is False:
                    raise RuntimeError("Offline environment check failed")
                docker("stop", "--time", "30", name)
                if docker("inspect", "-f", "{{.State.ExitCode}}", name).stdout.strip() != "0":
                    raise RuntimeError("Service did not exit cleanly on SIGTERM")
            print("Container auth, native dependencies, persisted settings/recovery and restart passed.")
        except Exception as exc:
            # Docker exceptions may include env-file paths, but never print its content.
            if isinstance(exc, subprocess.CalledProcessError):
                raise RuntimeError("Docker operation failed: " + exc.stderr[-2000:]) from None
            raise
        finally:
            for name in containers:
                docker("rm", "-f", name, check=False)
            docker("volume", "rm", volume, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--port", type=int, help="Loopback HTTP port")
    target.add_argument("--image", help="Local Docker image to verify, using only synthetic data")
    parser.add_argument("--platform", help="Optional Docker target platform")
    parser.add_argument("--with-history", action="store_true", help="Check history persistence, interrupted state and protected cleanup")
    parser.add_argument("--local-no-auth", action="store_true", help="Verify an existing loopback-only local installation")
    parser.add_argument("--assert-idle", action="store_true", help="Refuse maintenance when the local service has running or queued tasks")
    parser.add_argument("--expect-text", action="append", default=[], help="Expected string in the local homepage")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password-env", default="CONSOLE_SMOKE_PASSWORD")
    parser.add_argument("--health-path", default="/healthz")
    parser.add_argument("--private-path", default="/")
    args = parser.parse_args()
    if args.image:
        try:
            verify_container(args.image, args.platform, args.with_history)
        except Exception as exc:
            parser.exit(1, f"Container checks failed: {exc}\n")
        return
    if args.assert_idle:
        try:
            verify_idle(args.port)
        except (ValueError, OSError, http.client.HTTPException) as exc:
            parser.exit(1, f"Idle check failed: {exc}\n")
        return
    if args.local_no_auth:
        try:
            verify_local(args.port, args.expect_text)
        except (ValueError, OSError, http.client.HTTPException) as exc:
            parser.exit(1, f"Local checks failed: {exc}\n")
        return
    password = os.environ.get(args.password_env)
    if not password:
        parser.error(f"Set a synthetic password in {args.password_env}")
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        verify(args.port, args.username, password, args.health_path, args.private_path)
    except (ValueError, OSError, http.client.HTTPException) as exc:
        parser.exit(1, f"Access checks failed: {exc}\n")
    print("Public health, Basic auth, Host and Origin checks passed.")


if __name__ == "__main__":
    main()

