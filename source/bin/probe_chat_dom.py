#!/usr/bin/env python3
"""抖音聊天页 DOM 诊断（只读，不发送任何消息）。

抖音会改版，改版后自动回复的「读列表 / 切 tab / 开会话」经常先坏在这里。
这个脚本把关键结构打出来，方便定位。

关键事实（2026-10-26 实测）：
  * 抖音有**两套 tab 组件**：
      - 列表视图：`.semi-tabs-tab`（全部 / 朋友私信 / 陌生人私信 / 群消息）
      - 打开会话后：上面那套被 display:none，换成 `.sub-tab-item-*`
        （朋友私信 / 陌生人私信 / 群消息）
    点 tab 必须「只点可见的那个」，否则 Playwright 会一直等
    "element is not visible" 直到超时。
  * 会话列表是虚拟列表 + 懒加载，新开页面时容器在、行还没挂载，
    必须先等 `wait_conversation_list()` 就绪再操作。

用法：
    PLAYWRIGHT_BROWSERS_PATH=... venv/bin/python bin/probe_chat_dom.py
"""
import asyncio
import json
import sys
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
sys.path.insert(0, str(BASE / "app"))
sys.path.insert(0, str(BASE / "bin"))

import auto_reply as ar  # noqa: E402
from core.browser import (  # noqa: E402
    account_profile_name,
    get_persistent_browser_context,
)
from utils.config import get_app_settings, get_config, get_userData  # noqa: E402

TABS_JS = """() => {
    const out = [];
    for (const sel of ['#sub-app .semi-tabs-tab', '#sub-app [class*="sub-tab-item-"]']) {
        for (const el of document.querySelectorAll(sel)) {
            const r = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            out.push({
                family: sel.includes('sub-tab') ? 'sub' : 'bar',
                text: String(el.innerText || '').trim(),
                visible: r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden',
            });
        }
    }
    return out;
}"""

BACK_JS = """() => {
    const out = [];
    for (const el of document.querySelectorAll('#sub-app button, #sub-app [class*="back-"]')) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        const cs = getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden') continue;
        out.push({
            tag: el.tagName,
            cls: String(el.className || '').slice(0, 70),
            x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
        });
    }
    return out.slice(0, 10);
}"""


async def main():
    account = next((row for row in get_userData(force_reload=True) or [] if row.get("enabled", True)), None)
    if not account:
        print("没有启用的账号")
        return
    config = get_config(force_reload=True) or {}
    profile_root = (config.get("persistentBrowserProfiles") or {}).get("root")
    network_mode = str((get_app_settings(force_reload=True) or {}).get("douyin_network_mode") or "direct")
    playwright, context, _ = await get_persistent_browser_context(
        account_profile_name(account), root=profile_root, network_mode=network_mode
    )
    page = context.pages[0] if context.pages else await context.new_page()
    try:
        await page.goto(ar.CHAT_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        ready = await ar.wait_conversation_list(page, tries=20, interval=400, need_expanded=True)
        print(f"[1] 列表就绪 = {ready}")
        print("[2] 两套 tab:", json.dumps(await page.evaluate(TABS_JS), ensure_ascii=False))
        rows = await page.evaluate(ar._ROW_JS)
        print(f"[3] 当前 tab 行数 = {len(rows)}: {[r['name'] for r in rows[:6]]}")

        # 切到「群消息」
        if await ar._click_visible_tab(page, text=ar.GROUP_TAB_TEXT):
            await page.wait_for_timeout(2500)
            grows = await page.evaluate(ar._ROW_JS)
            print(f"[4] 群消息 tab 行数 = {len(grows)}: {[r['name'] for r in grows[:6]]}")
            await ar._click_visible_tab(page, index=0)
            await page.wait_for_timeout(1500)
        else:
            print("[4] 切群消息 tab 失败")

        # 打开一个会话，看 tab 栏怎么变
        if rows:
            await ar._click_row(page, rows[0]["name"])
            await page.wait_for_timeout(2500)
            print(f"[5] 打开「{rows[0]['name']}」后 tab:", json.dumps(await page.evaluate(TABS_JS), ensure_ascii=False))
            print("[6] back 候选:", json.dumps(await page.evaluate(BACK_JS), ensure_ascii=False))
    finally:
        try:
            await context.close()
        except Exception:
            pass
        try:
            await playwright.stop()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
