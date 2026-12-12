"""输入框的两个真实行为，都来自 2026-12-05「续火花全部失败」那次。

抖音的编辑器（React 受控 contenteditable）有两个特点：

1. 空的时候不是真的空，而是一个零宽空格 ``\\u200b``；发完消息也会留一个。
2. 直接删 DOM 子节点清不干净 —— 模型里还有旧内容，下次渲染就填回来。

于是「输入框内容 == 要发的消息」这个校验永远不成立，而且失败后清不掉，
第二遍输入会叠成两行。这里用假的 locator 把这两个行为固定下来。
"""
import asyncio
import unittest

from core import tasks

ZWSP = "\u200b"


class FakeEditor:
    """Mimics the composer: keeps a zero-width space, survives DOM wipes."""

    def __init__(self, initial=ZWSP):
        self.model = initial
        self.selected_all = False

    # --- 读 ---
    async def evaluate(self, script, arg=None):
        # read_chat_input_text 的 JS 与 clear_chat_input 的 JS 都走这里。
        if "firstChild" in script:
            # DOM 清空：视图空了，但模型没变，下一次渲染会被填回来。
            self.view_cleared = True
            return None
        return self.model

    # --- 写 ---
    async def click(self, **kwargs):
        return None

    async def press(self, keys, **kwargs):
        if keys.lower().endswith("+a"):
            self.selected_all = True
        elif keys == "Backspace":
            if self.selected_all:
                self.model = ZWSP
                self.selected_all = False
            else:
                self.model = self.model[:-1] or ZWSP
        elif keys == "Enter":
            self.model = ZWSP

    async def press_sequentially(self, text, **kwargs):
        # 真实编辑器：已有内容后面接新内容，并补一个零宽空格。
        body = self.model.replace(ZWSP, "")
        self.model = (body + text if body else text) + ZWSP

    async def read(self):
        # 被 DOM 清空过的话，渲染把模型写回来。
        return self.model


class NormalizeMessageTextTests(unittest.TestCase):
    def test_invisible_chars_do_not_break_the_comparison(self):
        self.assertEqual("续火花(自动）", tasks._normalize_message_text("续火花(自动）" + ZWSP))
        self.assertEqual("续火花", tasks._normalize_message_text("\ufeff续火花"))
        self.assertEqual("", tasks._normalize_message_text(ZWSP))

    def test_a_duplicated_box_is_still_a_mismatch(self):
        doubled = f"续火花{ZWSP}\n续火花{ZWSP}"
        self.assertEqual(f"续火花\n续火花", tasks._normalize_message_text(doubled))


class TypeIntoChatTests(unittest.TestCase):
    def test_typing_matches_even_though_the_editor_appends_a_zero_width_space(self):
        editor = FakeEditor()
        asyncio.run(tasks.type_into_chat(None, editor, "续火花", expect="续火花"))
        self.assertEqual("续火花" + ZWSP, editor.model)

    def test_clear_uses_real_keys_and_reports_success(self):
        editor = FakeEditor(initial="旧草稿" + ZWSP)
        ok = asyncio.run(tasks.clear_chat_input(editor))
        self.assertTrue(ok)
        self.assertEqual(ZWSP, editor.model)

    def test_a_leftover_draft_is_cleared_before_typing(self):
        """上次失败留下的草稿必须先清掉，否则会叠成两行。"""
        editor = FakeEditor(initial="续火花" + ZWSP)
        asyncio.run(tasks.type_into_chat(None, editor, "续火花", expect="续火花"))
        self.assertEqual("续火花" + ZWSP, editor.model)
        self.assertNotIn("\n", editor.model)


class SendConfirmationEmptinessTests(unittest.TestCase):
    def test_an_editor_holding_only_zero_width_space_counts_as_empty(self):
        """发完之后输入框里只剩 \\u200b，不能被当成「还有内容」判失败。"""
        self.assertFalse(tasks._normalize_message_text(ZWSP))
        self.assertTrue(bool(ZWSP))  # 原始值非空 —— 这就是当初的坑


if __name__ == "__main__":
    unittest.main()
