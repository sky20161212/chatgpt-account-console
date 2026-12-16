# -*- coding: utf-8 -*-
"""协议操作统一入口（纯 Python，无需 Node.js）。

由 app.py 以子进程方式调用，每个任务独立进程、独立超时：
  cockpit        邮箱+密码+2FA → Codex 官方 OAuth 三件套（用于导出 Cockpit JSON）
  rotate2fa      邮箱+密码+旧 2FA → 换绑新的 2FA 密钥
  rebind-begin   旧邮箱+密码+2FA → 检查资格并向新邮箱发送验证码（写 state 文件）
  rebind-resend  读取 state，用已登录会话重新向新邮箱发送验证码
  rebind-verify  读取 state + 新邮箱验证码 → 完成邮箱换绑

输出约定：
  - 过程日志：普通文本行（[i] 前缀）输出到 stdout；
  - 最终结果：最后一行 JSON（{"ok": true, ...} 或 {"ok": false, "code": ..., "message": ...}）；
  - 失败时额外输出一行 `[error] CODE: message`，便于上层提取错误码。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _log(msg) -> None:
    print(f"[i] {msg}", flush=True)


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _fail(code: str, message: str, extra: dict | None = None) -> int:
    payload = {"ok": False, "code": code, "message": message}
    if extra:
        payload.update(extra)
    print(f"[error] {code}: {message}", flush=True)
    _emit(payload)
    return 1


# 内部错误码 → 上层展示用的错误码 + 更清晰的中文提示
_CODE_MAP = {
    "password_incorrect": ("LOGIN_FAILED", "旧账号登录失败：用户名或密码错误"),
    "invalid_credentials": ("LOGIN_FAILED", "旧账号登录失败：用户名或密码错误"),
    "invalid_password": ("LOGIN_FAILED", "旧账号登录失败：用户名或密码错误"),
    "wrong_password": ("LOGIN_FAILED", "旧账号登录失败：用户名或密码错误"),
    "incorrect_password": ("LOGIN_FAILED", "旧账号登录失败：用户名或密码错误"),
    "password_flow_unavailable": ("LOGIN_FAILED", "旧账号只支持邮箱验证码登录，未开放密码通道"),
    "password_missing": ("LOGIN_FAILED", "旧账号登录失败：缺少密码"),
    "totp_invalid": ("MFA_FAILED", "2FA 校验失败：TOTP 密钥错误或时间不同步"),
    "incorrect_code": ("MFA_FAILED", "2FA 校验失败：TOTP 密钥错误或时间不同步"),
    "totp_factor_missing": ("MFA_FAILED", "2FA 校验失败：未识别到 2FA 因子 factor_id"),
    "phone_required": ("PHONE_REQUIRED", "该账号要求手机号验证，协议通道无法自动完成"),
    "phone_verification_required": ("PHONE_REQUIRED", "该账号要求手机号验证，协议通道无法自动完成"),
    "email_verification_required": ("EMAIL_VERIFY_REQUIRED", "该账号要求先完成邮箱验证码验证，协议通道无法自动完成"),
    "proxy_error": ("PROXY_ERROR", "网络/代理连接失败，请确认代理可用后重试"),
    "rate_limited": ("RATE_LIMITED", "触发上游限流（429），请稍后再试"),
    "challenge_blocked": ("CHALLENGE_BLOCKED", "被 Cloudflare 人机校验拦截，请稍后重试或更换代理"),
    "NOT_ELIGIBLE": ("NOT_ELIGIBLE", "该账号当前不能换绑邮箱"),
    "not_eligible": ("NOT_ELIGIBLE", "该账号当前不能换绑邮箱"),
    "ELIGIBILITY_FAILED": ("ELIGIBILITY_FAILED", "查询换绑资格失败"),
    "BEGIN_FAILED": ("BEGIN_FAILED", "向新邮箱发送验证码失败"),
    "VERIFY_FAILED": ("VERIFY_FAILED", "验证码校验失败"),
    "invalid_email": ("LOGIN_FAILED", "旧邮箱格式不正确"),
    "invalid_new_email": ("BEGIN_FAILED", "新邮箱格式不正确"),
    "same_email": ("BEGIN_FAILED", "新邮箱不能与旧邮箱相同"),
}


def _map_error(exc: Exception, default_code: str = "FAILED") -> tuple[str, str]:
    raw = str(getattr(exc, "code", "") or "").strip()
    msg = str(exc).strip() or type(exc).__name__
    if raw in _CODE_MAP:
        code, hint = _CODE_MAP[raw]
        # 保留原始细节（HTTP 状态/error=... 等），但用更友好的前缀
        if raw in ("NOT_ELIGIBLE", "ELIGIBILITY_FAILED", "BEGIN_FAILED", "VERIFY_FAILED",
                   "invalid_new_email", "same_email"):
            return code, msg
        if raw in ("proxy_error",):
            return code, f"{hint}（{msg}）"
        return code, hint if raw not in ("totp_invalid",) else f"{hint}（{msg}）"
    if raw:
        return raw.upper(), msg
    return default_code, msg


def _timeout(value) -> float:
    try:
        return float(value)
    except Exception:
        return 40.0


# ---------------- cockpit ----------------
def cmd_cockpit(args) -> int:
    from gpt2fa.oauth_codex import login_codex_oauth_with_password

    try:
        res = login_codex_oauth_with_password(
            email=args.email,
            password=args.password,
            totp_secret=args.totp,
            proxy=args.proxy or "",
            timeout=_timeout(args.timeout),
            log=_log,
        )
    except Exception as exc:
        code, msg = _map_error(exc, "COCKPIT_FAILED")
        return _fail(code, msg)

    if args.out:
        # 写成与 toSub2 相同的 sub2api 结构，复用 app.build_cockpit_json 做转换。
        try:
            Path(args.out).write_text(json.dumps({
                "version": 1,
                "accounts": [{
                    "email": res.get("email", ""),
                    "credentials": {
                        "id_token": res.get("id_token", ""),
                        "access_token": res.get("access_token", ""),
                        "refresh_token": res.get("refresh_token", ""),
                        "chatgpt_account_id": res.get("account_id", ""),
                        "email": res.get("email", ""),
                    },
                    "extra": {
                        "chatgpt_account_id": res.get("account_id", ""),
                        "chatgpt_plan_type": res.get("plan", ""),
                        "email": res.get("email", ""),
                    },
                }],
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            return _fail("OUTPUT_FAILED", f"写入结果文件失败: {exc}")

    _emit({
        "ok": True,
        "email": res.get("email", ""),
        "account_id": res.get("account_id", ""),
        "plan": res.get("plan", ""),
    })
    return 0


# ---------------- rotate2fa ----------------
def cmd_rotate2fa(args) -> int:
    from gpt2fa.rebind import rebind_account
    import time
    import uuid
    if str(HERE.parent) not in sys.path:
        sys.path.insert(0, str(HERE.parent))
    from recovery_store import EncryptedStore

    # Prove that recovery storage is writable before any remote state changes.
    record_id = getattr(args, "recovery_id", "") or uuid.uuid4().hex[:12]
    directory = getattr(args, "recovery_dir", "") or str(HERE.parent / "work" / "2fa-recovery")
    record = {"email": args.email, "created": time.time(), "status": "prepared", "new_secret": ""}
    try:
        store = EncryptedStore(directory)
        try:
            previous = store.read(record_id)
        except FileNotFoundError:
            previous = None
        if previous and previous.get("new_secret"):
            return _fail("RECOVERY_EXISTS", "该任务已有新密钥记录，请核实结果，不要重复更换")
        if previous:
            record["created"] = previous.get("created", record["created"])
        store.write(record_id, record)
    except Exception:
        return _fail("RECOVERY_UNAVAILABLE", "无法写入加密恢复记录，操作尚未开始")

    def save_secret(secret, status):
        record.update(new_secret=secret, status=status, updated=time.time())
        store.write(record_id, record)

    try:
        outcome = rebind_account(
            email=args.email,
            password=args.password,
            totp_secret=args.totp,
            proxy=args.proxy or "",
            timeout=_timeout(args.timeout),
            clear_chats=False,
            logout_all=False,
            log=_log,
            on_enrolled=lambda secret: save_secret(secret, "pending_activation"),
            on_activated=lambda secret: save_secret(secret, "success"),
        )
    except Exception as exc:
        code, msg = _map_error(exc, "ROTATE_FAILED")
        return _fail(code, msg)

    secret = str(getattr(outcome, "new_secret", "") or "").strip()
    if not getattr(outcome, "ok", False) or not secret:
        raw_code = str(getattr(outcome, "error_code", "") or "ROTATE_FAILED")
        raw_msg = str(getattr(outcome, "error", "") or "2FA 更换失败")
        code, msg = _map_error(_Err(raw_code), "ROTATE_FAILED")
        if raw_msg and msg not in raw_msg:
            msg = f"{msg}（{raw_msg}）" if raw_msg != msg else msg
        extra = {"new_secret": secret} if secret else None
        if secret:
            try:
                save_secret(secret, "pending_activation")
            except Exception:
                msg = "激活状态待确认且恢复记录保存失败，请立即保存本次候选密钥并核实账号状态"
        return _fail(code, msg, extra)

    try:
        save_secret(secret, "success")
    except Exception:
        return _fail("RECOVERY_SAVE_FAILED", "2FA 已更换，但恢复记录更新失败，请立即保存新密钥",
                     {"new_secret": secret, "activated": True})

    if args.out:
        try:
            # Keep the legacy flag without writing a second plaintext secret.
            Path(args.out).write_text(json.dumps({"ok": True, "recovery_id": record_id}), encoding="utf-8")
        except Exception as exc:
            return _fail("OUTPUT_FAILED", f"写入结果文件失败: {exc}")

    _log("2FA 更换成功")
    _emit({"ok": True, "email": args.email, "new_secret": secret})
    return 0


class _Err(Exception):
    """把错误码包装成异常，复用 _map_error。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------- rebind-begin ----------------
def _cookie_list(cookies) -> list[dict]:
    out = []
    try:
        for ck in list(cookies.jar):
            out.append({
                "domain": getattr(ck, "domain", "") or "",
                "path": getattr(ck, "path", "/") or "/",
                "name": getattr(ck, "name", "") or "",
                "value": getattr(ck, "value", "") or "",
            })
    except Exception:
        pass
    return out


def cmd_rebind_begin(args) -> int:
    from gpt2fa.email_rebind import begin_email_rebind

    try:
        session = begin_email_rebind(
            email=args.old_email,
            password=args.password,
            totp_secret=args.totp,
            new_email=args.new_email,
            proxy=args.proxy or "",
            timeout=_timeout(args.timeout),
            log=_log,
        )
    except Exception as exc:
        code, msg = _map_error(exc, "REBIND_FAILED")
        # 登录阶段的错误码（LOGIN_FAILED / MFA_FAILED / PROXY_ERROR 等）已在 _map_error 中识别
        return _fail(code, msg)

    state = {
        "version": 1,
        "old_email": session.old_email,
        "new_email": session.new_email,
        "access_token": session.access_token,
        "account_id": session.account_id,
        "device_id": session.device_id,
        "proxy": args.proxy or "",
        "cookies": _cookie_list(session.ps.session.cookies),
    }
    try:
        Path(args.state).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        return _fail("STATE_WRITE_FAILED", f"写入换绑状态失败: {exc}")

    _emit({"ok": True, "step": "awaiting_code", "new_email": session.new_email})
    return 0


# ---------------- rebind state / session 公共 ----------------
def _rebind_session(args):
    """读取 state 并还原 EmailRebindSession；失败时已输出错误并返回 (None, None)。"""
    from gpt2fa.email_rebind import EmailRebindSession
    from gpt2fa.protocol_login import ProtocolSession

    state_path = Path(args.state)
    if not state_path.exists():
        _fail("STATE_MISSING", "换绑状态文件不存在（可能进程已重启，请重新提交换绑任务）")
        return None, None
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        _fail("STATE_MISSING", f"换绑状态文件损坏: {exc}")
        return None, None

    proxy = args.proxy or state.get("proxy") or ""
    try:
        ps = ProtocolSession(proxy=proxy, timeout=_timeout(args.timeout), log=_log)
        ps.device_id = str(state.get("device_id") or ps.device_id)
        for ck in state.get("cookies") or []:
            try:
                ps.session.cookies.set(ck["name"], ck["value"], domain=ck.get("domain") or "",
                                       path=ck.get("path") or "/")
            except Exception:
                pass
        session = EmailRebindSession(
            ps,
            state.get("access_token") or "",
            state.get("account_id") or "",
            state.get("old_email") or "",
            state.get("new_email") or "",
        )
        return state, session
    except Exception as exc:
        code, msg = _map_error(exc, "STATE_MISSING")
        _fail(code, f"还原换绑会话失败: {msg}")
        return None, None


def _write_state(state_path, state) -> bool:
    try:
        Path(state_path).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception as exc:
        _log(f"更新换绑状态失败: {exc}")
        return False


# ---------------- rebind-resend ----------------
def cmd_rebind_resend(args) -> int:
    from gpt2fa.email_rebind import resend_email_rebind_code

    state, session = _rebind_session(args)
    if session is None:
        return 1
    try:
        resend_email_rebind_code(session)
        # 重发可能刷新 Cookie，回写以便后续 verify 使用同一会话
        state["cookies"] = _cookie_list(session.ps.session.cookies)
        _write_state(args.state, state)
    except Exception as exc:
        raw = str(getattr(exc, "code", "") or "")
        if not raw and "代理" in str(exc):
            exc.code = "proxy_error"
        code, msg = _map_error(exc, "BEGIN_FAILED")
        return _fail(code, msg)

    _log(f"验证码已重新发送到新邮箱 {state.get('new_email', '')}")
    _emit({"ok": True, "step": "awaiting_code", "resent": True, "new_email": state.get("new_email", "")})
    return 0


# ---------------- rebind-verify ----------------
def cmd_rebind_verify(args) -> int:
    from gpt2fa.email_rebind import verify_email_rebind

    state, session = _rebind_session(args)
    if session is None:
        return 1
    try:
        verify_email_rebind(session, args.code)
    except Exception as exc:
        # 验证码校验错误在 email_rebind 中已带 VERIFY_FAILED 码；网络错误也统一映射
        raw = str(getattr(exc, "code", "") or "")
        if not raw and "代理" in str(exc):
            exc.code = "proxy_error"
        code, msg = _map_error(exc, "VERIFY_FAILED")
        return _fail(code, msg)

    _log(f"邮箱换绑成功：{state.get('old_email')} → {state.get('new_email')}")
    _emit({"ok": True, "new_email": state.get("new_email", "")})
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="协议操作入口（纯 Python）")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("cockpit")
    p.add_argument("--email", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--totp", required=True)
    p.add_argument("--proxy", default="")
    p.add_argument("--timeout", default="40")
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_cockpit)

    p = sub.add_parser("rotate2fa")
    p.add_argument("--email", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--totp", required=True)
    p.add_argument("--proxy", default="")
    p.add_argument("--timeout", default="40")
    p.add_argument("--out", default="")
    p.add_argument("--recovery-dir", default="")
    p.add_argument("--recovery-id", default="")
    p.set_defaults(func=cmd_rotate2fa)

    p = sub.add_parser("rebind-begin")
    p.add_argument("--old-email", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--totp", required=True)
    p.add_argument("--new-email", required=True)
    p.add_argument("--proxy", default="")
    p.add_argument("--timeout", default="40")
    p.add_argument("--state", required=True)
    p.set_defaults(func=cmd_rebind_begin)

    p = sub.add_parser("rebind-resend")
    p.add_argument("--state", required=True)
    p.add_argument("--proxy", default="")
    p.add_argument("--timeout", default="40")
    p.set_defaults(func=cmd_rebind_resend)

    p = sub.add_parser("rebind-verify")
    p.add_argument("--state", required=True)
    p.add_argument("--code", required=True)
    p.add_argument("--proxy", default="")
    p.add_argument("--timeout", default="40")
    p.set_defaults(func=cmd_rebind_verify)
    return ap


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except Exception as exc:
        traceback.print_exc()
        return _fail("UNEXPECTED", f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
