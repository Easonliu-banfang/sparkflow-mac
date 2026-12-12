import requests
from utils.config import get_config

hitokotoApi = "https://v1.hitokoto.cn/"

allHitokotoTypes = {
    "动画": "a",
    "漫画": "b",
    "游戏": "c",
    "文学": "d",
    "原创": "e",
    "来自网络": "f",
    "其他": "g",
    "影视": "h",
    "诗词": "i",
    "哲学": "k",
    "抖机灵": "l",
}


def request_hitokoto():
    """请求一言 API 获取一句话。

    取不到时返回空串。以前返回 "[error] 无法获取一言内容"，而调用方是直接把它
    拼进要发出去的消息里的 —— 网络一抖，好友收到的就是这句报错。
    """
    try:
        config = get_config() or {}
    except Exception:
        config = {}

    api_url = hitokotoApi
    selected = config.get("hitokotoTypes") or []
    if isinstance(selected, str):
        selected = [selected]
    for name, code in allHitokotoTypes.items():
        if name not in selected:
            continue
        api_url += ("&" if "?" in api_url else "?") + f"c={code}"

    try:
        response = requests.get(api_url, timeout=10)
        response.raise_for_status()
        data = response.json()
    except Exception:
        return ""

    sentence = str(data.get("hitokoto") or "").strip()
    if not sentence:
        return ""
    the_from = str(data.get("from") or "").strip() or "未知来源"
    the_from_who = str(data.get("from_who") or "").strip() or "未知作者"
    return f"{sentence} —— {the_from} ({the_from_who})"
