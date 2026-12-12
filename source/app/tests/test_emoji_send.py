"""表情发送（2026-12 私信改版新增的能力）。

改版后的输入框是 Slate 编辑器，表情面板是 ``.componentsemojiemojiPanel``，
里面的表情点一下就**立刻发出去**，不进输入框、也不经过 Enter。所以：

* 发消息的分支要靠「整条消息是不是 ``[名字]``」来判断，不能靠输入框。
* 确认发没发出去，只能看自己那边有没有多一条表情气泡 —— 输入框永远是空的。
"""
import asyncio
import unittest

from core import tasks


class FakeEmojiPage:
    """面板里有若干表情；点中就把气泡追加到自己的消息里。"""

    def __init__(self, names=("续火花", "比心", "在干嘛"), last_own=None):
        self.names = list(names)
        self.own = list(last_own or [])
        self.clicked = []
        self.trigger_clicks = 0
        self.panel_open = False
        self.next_server_id = 100

    def locator(self, selector):
        page = self

        class _Locator:
            @property
            def last(self):
                return self

            async def click(self, **kwargs):
                page.trigger_clicks += 1
                page.panel_open = True

            async def wait_for(self, **kwargs):
                if not page.panel_open:
                    raise AssertionError("panel was not opened before waiting")

        return _Locator()

    async def evaluate(self, script, arg=None):
        if "emojiEmojiItememojiItemDesc" in script and "names" in script:
            return list(self.names)
        if "emojiEmojiItememojiItem" in script:
            name = arg
            if name not in self.names:
                return None
            return {"x": 10.0, "y": 20.0, "label": name}
        if "MessageBoxContentisFromMe" in script:
            return {"lastOwn": None, "lastOwnAny": self.own[-1] if self.own else None,
                    "todayOwnTexts": []}
        if "send failure" in script or "failIcons" in script:
            return ""
        return ""

    mouse = None

    async def _click_emoji(self, x, y):
        # 点面板里的表情 = 立刻发一条表情消息
        self.next_server_id += 1
        self.own.append({
            "text": "[续火花]",
            "kind": "emoji",
            "id": str(self.next_server_id),
            "centerY": 900.0,
            "right": 1500.0,
        })


class FakeMouse:
    def __init__(self, page):
        self.page = page
        self.clicks = []

    async def click(self, x, y):
        self.clicks.append((x, y))
        await self.page._click_emoji(x, y)


def make_page(**kwargs):
    page = FakeEmojiPage(**kwargs)
    page.mouse = FakeMouse(page)
    return page


class EmojiTokenTests(unittest.TestCase):
    def test_a_bracketed_message_means_an_emoji(self):
        self.assertEqual("续火花", tasks.emoji_token_name("[续火花]"))
        self.assertEqual("比心", tasks.emoji_token_name(" [比心] "))

    def test_plain_text_is_not_an_emoji(self):
        self.assertEqual("", tasks.emoji_token_name("续火花(自动）"))
        self.assertEqual("", tasks.emoji_token_name("续火花"))
        self.assertEqual("", tasks.emoji_token_name("[续火花] 早上好"))
        self.assertEqual("", tasks.emoji_token_name(""))

    def test_zero_width_space_from_the_editor_does_not_block_it(self):
        self.assertEqual("续火花", tasks.emoji_token_name("[续火花]\u200b"))


class SendEmojiTests(unittest.IsolatedAsyncioTestCase):
    async def test_clicks_the_named_emoji_in_the_panel(self):
        page = make_page()
        label = await tasks.send_chat_emoji(page, "比心")
        self.assertEqual("比心", label)
        self.assertEqual(1, page.trigger_clicks)
        self.assertEqual([(10.0, 20.0)], page.mouse.clicks)

    async def test_unknown_emoji_raises_with_the_available_names(self):
        page = make_page()
        with self.assertRaises(RuntimeError) as ctx:
            await tasks.send_chat_emoji(page, "不存在的表情")
        self.assertIn("续火花", str(ctx.exception))
        self.assertEqual([], page.mouse.clicks)


class ConfirmEmojiSentTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_new_emoji_bubble_confirms_the_send(self):
        page = make_page(last_own=[{"text": "[比心]", "kind": "emoji", "id": "7",
                                    "centerY": 500.0, "right": 1500.0}])
        before = page.own[-1]
        await tasks.send_chat_emoji(page, "续火花")
        ok, detail = await tasks.confirm_emoji_sent(page, before_snapshot=before,
                                                    before_indicator="")
        self.assertTrue(ok, detail)
        self.assertIn("server id changed", detail)

    async def test_nothing_new_means_not_confirmed(self):
        page = make_page(last_own=[{"text": "[比心]", "kind": "emoji", "id": "7",
                                    "centerY": 500.0, "right": 1500.0}])
        before = page.own[-1]
        ok, detail = await tasks.confirm_emoji_sent(page, before_snapshot=before,
                                                    before_indicator="",
                                                    timeout_seconds=1)
        self.assertFalse(ok)
        self.assertIn("no new own emoji bubble", detail)


class DeliverEmojiTests(unittest.IsolatedAsyncioTestCase):
    async def test_falls_back_to_text_when_the_panel_lacks_the_emoji(self):
        class _Input:
            def __init__(self):
                self.typed = ""
                self.enters = 0

            async def click(self, **kwargs):
                return None

            async def press(self, keys, **kwargs):
                if keys == "Enter":
                    self.enters += 1

            async def press_sequentially(self, text, **kwargs):
                self.typed += text

            async def evaluate(self, script, arg=None):
                return self.typed

        page = make_page(names=("比心",))
        page.keyboard = type("K", (), {"press": staticmethod(lambda *a, **k: asyncio.sleep(0))})()
        chat_input = _Input()

        async def _confirm(*args, **kwargs):
            return True, "text fallback confirmed"

        original = tasks.confirm_message_sent
        tasks.confirm_message_sent = _confirm
        try:
            ok, detail = await tasks.deliver_emoji_message(
                page, chat_input, "续火花", before_indicator=""
            )
        finally:
            tasks.confirm_message_sent = original
        self.assertTrue(ok)
        self.assertEqual("text fallback confirmed", detail)
        self.assertEqual("续火花", chat_input.typed)
        self.assertEqual(1, chat_input.enters)


if __name__ == "__main__":
    unittest.main()
