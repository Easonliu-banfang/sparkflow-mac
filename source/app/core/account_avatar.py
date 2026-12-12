"""抓「账号本人」的头像 URL（只读，不改页面、不发请求）。

创作者中心的头部有账号头像。这里不写死 class（抖音的类名带哈希，改版就失效），
改用两条线索取第一张可信的图：

  1. 先找带「抖音号：」文本的身份卡，向上 6 层找头像尺寸的 img
  2. 再退回页头区域（top < 160）最靠上的一张头像尺寸 img

抓不到就返回空串，调用方忽略即可——头像只是展示，不该影响发送/巡查。

存进 ``usersData.json`` 的 ``account_avatar``（原图 URL），网页侧统一走
``/media/avatar`` 代理并按 URL 缓存到 ``state/avatars``，所以抖音的图片域名
挂了也不影响已缓存的头像。
"""

from __future__ import annotations

from datetime import datetime, timezone

# 头像尺寸区间：太小是图标，太大是横幅/封面
_AVATAR_JS = r"""(arg) => {
  const AVATAR_HOST = /(douyinpic\.com|byteimg\.com|douyin\.com)/;
  const urlOf = (el) => {
    if (el.tagName === "IMG") {
      const src = el.currentSrc || el.src || "";
      return /^https?:\/\//.test(src) ? src : "";
    }
    const bg = getComputedStyle(el).backgroundImage || "";
    const m = bg.match(/url\(["']?(https?:[^"')]+)["']?\)/);
    return m ? m[1] : "";
  };
  const vw = window.innerWidth || document.documentElement.clientWidth || 0;
  const vh = window.innerHeight || document.documentElement.clientHeight || 0;

  // 右上角本人头像：位置在视口右上方、尺寸像头像。
  // 会话列表在左侧，用水平位置直接排除掉，避免抓到好友头像。
  let best = "", bestScore = -1;
  for (const el of document.querySelectorAll("img, div, span, a")) {
    const src = urlOf(el);
    if (!src) continue;
    if (!/(douyinpic|byteimg)/.test(src)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 16 || r.height < 16 || r.width > 96 || r.height > 96) continue;
    if (r.top > 170 || r.top < 0) continue;
    if (r.left < vw * 0.55) continue;
    const score = r.left + r.width;   // 越靠右越可能是顶栏那张
    if (score > bestScore) { bestScore = score; best = src; }
  }
  if (best) return best;

  // 兜底：身份卡（含「抖音号：」）里同块的头像
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    if (!/抖音号[：:]/.test(String(node.textContent || ""))) continue;
    let el = node.parentElement;
    for (let depth = 0; depth < 6 && el; depth += 1) {
      for (const img of el.querySelectorAll("img")) {
        const src = urlOf(img);
        if (src) return src;
      }
      el = el.parentElement;
    }
  }
  return "";
}"""


async def capture(page, expected_name: str = "") -> str:
    """从当前页面取账号头像 URL；失败返回空串。

    ``expected_name`` 给了的话，兜底那张图附近必须出现这个昵称，
    否则宁可不取——抓错头像比没有头像更糟糕。
    """
    try:
        url = await page.evaluate(_AVATAR_JS, {"expectedName": expected_name or ""})
    except Exception:  # noqa: BLE001 - 抓头像失败不能影响发送/巡查
        return ""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    return url


def _find_account(accounts, user):
    """按 account_ref → unique_id → 唯一昵称 匹配，和别处的主键规则一致。"""
    ref = str(user.get("account_ref") or "").strip()
    if ref:
        for row in accounts:
            if str(row.get("account_ref") or "").strip() == ref:
                return row
    uid = str(user.get("unique_id") or "").strip()
    if uid:
        for row in accounts:
            if str(row.get("unique_id") or "").strip() == uid:
                return row
    name = str(user.get("username") or "").strip()
    if name:
        hits = [row for row in accounts if str(row.get("username") or "").strip() == name]
        if len(hits) == 1:
            return hits[0]
    return None


def persist(user, url) -> bool:
    """把头像 URL 写进 usersData（值没变就不写，避免每次发送都重写文件）。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return False
    try:
        from utils.config import update_user_data
    except Exception:  # noqa: BLE001
        return False

    changed = {"value": False}

    def mutate(accounts):
        matched = _find_account(accounts, user)
        if matched is None:
            return None, False
        if str(matched.get("account_avatar") or "") == url:
            return matched, False
        matched["account_avatar"] = url
        matched["account_avatar_updated_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        changed["value"] = True
        return matched, True

    try:
        update_user_data(mutate, force_reload=True)
    except Exception:  # noqa: BLE001 - 写盘失败只记日志，不影响主流程
        return False
    return changed["value"]
