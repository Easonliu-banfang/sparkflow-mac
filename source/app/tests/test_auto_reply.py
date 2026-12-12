import sys
import unittest
from pathlib import Path

BASE = Path.home() / "Library" / "Application Support" / "DouYinSparkFlow"
sys.path.insert(0, str(BASE / "app"))
sys.path.insert(0, str(BASE / "bin"))

import auto_reply  # noqa: E402


def config(**overrides):
    settings = dict(auto_reply.DEFAULTS)
    settings.update(overrides)
    return settings


PEER = [{"kind": "me", "text": "今天来补个火花"}, {"kind": "peer", "text": "哈哈哈你这天天打卡"}]
ONLY_ME = [{"kind": "peer", "text": "在吗"}, {"kind": "me", "text": "在的"}]


class DecideTests(unittest.TestCase):
    def test_replies_when_last_message_is_from_peer(self):
        should, reason, text = auto_reply.decide(config(), {}, "好友A", PEER, set())
        self.assertTrue(should, reason)
        self.assertEqual("哈哈哈你这天天打卡", text)

    def test_skips_when_last_message_is_mine(self):
        should, reason, _ = auto_reply.decide(config(), {}, "好友A", ONLY_ME, set())
        self.assertFalse(should)
        self.assertIn("之后没有新消息", reason)

    def test_skips_already_replied_message(self):
        state = {"好友A": {"toMessage": auto_reply.digest("哈哈哈你这天天打卡")}}
        should, reason, _ = auto_reply.decide(config(), state, "好友A", PEER, set())
        self.assertFalse(should)
        self.assertIn("已经回过", reason)

    def test_skips_non_text_placeholder(self):
        messages = [{"kind": "peer", "text": "你收到一条新类型消息，请打开抖音app查看"}]
        should, reason, _ = auto_reply.decide(config(), {}, "侠", messages, set())
        self.assertFalse(should)
        self.assertIn("没有文本消息", reason)

    def test_skips_ignore_keywords(self):
        messages = [{"kind": "peer", "text": "能借我五百吗，下周还你"}]
        should, reason, _ = auto_reply.decide(config(), {}, "侠", messages, set())
        self.assertFalse(should)
        self.assertIn("关键词", reason)

    def test_friends_scope_skips_groups_until_enabled(self):
        groups = {"测试群A"}
        messages = [{"kind": "peer", "text": "冒个泡～"}]
        should, reason, _ = auto_reply.decide(config(scope="friends"), {}, "测试群A", messages, groups)
        self.assertFalse(should)
        self.assertIn("范围", reason)

        should, _, _ = auto_reply.decide(config(scope="both"), {}, "测试群A", messages, groups)
        self.assertTrue(should, "scope=both 时群聊应当允许")

    def test_target_whitelist_limits_conversations(self):
        should, reason, _ = auto_reply.decide(config(targets=["侠"]), {}, "好友A", PEER, set())
        self.assertFalse(should)
        self.assertIn("名单", reason)

    def test_no_daily_cap(self):
        # 上限已取消：即使今天已经回了很多条，仍然继续回
        state = {"_daily": {"date": auto_reply.today(), "count": 9999}}
        should, reason, _ = auto_reply.decide(config(), state, "好友A", PEER, set())
        self.assertTrue(should, reason)


class ReplyFormatTests(unittest.TestCase):
    def test_clean_reply_strips_quotes_newlines_and_links(self):
        value = auto_reply.clean_reply('“好的呀\n明天见 https://example.com/x”', 60)
        self.assertEqual("好的呀 明天见", value)

    def test_clean_reply_truncates(self):
        value = auto_reply.clean_reply("一" * 100, 20)
        self.assertEqual(20, len(value))

    def test_build_messages_marks_roles_and_injects_prompt(self):
        messages = auto_reply.build_messages(config(maxChars=30), "侠", PEER)
        self.assertEqual("system", messages[0]["role"])
        self.assertIn("30", messages[0]["content"])
        self.assertIn("我（机主）：今天来补个火花", messages[1]["content"])
        self.assertIn("对方：哈哈哈你这天天打卡", messages[1]["content"])


class ContextWindowTests(unittest.TestCase):
    def test_context_uses_last_50_messages(self):
        messages = []
        for index in range(80):
            messages.append({"kind": "me" if index % 2 else "peer", "text": f"消息{index}"})
        built = auto_reply.build_messages(config(historyMessages=50), "侠", messages)
        prompt = built[1]["content"]
        self.assertNotIn("消息29", prompt)
        self.assertIn("消息30", prompt)
        self.assertIn("消息79", prompt)


    def test_group_context_marks_members(self):
        messages = [
            {"kind": "peer", "text": "在吗", "sender": "小王"},
            {"kind": "me", "text": "在"},
            {"kind": "peer", "text": "帮我看看这个", "sender": ""},
        ]
        built = auto_reply.build_messages(config(), "测试群A", messages, is_group=True)
        prompt = built[1]["content"]
        self.assertIn("群聊", prompt)
        self.assertIn("群成员小王：在吗", prompt)
        self.assertIn("我（机主）：在", prompt)
        # 语境标签：我最后一次发言之后的第一句标「接着你说的」
        self.assertIn("群成员（接着你说的）：帮我看看这个", prompt)


class MergeWindowTests(unittest.TestCase):
    def test_merge_uses_overlap(self):
        older = [
            {"kind": "peer", "text": "a"},
            {"kind": "me", "text": "b"},
            {"kind": "peer", "text": "c"},
        ]
        newer = [
            {"kind": "peer", "text": "c"},
            {"kind": "me", "text": "d"},
        ]
        merged = auto_reply._merge_windows(older, newer)
        self.assertEqual([item["text"] for item in merged], ["a", "b", "c", "d"])

    def test_merge_without_overlap_keeps_both(self):
        merged = auto_reply._merge_windows(
            [{"kind": "peer", "text": "旧"}],
            [{"kind": "me", "text": "新"}],
        )
        self.assertEqual([item["text"] for item in merged], ["旧", "新"])


class SignatureTests(unittest.TestCase):
    def test_signature_is_appended_on_new_line(self):
        value = auto_reply.finalize_reply(config(signature="（AI 内测）"), "好的呀")
        self.assertEqual("好的呀\n（AI 内测）", value)

    def test_empty_signature_keeps_reply(self):
        self.assertEqual("好的呀", auto_reply.finalize_reply(config(signature=""), "好的呀"))

    def test_signature_not_duplicated(self):
        value = auto_reply.finalize_reply(config(signature="（AI 内测）"), "好的呀\n（AI 内测）")
        self.assertEqual("好的呀\n（AI 内测）", value)


class ModelProfileTests(unittest.TestCase):
    def test_sensenova_uses_compact_prompt_and_small_context(self):
        cfg = config(model="sensenova-6.8-flash-lite")
        self.assertEqual({"context": 10}, auto_reply.model_profile("sensenova-6.8-flash-lite"))
        messages = []
        for index in range(30):
            messages.append({"kind": "peer" if index % 2 == 0 else "me", "text": f"消息{index}"})
        built = auto_reply.build_messages(cfg, "测试", messages)
        prompt = built[1]["content"]
        # 上下文只取 10 条
        self.assertNotIn("消息19", prompt)
        self.assertIn("消息20", prompt)
        self.assertIn("消息29", prompt)
        # 系统提示词只剩第一句，避免推理吃光预算
        self.assertTrue(built[0]["content"].endswith("。"))
        self.assertLessEqual(len(built[0]["content"]), 40)

    def test_other_models_keep_full_prompt(self):
        built = auto_reply.build_messages(config(model="deepseek-v4-flash"), "测试", [{"kind": "peer", "text": "在吗"}])
        self.assertNotIn("{maxChars}", built[0]["content"])
        self.assertGreater(len(built[0]["content"]), 40)
        self.assertEqual({}, auto_reply.model_profile("deepseek-v4-flash"))


class PendingMessageTests(unittest.TestCase):
    def test_reply_to_text_before_trailing_sticker(self):
        # 最后一条是表情（无文本），应当往前找到真正的文字消息
        messages = [
            {"kind": "me", "text": "在的"},
            {"kind": "peer", "text": "晚上吃啥"},
            {"kind": "peer", "text": "[表情]"},
        ]
        should, reason, text = auto_reply.decide(config(), {}, "测试", messages, set())
        self.assertTrue(should, reason)
        self.assertEqual("晚上吃啥", text)

    def test_skip_when_only_stickers_after_my_message(self):
        messages = [
            {"kind": "me", "text": "在的"},
            {"kind": "peer", "text": "[表情]"},
            {"kind": "peer", "text": ""},
        ]
        should, reason, _ = auto_reply.decide(config(), {}, "测试", messages, set())
        self.assertFalse(should)
        self.assertIn("之后没有文本消息", reason)

    def test_skip_when_nothing_after_my_message(self):
        messages = [
            {"kind": "peer", "text": "在吗"},
            {"kind": "me", "text": "在的"},
        ]
        should, reason, _ = auto_reply.decide(config(), {}, "测试", messages, set())
        self.assertFalse(should)
        self.assertIn("之后没有新消息", reason)

    def test_already_replied_text_is_skipped(self):
        messages = [
            {"kind": "me", "text": "好的"},
            {"kind": "peer", "text": "谢谢"},
        ]
        state = {"测试": {"toMessage": auto_reply.digest("谢谢")}}
        should, reason, _ = auto_reply.decide(config(), state, "测试", messages, set())
        self.assertFalse(should)
        self.assertIn("已经回过", reason)


class ReplyPlanTests(unittest.TestCase):
    def test_parses_json_array_with_to(self):
        # 引用功能已整体移除：模型就算多返回 quote 字段也会被忽略。
        raw = '[{"to": "小王", "text": "好呀", "quote": "在吗"}, {"to": "", "text": "收到"}]'
        plan = auto_reply.parse_reply_plan(raw, config())
        self.assertEqual(2, len(plan))
        self.assertEqual("小王", plan[0]["to"])
        self.assertEqual("好呀", plan[0]["text"])
        self.assertNotIn("quote", plan[0])
        self.assertEqual("", plan[1]["to"])

    def test_strips_json_fence(self):
        raw = '```json\n[{"to":"", "text":"哈哈"}]\n```'
        plan = auto_reply.parse_reply_plan(raw, config())
        self.assertEqual(1, len(plan))
        self.assertEqual("哈哈", plan[0]["text"])

    def test_fallback_to_single_on_garbage(self):
        plan = auto_reply.parse_reply_plan("好的呀，我看看", config())
        self.assertEqual(1, len(plan))
        self.assertEqual("好的呀，我看看", plan[0]["text"])
        self.assertEqual("", plan[0]["to"])

    def test_caps_to_max_replies(self):
        raw = "[" + ",".join('{"to":"", "text":"m%d"}' % i for i in range(10)) + "]"
        plan = auto_reply.parse_reply_plan(raw, config(maxReplies=3))
        self.assertEqual(3, len(plan))

    def test_single_reply_when_multi_disabled(self):
        raw = '[{"to":"", "text":"a"}, {"to":"小王", "text":"b"}]'
        plan = auto_reply.parse_reply_plan(raw, config(multiReply=False))
        self.assertEqual(1, len(plan))
        self.assertEqual("a", plan[0]["text"])

    def test_dedup_identical_text(self):
        raw = '[{"to":"", "text":"一样"}, {"to":"小王", "text":"一样"}]'
        plan = auto_reply.parse_reply_plan(raw, config())
        self.assertEqual(1, len(plan))

    def test_clean_and_signature_applied(self):
        cfg = config(signature="（AI）")
        # 末尾引号应被清掉、签名追加在换行后
        plan = auto_reply.parse_reply_plan('[{"to":"", "text":"“好的”"}]', cfg)
        self.assertEqual("好的\n（AI）", plan[0]["text"])
        # 链接应被清掉
        plan2 = auto_reply.parse_reply_plan('[{"to":"", "text":"好的呀 https://x.com"}]', cfg)
        self.assertEqual("好的呀\n（AI）", plan2[0]["text"])

    def test_empty_returns_empty(self):
        self.assertEqual([], auto_reply.parse_reply_plan("", config()))


class PerConversationPromptTests(unittest.TestCase):
    def test_global_prompt_used_by_default(self):
        cfg = config(systemPrompt="全局话术")
        self.assertEqual("全局话术", auto_reply.resolve_system_prompt(cfg, "张三", False))

    def test_type_default_beats_global(self):
        cfg = config(systemPrompt="全局话术", groupSystemPrompt="群聊话术")
        self.assertEqual("群聊话术", auto_reply.resolve_system_prompt(cfg, "某群", True))
        self.assertEqual("全局话术", auto_reply.resolve_system_prompt(cfg, "张三", False))

    def test_friend_type_default_beats_global(self):
        cfg = config(systemPrompt="全局话术", friendSystemPrompt="私信话术")
        self.assertEqual("私信话术", auto_reply.resolve_system_prompt(cfg, "张三", False))

    def test_conversation_override_wins(self):
        cfg = config(
            systemPrompt="全局话术",
            groupSystemPrompt="群聊话术",
            groupPrompts={"某群": {"systemPrompt": "这个群专用"}},
        )
        self.assertEqual("这个群专用", auto_reply.resolve_system_prompt(cfg, "某群", True))
        # 另一个群仍然走类型默认
        self.assertEqual("群聊话术", auto_reply.resolve_system_prompt(cfg, "别的群", True))

    def test_friend_and_group_buckets_are_separate(self):
        cfg = config(
            systemPrompt="全局",
            friendPrompts={"同名": {"systemPrompt": "这是私信"}},
            groupPrompts={"同名": {"systemPrompt": "这是群"}},
        )
        self.assertEqual("这是私信", auto_reply.resolve_system_prompt(cfg, "同名", False))
        self.assertEqual("这是群", auto_reply.resolve_system_prompt(cfg, "同名", True))

    def test_base_placeholder_inherits_parent(self):
        cfg = config(
            systemPrompt="全局话术",
            groupSystemPrompt="群聊话术",
            groupPrompts={"某群": {"systemPrompt": "{{base}}\n额外要求：别发链接"}},
        )
        value = auto_reply.resolve_system_prompt(cfg, "某群", True)
        self.assertIn("群聊话术", value)
        self.assertIn("别发链接", value)

    def test_empty_override_falls_back_to_type_default(self):
        cfg = config(
            systemPrompt="全局",
            groupSystemPrompt="群聊话术",
            groupPrompts={"某群": {"systemPrompt": "  "}},
        )
        self.assertEqual("群聊话术", auto_reply.resolve_system_prompt(cfg, "某群", True))

    def test_build_messages_uses_resolved_prompt(self):
        cfg = config(
            systemPrompt="全局话术",
            groupPrompts={"某群": {"systemPrompt": "这个群专用"}},
        )
        built = auto_reply.build_messages(cfg, "某群", PEER, is_group=True)
        self.assertEqual("这个群专用", built[0]["content"])

    def test_build_messages_falls_back_to_global(self):
        built = auto_reply.build_messages(config(systemPrompt="全局话术"), "张三", PEER)
        self.assertEqual("全局话术", built[0]["content"])


if __name__ == "__main__":
    unittest.main()
