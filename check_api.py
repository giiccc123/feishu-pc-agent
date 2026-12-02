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
    print("结果：凭证本身是有效的，但飞书用「平台策略」拒绝了这次访问。")
    print()
    print("注意：长连接能收到消息，说明 Secret 没填错。问题在应用状态或账号主体。")
    print()
    print("按顺序查，多数第一条就解决：")
    print("  1. 应用是否「已发布」")
    print("     开发者后台 → 版本管理与发布 → 状态必须显示「已发布」；")
    print("     只创建不发布的话，能收消息但调接口会被拒。")
    print("  2. 应用是否被停用")
    print("     开发者后台首页 → 应用卡片 → 右上角状态；停用就点启用。")
    print("  3. 权限改完有没有重新发布")
    print("     四个权限：im:message、im:message:send_as_bot、")
    print("              im:resource、im:resource:upload")
    print("     每次改权限都要重新创建并发布一个版本，旧版本不生效。")
    print("  4. 账号主体或企业管控")
    print("     - 飞书「个人版」对自建应用有平台策略限制，典型表现就是 21001；")
    print("       换成企业/团队（免费版也行）重新创建应用即可。")
    print("     - 企业管理员可能限制了自建应用的可调用范围。")
    print()
    print("以上都确认过还不行，把这份输出发给助手。")
else:
    print("结果：未预期的错误，把这份输出截图发给助手。")
