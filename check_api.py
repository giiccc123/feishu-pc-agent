import json
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

app_id = os.getenv("FEISHU_APP_ID", "").strip()
app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()

print("=" * 46)
print(" 配置自检")
print("=" * 46)
print(f"App ID     : {app_id or '(空)'}")
if app_secret:
    print(f"App Secret : {app_secret[:4]}...{app_secret[-4:]}  (长度 {len(app_secret)})")
else:
    print("App Secret : (空)")
print()

if not app_id or not app_secret:
    print("配置不完整，请先运行「安装并配置.bat」。")
    raise SystemExit(1)

print("正在向飞书申请访问令牌…")
try:
    resp = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=20,
    )
except Exception as exc:
    print(f"网络请求失败：{exc}")
    raise SystemExit(1)

print(f"HTTP {resp.status_code}")
try:
    data = resp.json()
except Exception:
    print(resp.text[:500])
    raise SystemExit(1)

print(json.dumps(data, ensure_ascii=False, indent=2))
print()

code = data.get("code")
if code == 0:
    print("结果：凭证有效，令牌申请成功。")
    print("如果程序里仍然报错，把这份输出截图发给助手。")
elif code in (10014, 10003):
    print("结果：App ID 和 App Secret 不匹配。")
    print("请回到开发者后台「凭证与基础信息」，重新复制这两项。")
elif code == 21001:
    print("结果：凭证本身可能是对的，但飞书以「平台策略」为由拒绝。")
    print("这通常和账号主体有关（未认证企业 / 个人版）。")
    print("请把这份输出截图发给助手。")
else:
    print("结果：未预期的错误，把这份输出截图发给助手。")
