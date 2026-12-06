# -*- coding: utf-8 -*-
"""把 Cookie-Editor 导出的数组格式转换为 biliup 需要的结构。

biliup 期望：
{
  "cookie_info": {"cookies": [{"name":..., "value":...}, ...]},
  "token_info": {...}   # 可选
}
Cookie-Editor 导出的是纯数组 [{name, value, domain, ...}, ...]

用法：
    uv run python tools/cookie_convert.py ~/.bilibili/cookies.json
    uv run python tools/cookie_convert.py ~/.bilibili/cookies.json -o ~/.bilibili/cookies.biliup.json
"""

import argparse
import json
import sys
from pathlib import Path

# biliup 登录态必需字段，缺任何一个都会导致投稿失败
REQUIRED = ("SESSDATA", "bili_jct", "DedeUserID", "buvid3")


def convert(src: Path, dst: Path) -> None:
    raw = json.loads(src.read_text(encoding="utf-8"))

    # 已经是 biliup 格式，直接复制
    if isinstance(raw, dict) and "cookie_info" in raw:
        print(f"源文件已是 biliup 格式，无需转换 → {dst}")
        if src != dst:
            dst.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        return

    if not isinstance(raw, list):
        raise SystemExit(f"不支持的格式：顶层是 {type(raw).__name__}，既不是数组也不是 biliup 结构")

    cookies = [
        {"name": c["name"], "value": c["value"]}
        for c in raw
        if isinstance(c, dict) and "name" in c and "value" in c
    ]

    names = {c["name"] for c in cookies}
    missing = [n for n in REQUIRED if n not in names]
    if missing:
        raise SystemExit(f"缺少必需字段：{missing}\n请确认 cookie 是登录 B 站后完整导出的")

    out = {
        "cookie_info": {"cookies": cookies},
        "token_info": {},
    }
    dst.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    dst.chmod(0o600)  # 登录态等同密码，收紧权限

    print(f"✓ 已转换 {len(cookies)} 条 cookie → {dst}")
    print(f"  权限已设为 600")
    print(f"  必需字段校验通过：{', '.join(REQUIRED)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Cookie-Editor → biliup 格式转换")
    ap.add_argument("src", type=Path, help="源 cookies.json")
    ap.add_argument("-o", "--output", type=Path, help="输出路径（默认原地覆盖）")
    args = ap.parse_args()

    src = args.src.expanduser()
    if not src.exists():
        raise SystemExit(f"文件不存在：{src}")
    dst = (args.output or src).expanduser()

    if dst == src:
        bak = src.with_suffix(".json.bak")
        bak.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        bak.chmod(0o600)
        print(f"原文件已备份 → {bak}")

    convert(src, dst)


if __name__ == "__main__":
    sys.exit(main())
