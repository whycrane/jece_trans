#!/usr/bin/env python3
"""Create the deployment-only environment file without reusing exposed credentials."""
from __future__ import annotations

import argparse
import getpass
import secrets
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import set_key
from production import validate_production_environment

DEFAULT_LDAP_URL = "ldap://10.180.41.1:389"
DEFAULT_LDAP_BIND_DN = "CN=admbak,OU=cpene管理,DC=cpene,DC=com"
DEFAULT_LDAP_SEARCH_BASE = "OU=吉林设计院组织结构,DC=cpene,DC=com"


def main() -> None:
    parser = argparse.ArgumentParser(description="生成DockPilot生产环境配置")
    parser.add_argument("--ldap-url", default=DEFAULT_LDAP_URL,
                        help=f"LDAP地址（默认：{DEFAULT_LDAP_URL}）")
    parser.add_argument("--ldap-bind-dn", default=DEFAULT_LDAP_BIND_DN,
                        help="LDAP服务账号DN（默认使用JCEC域配置）")
    parser.add_argument("--ldap-search-base", default=DEFAULT_LDAP_SEARCH_BASE,
                        help="LDAP用户搜索库（默认使用JCEC组织结构）")
    parser.add_argument("--ldap-bind-password", help="不建议写在命令历史；省略时安全输入")
    parser.add_argument("--start-tls", action="store_true")
    parser.add_argument("--session-https-only", action="store_true")
    parser.add_argument("--output", default=".env.dockpilot")
    args = parser.parse_args()
    ldap_password = args.ldap_bind_password or getpass.getpass("请输入已轮换的LDAP服务账号密码：")
    admin_password = secrets.token_urlsafe(24)
    session_secret = secrets.token_urlsafe(48)
    postgres_password = secrets.token_urlsafe(24)
    values = {
        "PRODUCTION_MODE": "true", "ADMIN_PASSWORD": admin_password,
        "SESSION_SECRET": session_secret, "SESSION_HTTPS_ONLY": str(args.session_https_only).lower(),
        "POSTGRES_DB": "protrans", "POSTGRES_USER": "protrans", "POSTGRES_PASSWORD": postgres_password,
        "DATABASE_URL": f"postgresql+psycopg://protrans:{quote(postgres_password, safe='')}@postgres:5432/protrans",
        "REDIS_URL": "redis://redis:6379/0", "TASK_QUEUE": "documents", "USE_INLINE_TASKS": "false",
        "LOCAL_AUTH": "false", "LDAP_URL": args.ldap_url, "LDAP_BIND_DN": args.ldap_bind_dn,
        "LDAP_BIND_PASSWORD": ldap_password, "LDAP_SEARCH_BASE": args.ldap_search_base,
        "LDAP_USER_ATTRIBUTE": "cn", "LDAP_MAIL_ATTRIBUTE": "mail", "LDAP_ADMIN_USERS": "wangheyao",
        "LDAP_START_TLS": str(args.start_tls).lower(), "LDAP_VALIDATE_CERT": "true",
        "RECYCLE_DAYS": "30", "MAX_UPLOAD_MB": "500", "USE_MOCK": "false",
    }
    validate_production_environment(values)
    path = Path(args.output)
    path.write_text("", encoding="utf-8")
    for key, value in values.items():
        set_key(path, key, value, quote_mode="always")
    path.chmod(0o600)
    print(f"已生成 {path}（权限0600）")
    print(f"管理员密码：{admin_password}")
    print("请立即存入企业密码管理工具；该密码不会再次显示。")


if __name__ == "__main__":
    main()
