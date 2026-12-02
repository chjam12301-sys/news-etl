"""日语 morphs（词边界 / 词书形 / 汉字注音）的约定。

这些断言直接绑定 App 端行为：
    cs/ce  → 长按查词的落点、核心词画线范围
    l      → 用词书形对上词表（食べ → 食べる）
    r/rs/re → 汉字上方那行假名（基必须正好是汉字，读音必须全是假名）
所以改动这里等于改 App 的显示，回归必须拦住。
"""
from __future__ import annotations

import pytest

pytest.importorskip("fugashi", reason="需要 kokoro 那套依赖（fugashi + unidic-lite）")

from app.morphs import japanese_morphs, to_hiragana  # noqa: E402


def _by_surface(text: str, surface: str) -> dict:
    for m in japanese_morphs(text):
        if text[m["cs"]: m["ce"]] == surface:
            return m
    raise AssertionError(f"{surface!r} 不在 {text!r} 的分词结果里")


def _rubies(text: str, m: dict) -> list[tuple[str, str]]:
    """把一条 morph 的注音展开成 [(汉字基, 读音)]，便于断言。"""
    return [(text[a:b], r) for a, b, r in (m.get("rb") or [])]


class TestBoundaries:
    def test_offsets_match_the_text(self):
        text = "会社はこの上場で多くのお金を集めました。"
        morphs = japanese_morphs(text)
        assert morphs
        # 拼起来必须还原整句（空白除外），否则 App 的画线与落点全会偏。
        assert "".join(text[m["cs"]: m["ce"]] for m in morphs) == text
        for m in morphs:
            assert m["ce"] > m["cs"]

    def test_offsets_are_codepoints_like_timeline(self):
        # morphs 与 timeline 必须共用坐标系（码点），App 才只用一套换算。
        # 若按 UTF-16 出，emoji 之后的每个词都会整体右移 1。
        text = "😀東京の天気。"
        morphs = japanese_morphs(text)
        tokyo = next(m for m in morphs if text[m["cs"]: m["ce"]] == "東京")
        assert tokyo["cs"] == 1

    def test_lemma_only_when_different(self):
        text = "会社は支払いを待っています。"
        assert _by_surface(text, "待っ")["l"] == "待つ"
        # 表层与词书形相同的词不带 l，省体积。
        assert "l" not in _by_surface(text, "会社")

    def test_punctuation_lemma_is_dropped(self):
        # UniDic 会给「.」一个全角「．」的 lemma，对词形还原毫无意义。
        for m in japanese_morphs("値段は111.50ドルでした。"):
            if m.get("l"):
                assert all(not ch.isascii() for ch in m["l"])


class TestRuby:
    def test_okurigana_is_stripped_from_reading(self):
        text = "食べました"
        assert _rubies(text, _by_surface(text, "食べ")) == [("食", "た")]

    def test_prefix_kana_is_stripped(self):
        # お金 = お + 金(かね)；キは「お」ではなく「金」の読み。
        text = "お金を集める"
        assert _rubies(text, _by_surface(text, "金")) == [("金", "かね")]

    def test_jukujikun_stays_whole(self):
        # 今日=きょう 是熟字訓，逐字拆成 今=きょ / 日=う 就是错注。
        text = "今日は晴れです"
        assert _rubies(text, _by_surface(text, "今日")) == [("今日", "きょう")]
        text2 = "大人と一人"
        assert _rubies(text2, _by_surface(text2, "大人")) == [("大人", "おとな")]
        assert _rubies(text2, _by_surface(text2, "一人")) == [("一人", "ひとり")]

    def test_embedded_kana_splits_segments(self):
        # 持ち帰る 的假名在中间：靠它当锚点把读音切成 持=も / 帰=かえ。
        text = "持ち帰る"
        assert _rubies(text, _by_surface(text, "持ち帰る")) == [("持", "も"), ("帰", "かえ")]

    def test_ruby_base_is_always_kanji(self):
        text = "寄り付きました。受け入れません。"
        for m in japanese_morphs(text):
            for base, reading in _rubies(text, m):
                assert base, "注音基不能为空"
                assert all(
                    "\u4e00" <= ch <= "\u9fff" or ch in "々〆" for ch in base
                ), f"注音基含非汉字：{base}"
                assert reading and all(
                    "\u3041" <= ch <= "\u309f" for ch in reading
                ), f"读音不是平假名：{reading}"

    def test_kana_words_have_no_ruby(self):
        for m in japanese_morphs("これはとてもきれいです。"):
            assert "rb" not in m


class TestRobustness:
    def test_empty_text(self):
        assert japanese_morphs("") == []

    def test_whitespace_only(self):
        assert japanese_morphs("   ") == []

    def test_to_hiragana(self):
        assert to_hiragana("カイシャ") == "かいしゃ"
        assert to_hiragana("ヴァイオリン") == "ゔぁいおりん"
        # 非片假名原样保留
        assert to_hiragana("ABC漢") == "ABC漢"

    def test_missing_tagger_degrades_to_empty(self):
        # 没装 kokoro 依赖的环境（本地只跑抓取/导出）不能让发布失败，只降级。
        import app.morphs as mod

        original = mod._TAGGER, mod._TAGGER_FAILED
        try:
            mod._TAGGER = None
            mod._TAGGER_FAILED = True
            assert japanese_morphs("会社はこの上場で") == []
        finally:
            mod._TAGGER, mod._TAGGER_FAILED = original
