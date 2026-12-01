#!/usr/bin/env python3
# 管理员在服务器上重置某个账号的密码
# 用法：python scripts/reset_password.py 学号 新密码
from __future__ import annotations

import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_ROOT))

from app import db as store  # noqa: E402
from app import passwords  # noqa: E402


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("用法：python scripts/reset_password.py 学号 新密码")
    student_id = str(sys.argv[1]).strip()
    new_password = str(sys.argv[2])
    error = passwords.validate_new_password(new_password)
    if error:
        raise SystemExit(error)
    user = store.find_one("users", lambda u: u.get("studentId") == student_id)
    if not user:
        raise SystemExit("没有找到该学号的账号（需先登录过一次）")
    store.update(
        "users",
        user.get("_id"),
        {
            "passwordHash": passwords.hash_password(new_password),
            "passwordUpdatedAt": store.now_ms(),
        },
    )
    print("密码已重置：%s" % student_id)


if __name__ == "__main__":
    main()
