"""``config.py`` 的新字段解析：白名单、群规则、阈值、报错可读性。"""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis_adapter.config import load_config
from jarvis_adapter.router import BehaviorConfig, GroupRule


def write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(content, encoding="utf-8")
    return p


class TestAllowLists:
    def test_allow_from_parsed_as_tuple(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(
                tmp_path,
                '[core.behavior]\nallow_from = ["123456", "789012"]\n',
            ),
            env={},
        )
        assert cfg.core.behavior.allow_from == ("123456", "789012")
        assert isinstance(cfg.core.behavior.allow_from, tuple)

    def test_deny_from_parsed(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(tmp_path, '[core.behavior]\ndeny_from = ["999"]\n'), env={}
        )
        assert cfg.core.behavior.deny_from == ("999",)

    def test_integer_ids_normalized(self, tmp_path: Path) -> None:
        """TOML 里 QQ 号写整数很自然，比较时必须和字符串同形。"""
        cfg = load_config(
            write_toml(tmp_path, "[core.behavior]\nallow_from = [123456]\n"), env={}
        )
        assert cfg.core.behavior.allow_from == ("123456",)

    def test_empty_array_is_empty_tuple(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(tmp_path, "[core.behavior]\nallow_from = []\n"), env={}
        )
        assert cfg.core.behavior.allow_from == ()

    def test_allow_from_from_env(self) -> None:
        """环境变量只能给字符串，逗号分隔要认。"""
        cfg = load_config(
            None,
            env={"jarvis_adapter__CORE__BEHAVIOR__ALLOW_FROM": "111,222 333"},
        )
        assert cfg.core.behavior.allow_from == ("111", "222", "333")

    def test_bad_element_reports_key(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc:
            load_config(
                write_toml(tmp_path, '[core.behavior]\nallow_from = [["nested"]]\n'),
                env={},
            )
        assert "allow_from" in str(exc.value)


class TestGroupRules:
    def test_nested_table_parsed(self, tmp_path: Path) -> None:
        """``[core.behavior.group_rules."-123"]`` 解析成嵌套 dict，要转成 GroupRule。"""
        cfg = load_config(
            write_toml(
                tmp_path,
                '[core.behavior.group_rules."-1001234567890"]\n'
                "enabled = true\n"
                "require_mention = true\n"
                "\n"
                '[core.behavior.group_rules."-1009876543210"]\n'
                "enabled = false\n",
            ),
            env={},
        )
        rules = cfg.core.behavior.group_rules
        assert set(rules) == {"-1001234567890", "-1009876543210"}
        assert rules["-1001234567890"] == GroupRule(enabled=True, require_mention=True)
        assert rules["-1009876543210"] == GroupRule(enabled=False)
        # require_mention 缺省 = True（保守）
        assert rules["-1009876543210"].require_mention is True

    def test_disabled_group_kept_with_enabled_false(self, tmp_path: Path) -> None:
        """禁用的群仍在表里（enabled=False），而不是被删掉。

        删掉的话，它会退回 default_group_rule —— 而默认是「启用」，
        于是 `enabled = false` 反而把它启用了。
        """
        cfg = load_config(
            write_toml(
                tmp_path, '[core.behavior.group_rules."-1"]\nenabled = false\n'
            ),
            env={},
        )
        assert "-1" in cfg.core.behavior.group_rules
        assert cfg.core.behavior.group_rules["-1"].enabled is False

    def test_require_mention_false(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(
                tmp_path,
                '[core.behavior.group_rules."g1"]\nrequire_mention = false\n',
            ),
            env={},
        )
        assert cfg.core.behavior.group_rules["g1"].require_mention is False

    def test_unknown_key_names_group_and_key(self, tmp_path: Path) -> None:
        """拼错一个字母要立刻报出是哪个群、哪个键。"""
        with pytest.raises(ValueError) as exc:
            load_config(
                write_toml(
                    tmp_path,
                    '[core.behavior.group_rules."-999"]\nrequire_mentions = false\n',
                ),
                env={},
            )
        msg = str(exc.value)
        assert "-999" in msg
        assert "require_mentions" in msg

    def test_bad_group_value(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc:
            load_config(
                write_toml(
                    tmp_path, '[core.behavior.group_rules."-1"]\nenabled = "maybe"\n'
                ),
                env={},
            )
        assert "-1" in str(exc.value)

    def test_group_rules_not_a_table(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, '[core.behavior]\ngroup_rules = "nope"\n'), env={}
            )

    def test_group_rule_not_a_table(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(
                    tmp_path, '[core.behavior.group_rules]\n"-1" = "nope"\n'
                ),
                env={},
            )


class TestThreshold:
    def test_loop_guard_threshold_parsed(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(tmp_path, "[core.behavior]\nloop_guard_threshold = 5\n"), env={}
        )
        assert cfg.core.behavior.loop_guard_threshold == 5

    def test_zero_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            load_config(
                write_toml(tmp_path, "[core.behavior]\nloop_guard_threshold = 0\n"),
                env={},
            )

    def test_from_env(self) -> None:
        cfg = load_config(
            None, env={"jarvis_adapter__CORE__BEHAVIOR__LOOP_GUARD_THRESHOLD": "7"}
        )
        assert cfg.core.behavior.loop_guard_threshold == 7


class TestDefaultGroupRule:
    def test_defaults(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path, ""), env={})
        assert cfg.core.behavior.default_group_rule == GroupRule(
            enabled=True, require_mention=True
        )

    def test_overridable(self, tmp_path: Path) -> None:
        cfg = load_config(
            write_toml(
                tmp_path,
                "[core.behavior]\n"
                "default_group_enabled = true\n"
                "default_group_require_mention = false\n",
            ),
            env={},
        )
        assert cfg.core.behavior.default_group_rule.require_mention is False


class TestUnknownKeys:
    def test_typo_in_behavior_key_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc:
            load_config(
                write_toml(tmp_path, "[core.behavior]\ngroup_respond_al = true\n"),
                env={},
            )
        msg = str(exc.value)
        assert "group_respond_al" in msg
        assert "core.behavior" in msg

    def test_known_keys_not_rejected(self, tmp_path: Path) -> None:
        """已知键（含语音策略）必须能写，白名单不能漏。

        这条是回归测试：白名单是手写的 frozenset，加字段时漏改一处，
        所有写了该字段的部署会在启动时直接报「未知键」。
        """
        cfg = load_config(
            write_toml(
                tmp_path,
                "[core.behavior]\n"
                "group_respond_all = false\n"
                "max_reply_chars = 1200\n"
                "max_concurrency = 4\n"
                "voice_reply = \"when_input_is_voice\"\n"
                "allow_from = [\"1\"]\n"
                "deny_from = [\"2\"]\n"
                "loop_guard_threshold = 4\n"
                "default_group_enabled = true\n"
                "default_group_require_mention = true\n"
                '[core.behavior.group_rules."-1"]\nenabled = true\n',
            ),
            env={},
        )
        assert cfg.core.behavior.voice_reply == "when_input_is_voice"
        assert cfg.core.behavior.allow_from == ("1",)
        assert cfg.core.behavior.loop_guard_threshold == 4


class TestBackwardCompat:
    def test_old_config_unchanged(self, tmp_path: Path) -> None:
        """只写了旧三个键的配置，必须得到和以前完全一致的行为配置。"""
        cfg = load_config(
            write_toml(
                tmp_path,
                "[core.behavior]\n"
                "group_respond_all = false\n"
                "max_reply_chars = 1500\n"
                "max_concurrency = 8\n",
            ),
            env={},
        )
        b = cfg.core.behavior
        assert b.group_respond_all is False
        assert b.max_reply_chars == 1500
        assert b.max_concurrency == 8
        # 新字段全是「不拦人」的默认值
        assert b.allow_from == ()
        assert b.deny_from == ()
        assert b.loop_guard_threshold == 3
        assert dict(b.group_rules) == {}
        # 默认群规则 = 必须 @，与旧逻辑（未开全量就必须 @）一致
        assert b.default_group_rule.require_mention is True

    def test_empty_config_equals_default_object(self, tmp_path: Path) -> None:
        cfg = load_config(write_toml(tmp_path, ""), env={})
        assert cfg.core.behavior == BehaviorConfig()

    def test_example_config_still_loads(self, tmp_path: Path) -> None:
        """仓库里那份 config.toml.example 必须能直接加载。"""
        example = Path(__file__).resolve().parent.parent / "config.toml.example"
        if not example.is_file():  # pragma: no cover - 打包后可能没有
            pytest.skip("示例配置不在")
        cfg = load_config(example, env={})
        assert cfg.core.behavior.max_reply_chars == 1500
        assert cfg.is_enabled("qq") is True
