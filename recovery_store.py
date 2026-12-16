"""Atomic encrypted JSON records; CLI: --self-test.

Windows uses current-user DPAPI. Other platforms use Fernet with a mode-0600
key in a mode-0700 directory. This protects data at rest, not against software
running as the same OS user. Keep the private key with any non-Windows backup.
"""
from __future__ import annotations
import argparse
import ctypes
import json
import os
import re
import tempfile
from pathlib import Path


class RecoveryError(RuntimeError):
    pass


def _dpapi(data: bytes, decrypt: bool = False) -> bytes:
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypto = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        ok = crypto.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        ok = crypto.CryptProtectData(ctypes.byref(source), "Local recovery", None, None, None, 1, ctypes.byref(output))
    if not ok:
        raise RecoveryError("无法使用当前系统用户保护或读取恢复记录")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


class EncryptedStore:
    def __init__(self, directory):
        given = Path(directory)
        if given.is_symlink():
            raise RecoveryError("恢复目录不能是符号链接")
        self.root = given.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            os.chmod(self.root, 0o700)

    def _path(self, record_id):
        if not re.fullmatch(r"[a-f0-9]{12,64}", str(record_id)):
            raise RecoveryError("恢复记录标识无效")
        path = self.root / (record_id + ".protected")
        if path.is_symlink() or path.resolve().parent != self.root:
            raise RecoveryError("恢复文件不在指定目录内")
        return path

    def _fernet(self):
        from cryptography.fernet import Fernet
        keyfile = self.root / ".recovery-key"
        if keyfile.is_symlink():
            raise RecoveryError("恢复密钥不能是符号链接")
        if not keyfile.exists():
            if any(self.root.glob("*.protected")):
                raise RecoveryError("已有恢复记录的密钥缺失，拒绝生成替代密钥")
            try:
                fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as file:
                    file.write(Fernet.generate_key())
                    file.flush()
                    os.fsync(file.fileno())
        os.chmod(keyfile, 0o600)
        return Fernet(keyfile.read_bytes())

    def _protect(self, plain):
        return b"DPA1" + _dpapi(plain) if os.name == "nt" else b"FER1" + self._fernet().encrypt(plain)

    def _unprotect(self, data):
        if data[:4] == b"DPA1" and os.name == "nt":
            return _dpapi(data[4:], True)
        if data[:4] == b"FER1":
            return self._fernet().decrypt(data[4:])
        raise RecoveryError("恢复记录格式或系统用户不匹配")

    def read(self, record_id):
        path = self._path(record_id)
        try:
            if path.stat().st_size > 65536:
                raise RecoveryError("恢复记录过大")
            data = json.loads(self._unprotect(path.read_bytes()))
            if data.get("id") != record_id or not isinstance(data.get("data"), dict):
                raise RecoveryError("恢复记录标识不匹配")
            return data["data"]
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise RecoveryError("恢复记录无法解密或已损坏；原文件已保留") from exc

    def write(self, record_id, data):
        path = self._path(record_id)
        if path.exists():
            self.read(record_id)
        plain = json.dumps({"id": record_id, "data": data}, ensure_ascii=False).encode("utf-8")
        if len(plain) > 32768:
            raise RecoveryError("恢复记录内容过大")
        protected = self._protect(plain)
        fd, temporary = tempfile.mkstemp(prefix=".record-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(protected)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            if os.name != "nt":
                os.chmod(path, 0o600)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def records(self):
        for path in sorted(self.root.glob("*.protected")):
            record_id = path.stem
            self._path(record_id)
            yield record_id, self.read(record_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if not args.self_test:
        parser.print_help()
        return
    with tempfile.TemporaryDirectory() as root:
        store = EncryptedStore(root)
        key = "a" * 12
        store.write(key, {"value": "synthetic-private-value"})
        assert store.read(key)["value"] == "synthetic-private-value"
        assert b"synthetic-private-value" not in store._path(key).read_bytes()
        store._path(key).write_bytes(b"invalid")
        try:
            store.write(key, {"value": "replacement"})
        except RecoveryError:
            pass
        else:
            raise AssertionError("Corrupt record was overwritten")
    print("Encrypted store self-test passed")


if __name__ == "__main__":
    main()
