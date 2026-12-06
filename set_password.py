#!/usr/bin/env python3
"""修改下载站 Kelvin 的密码：python3 set_password.py（交互输入，不进 shell 历史）
也兼容旧用法：python3 set_password.py '新密码'（至少 6 位）

users.json 模式：只改 kelvin、只踢 kelvin 的会话；无 users.json 时回退旧 auth.json 模式。
"""
import getpass
import hashlib
import json
import secrets
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
USERS_FILE = BASE / "users.json"
AUTH_FILE = BASE / "auth.json"


def _hash(pw: str, salt: bytes) -> str:
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def main():
    if len(sys.argv) == 2:
        pw = sys.argv[1]
    elif len(sys.argv) == 1:
        pw = getpass.getpass("新密码: ")
        if pw != getpass.getpass("再输一次: "):
            print("两次输入不一致")
            sys.exit(1)
    else:
        pw = ""
    if len(pw) < 6:
        print("用法: python3 set_password.py（交互输入，至少 6 位）")
        sys.exit(1)
    salt = secrets.token_bytes(16)
    if USERS_FILE.exists():
        data = json.loads(USERS_FILE.read_text())
        user = data["users"]["kelvin"]
        user["salt"] = salt.hex()
        user["hash"] = _hash(pw, salt)
        user["epoch"] = user.get("epoch", 1) + 1
        user.pop("pw_enc", None)       # admin 可查看的旧副本作废；下次用新密码登录时自动补上
        USERS_FILE.write_text(json.dumps(data, ensure_ascii=False))
        USERS_FILE.chmod(0o600)
        print("✅ kelvin 密码已更新（users.json）；其他用户不受影响")
    else:
        auth = {"salt": salt.hex(), "hash": _hash(pw, salt), "secret": secrets.token_hex(32)}
        AUTH_FILE.write_text(json.dumps(auth))
        AUTH_FILE.chmod(0o600)
        print("✅ 密码已更新（legacy auth.json）；所有会话已强制下线")
    (BASE / ".auth_password").write_text(pw)
    (BASE / ".auth_password").chmod(0o600)


if __name__ == "__main__":
    main()
