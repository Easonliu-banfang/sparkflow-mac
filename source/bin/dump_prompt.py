#!/usr/bin/env python3
"""把「AI 实际收到的内容」和「AI 实际返回的内容」原样打出来（只读，不发送）。

用法：
    dump_prompt.py --list                 列出所有会话
    dump_prompt.py --name "群名"           只看这条会话的提示词（不调模型）
    dump_prompt.py --name "群名" --call    同时真的调一次模型，打印原始返回
    dump_prompt.py --first-group --call   自动挑第一个群
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
sys.path.insert(0, str(BASE / "app"))
sys.path.insert(0, str(BASE / "bin"))

import auto_reply as ar  # noqa: E402
from core.browser import account_profile_name, get_persistent_browser_context  # noqa: E402
from utils.config import get_app_settings, get_config, get_userData  # noqa: E402


def rule(title=""):
    print("\n" + "=" * 78)
    if title:
        print(title)
        print("=" * 78)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--name", default="")
    parser.add_argument("--first-group", action="store_true")
    parser.add_argument("--call", action="store_true", help="真的调用一次模型")
    parser.add_argument("--want", type=int, default=0, help="读多少条历史")
    args = parser.parse_args()

    cfg = ar.settings()
    account = next((r for r in get_userData(force_reload=True) or [] if r.get("enabled", True)), None)
    if not account:
        print("没有启用的账号")
        return
    config = get_config(force_reload=True) or {}
    profile_root = (config.get("persistentBrowserProfiles") or {}).get("root")
    mode = str((get_app_settings(force_reload=True) or {}).get("douyin_network_mode") or "direct")

    pw, ctx, _ = await get_persistent_browser_context(
        account_profile_name(account), root=profile_root, network_mode=mode
    )
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    try:
        await page.goto(ar.CHAT_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        await ar.wait_conversation_list(page, tries=20, interval=400, need_expanded=True)
        await ar._click_visible_tab(page, text="群消息")
        await page.wait_for_timeout(2500)
        groups = [r["name"] for r in await page.evaluate(ar._ROW_JS)]
        await ar._click_visible_tab(page, text="朋友私信")
        await page.wait_for_timeout(2000)
        friends = [r["name"] for r in await page.evaluate(ar._ROW_JS)]

        if args.list:
            print("群聊:", groups)
            print("好友:", friends[:12])
            return

        name = args.name or (groups[0] if args.first_group and groups else "")
        if not name:
            print("请用 --name 指定会话，或用 --first-group")
            return
        is_group = name in groups
        await ar.open_conversation(page, name, is_group=is_group)
        await page.wait_for_timeout(3000)
        messages = await ar.read_messages(page, want=args.want or None)

        rule(f"会话：{name}（{'群聊' if is_group else '私聊'}）")
        print("读到的消息（处理后）：")
        for m in messages:
            if m["kind"] not in {"peer", "me"}:
                continue
            who = "我" if m["kind"] == "me" else (m.get("sender") or "对方")
            mark = "  ← @我" if m.get("mentioned") else ""
            print(f"  [{who}] {m['text'][:60]}{mark}")

        rule("AI 实际收到的完整请求（messages）")
        base = ar.build_messages(cfg, name, messages, is_group=is_group)
        base = base + [{"role": "user", "content": ar.build_reply_plan_instruction(cfg, is_group)}]
        for item in base:
            print(f"\n--- role={item['role']} ---")
            print(item["content"])

        rule("模型与参数")
        print("model =", cfg.get("model"), "| baseUrl =", cfg.get("baseUrl"))
        print("maxChars =", cfg.get("maxChars"), "| maxTokens =", cfg.get("maxTokens"),
              "| multiReply =", cfg.get("multiReply"), "| 只在被@时回 =", cfg.get("replyOnlyWhenMentioned"))

        if args.call:
            rule("AI 实际返回（原始 content）")
            payload = ar.apply_model_flags(
                str(cfg.get("model") or ""),
                {
                    "model": cfg.get("model"),
                    "messages": base,
                    "temperature": 0.7,
                    "max_tokens": int(cfg.get("maxTokens") or 400),
                },
            )
            data = await ar._call_model(cfg, payload)
            message = (data.get("choices") or [{}])[0].get("message") or {}
            print("原始 content:")
            print(message.get("content"))
            reasoning = message.get("reasoning") or message.get("reasoning_content")
            if reasoning:
                print("\n（模型还输出了推理，前 300 字）")
                print(str(reasoning)[:300])
            print("\n解析成回复计划后:")
            print(json.dumps(ar.parse_reply_plan(str(message.get("content") or ""), cfg, is_group=is_group),
                             ensure_ascii=False, indent=1))
        print("\n（全程只读，未发送任何消息）")
    finally:
        try:
            await ctx.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
