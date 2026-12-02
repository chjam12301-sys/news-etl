"""Kokoro 时间轴分帧（`_kokoro_chunk_timings`）的回归。

这段逻辑换掉了 kokoro 自带的 `join_timestamps`，起因是线上事故：

    kokoro 用**原始音素串的字符数**推进 pred_dur 下标，而 model.forward 真正喂进
    模型的是 `filter(vocab.get)` 之后的音素子集。日语 misaki 会吐出 Kokoro 词表里
    没有的音素，两边长度一对不上它就直接 `break` —— 从那里往后的 token 全都没有
    时间戳，调用方按 `st is not None` 过滤掉，时间轴因此比音频短一大截。

    实测（CDN 上的 payload vs 下载后的真实 mp3 时长）：
        ja_n5  article 113  声明 6.95s  实际 15.02s
        ja_n1  article 112  声明 9.88s  实际 48.94s
    8 个日语版本里 6 个对不上，App 上是「进度条只有 6 秒、字幕越播越快」。

这里钉住三件事：尾部 token 不许丢、帧不够也不许丢、末端必须落在音频总长上。
"""
from __future__ import annotations

import pytest

from app.tts import KOKORO_FRAME_SECONDS, _kokoro_chunk_timings  # noqa: E402

VOCAB = {c: i for i, c in enumerate("konabɯmdesic")}   # 故意不含 ɾ / 空格


class Tok:
    """最小可用的 misaki MToken 替身。"""

    def __init__(self, text: str, phonemes: str) -> None:
        self.text = text
        self.phonemes = phonemes
        self.whitespace = ""

    @property
    def start_ts(self) -> None:  # 模拟「kokoro 没填到这一条」的状态
        return None

    @property
    def end_ts(self) -> None:
        return None


def _frames(values: list[int]) -> list[int]:
    """线上是 torch.LongTensor；函数对普通序列同样成立（.tolist() 失败即回退），
    所以这里不引入 torch —— 分帧逻辑本身不需要它。"""
    return values


class TestTailIsNotDropped:
    def test_unknown_phonemes_do_not_truncate_the_timeline(self):
        """vocab 外的音素（日语声调/鼻化）不能再让后半段消失。"""
        tokens = [Tok("この", "kono"), Tok("アルバム", "aɾɯbamɯ"), Tok("です", "desɯ")]
        # 过滤后 4 + 6 + 4 = 14 个音素，加 bos/eos 共 16 帧
        frames = _frames([2] + [3] * 14 + [2])
        out = _kokoro_chunk_timings(tokens, frames, VOCAB)
        assert [t for t, _, _ in out] == ["この", "アルバム", "です"]
        assert out[-1][2] == pytest.approx(46 * KOKORO_FRAME_SECONDS)

    def test_timeline_ends_exactly_at_audio_length(self):
        tokens = [Tok("あ", "a"), Tok("い", "i"), Tok("う", "ɯ")]
        frames = _frames([3] + [5, 6, 7] + [2])
        out = _kokoro_chunk_timings(tokens, frames, VOCAB)
        total = sum([3, 5, 6, 7, 2]) * KOKORO_FRAME_SECONDS
        assert out[-1][2] == pytest.approx(total)

    def test_every_token_covers_its_own_phoneme_frames(self):
        tokens = [Tok("あ", "a"), Tok("い", "i")]
        frames = _frames([0] + [10, 20] + [5])
        out = _kokoro_chunk_timings(tokens, frames, VOCAB)
        assert out[0][1] == pytest.approx(0.0)
        assert out[0][2] == pytest.approx(10 * KOKORO_FRAME_SECONDS)
        # 第二条从第一条结束处接着走，中间不空档；尾部 eos 帧并进最后一条，
        # 让末端落在音频总长（35 帧）上而不是停在 30 帧。
        assert out[1][1] == pytest.approx(10 * KOKORO_FRAME_SECONDS)
        assert out[1][2] == pytest.approx(35 * KOKORO_FRAME_SECONDS)


class TestDegenerateInputs:
    def test_frames_shortage_still_returns_every_token(self):
        """帧不够时截断帧数，而不是丢掉 token（丢掉就是这次事故的形态）。"""
        tokens = [Tok("a", "a"), Tok("b", "b"), Tok("c", "c")]
        frames = _frames([0] + [3] + [1])
        out = _kokoro_chunk_timings(tokens, frames, VOCAB)
        assert len(out) == 3
        assert out[-1][2] == pytest.approx(4 * KOKORO_FRAME_SECONDS)

    def test_whitespace_only_token_is_skipped_without_stealing_frames(self):
        tokens = [Tok("a", "a"), Tok(" ", ""), Tok("b", "b")]
        frames = _frames([0] + [5, 5] + [1])
        out = _kokoro_chunk_timings(tokens, frames, VOCAB)
        assert [t for t, _, _ in out] == ["a", "b"]
        assert out[1][2] == pytest.approx(11 * KOKORO_FRAME_SECONDS)

    def test_empty_inputs_return_empty(self):
        assert _kokoro_chunk_timings([], _frames([0, 1, 0]), VOCAB) == []
        assert _kokoro_chunk_timings([Tok("a", "a")], None, VOCAB) == []
        assert _kokoro_chunk_timings([Tok("a", "a")], _frames([1, 1]), VOCAB) == []


class TestProportionalFallback:
    """pred_dur 只覆盖音频一小段时的兜底。

    线上实测过：某些 chunk 的 token 与 pred_dur 严重错位，分帧结果只到音频的
    1/3，字幕播到三分之一就停住。宁可精度差一点，也不能让时间轴丢时间。
    """

    def test_all_tokens_unclaimed_falls_back_to_full_length(self):
        # vocab 里一个音素都没有 → kept 全为 0 → 分帧为空
        tokens = [Tok("あい", "zzz"), Tok("うえ", "zzz")]
        out = _kokoro_chunk_timings(tokens, _frames([1, 2, 2, 1]), {}, audio_secs=30.0)
        assert [t for t, _, _ in out] == ["あい", "うえ"]
        assert out[-1][2] == pytest.approx(30.0)
        assert out[0][1] == pytest.approx(0.0)

    def test_partial_coverage_is_replaced_by_proportional(self):
        # 只覆盖 3 帧（0.075s）而音频 20s，远低于七成
        tokens = [Tok("あ", "a"), Tok("い", "a")]
        out = _kokoro_chunk_timings(tokens, _frames([0] + [3] + [1]), VOCAB, audio_secs=20.0)
        assert out[-1][2] == pytest.approx(20.0)

    def test_good_coverage_is_left_alone(self):
        # 覆盖到音频末端（35 帧 × 0.025 = 0.875s ≈ 音频 0.9s），保持 pred_dur 分帧
        tokens = [Tok("あ", "a"), Tok("い", "a")]
        frames = _frames([0] + [10, 20] + [5])
        out = _kokoro_chunk_timings(tokens, frames, VOCAB, audio_secs=0.88)
        assert out[1][2] == pytest.approx(35 * KOKORO_FRAME_SECONDS)
