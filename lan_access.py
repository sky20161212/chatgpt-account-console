"""Private-LAN HTTP Basic/Host/Origin policy. No routes or outbound calls.

Use AccessPolicy.from_env(host) to load the listening policy and credentials.
"""
import base64
import binascii
import hmac
import ipaddress
import os
import re
from pathlib import Path


_DNS_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_HOSTNAME = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*\.?")


class AccessPolicy:
    def __init__(self, host="127.0.0.1", username="admin", password="", allowed_hosts=()):
        address = ipaddress.ip_address(host)
        if address.version != 4:
            raise ValueError("Listen host must be an IPv4 address")
        self.host = str(address)
        self.local = address.is_loopback
        if not username or ":" in username or any(ord(c) < 32 for c in username):
            raise ValueError("Invalid access username")
        if password and (len(password) < 16 or "\n" in password or "\r" in password):
            raise ValueError("Access password must contain at least 16 characters and no newlines")
        if not self.local and not password:
            raise ValueError("LAN access requires CONSOLE_PASSWORD or CONSOLE_PASSWORD_FILE (at least 16 characters)")
        self.username = username
        self._expected = (username + ":" + password).encode("utf-8") if password else None
        self.allowed_hosts = {value.strip().lower() for value in allowed_hosts if value.strip()}
        for name in self.allowed_hosts:
            if len(name) > 253 or not _HOSTNAME.fullmatch(name):
                raise ValueError("CONSOLE_ALLOWED_HOSTS accepts hostnames or IPv4 addresses without ports")

    @classmethod
    def from_env(cls, host, env=None):
        env = os.environ if env is None else env
        password = env.get("CONSOLE_PASSWORD", "")
        password_file = env.get("CONSOLE_PASSWORD_FILE", "")
        if password and password_file:
            raise ValueError("Set only one of CONSOLE_PASSWORD and CONSOLE_PASSWORD_FILE")
        if password_file:
            password = Path(password_file).read_text(encoding="utf-8").rstrip("\r\n")
        return cls(host, env.get("CONSOLE_USERNAME", "admin"), password,
                   env.get("CONSOLE_ALLOWED_HOSTS", "").split(","))

    def authorize(self, header):
        if self._expected is None:
            return True
        try:
            scheme, encoded = header.split(" ", 1)
            if scheme.lower() != "basic" or len(encoded) > 8192:
                return False
            supplied = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error, AttributeError):
            return False
        return hmac.compare_digest(supplied, self._expected)

    def allows_host(self, authority, server_port):
        if not authority:
            return False
        host, colon, port_text = authority.partition(":")
        if len(host) > 253 or not _HOSTNAME.fullmatch(host):
            return False
        if colon and (not re.fullmatch(r"[0-9]{1,5}", port_text) or not 1 <= int(port_text) <= 65535):
            return False
        name = host.lower()
        port = int(port_text) if colon else 80
        if self.local:
            return name in {"localhost", "127.0.0.1"} and port == server_port
        if name == "localhost" or name in self.allowed_hosts:
            return True
        try:
            address = ipaddress.ip_address(name)
            return address.version == 4 and (address.is_loopback or any(address in ipaddress.ip_network(net)
                for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
        except ValueError:
            return False

    @staticmethod
    def allows_origin(headers):
        if hasattr(headers, "get_all") and any(
            len(headers.get_all(key, [])) > 1 for key in ("Host", "Origin", "Sec-Fetch-Site")
        ):
            return False
        if headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return False
        origin = headers.get("Origin")
        authority = headers.get("Host", "")
        return origin is None or origin in ("http://" + authority, "https://" + authority)
