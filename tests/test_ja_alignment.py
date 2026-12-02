"""日语 boundary → 正文的对齐（misaki 会把数字念成读音、把半角数字全角化）。

真实病例 article 113 ja_n5：55 条 boundary 只匹配上 11 条，15 秒音频被压成 6.7 秒
的时间轴（App 上「字幕越播越快、后面半句不亮」）。根因不是帧算错 —— pred_dur 的
帧总和与音频长度一致（599 帧 × 0.025s = 14.975s）—— 而是 find 大面积失败后，
时间点被丢光，下游只能在稀疏已知点之间插值。
"""
from __future__ import annotations

from app.tts import TICKS_PER_SECOND, _map_boundaries_to_text, normalize_for_tts


def _bounds(pairs):
    return [
        {"offset": int(start * TICKS_PER_SECOND), "duration": int(dur * TICKS_PER_SECOND), "text": txt}
        for txt, start, dur in pairs
    ]


def _covered(units) -> float:
    return units[-1][2] if units else 0.0


def test_fullwidth_numbers_still_match():
    """misaki 输出全角 `１１月`，正文是 `11月`，NFKC 之后必须能定位。"""
    spoken = normalize_for_tts("この11月の話です。")
    bounds = _bounds([("この", 0.0, 0.4), ("１１月", 0.4, 0.8), ("の", 1.2, 0.2),
                      ("話", 1.4, 0.4), ("です", 1.8, 0.5), ("。", 2.3, 0.2)])
    units = _map_boundaries_to_text(bounds, spoken, sequential=True)
    assert units, "对齐结果为空"
    joined = "".join(u[0] for u in units).replace(" ", "")
    assert "11月" in joined, f"全角数字未归一到正文: {joined}"
    # 时间点没丢：最后一段仍在音频末端附近
    assert _covered(units) > 2.3


def test_kanji_reading_tokens_do_not_kill_later_matches():
    """`34` 被念成 `三`/`十`/`四`：这三条定位不到，但后面必须继续对齐。"""
    spoken = normalize_for_tts("34曲が入っています。")
    bounds = _bounds([("三", 0.0, 0.3), ("十", 0.3, 0.3), ("四", 0.6, 0.3),
                      ("曲", 0.9, 0.3), ("が", 1.2, 0.2), ("入っ", 1.4, 0.5),
                      ("い", 1.9, 0.2), ("ます", 2.1, 0.4), ("。", 2.5, 0.2)])
    units = _map_boundaries_to_text(bounds, spoken, sequential=True)
    assert units, "对齐结果为空"
    assert _covered(units) > 2.4, f"尾部时间点丢失，时间轴停在 {_covered(units):.2f}s"
    # 字符区间必须单调、不重叠、且覆盖到结尾
    cursor = 0
    for word, start, end in units:
        assert end >= start
        nxt = cursor
        while nxt < len(spoken) and spoken[nxt].isspace():
            nxt += 1
        assert spoken[nxt: nxt + len(word)] == word, f"字符区间错位: {word!r} @ {nxt}"
        cursor = nxt + len(word)
    assert cursor >= len(spoken)


def test_sequential_keeps_timeline_on_audio():
    """整段病例复现：数字段全是读音 token 时，严格模式会丢掉这些时间点。"""
    text = (
        "このアルバムは11月20日に出ました。34曲が入っています。"
        "アメリカで16.5万枚ぶん売れました。その多くがレコードです。"
    )
    spoken = normalize_for_tts(text)
    toks = ["この", "アルバム", "は", "１１月", "二十日", "に", "出", "まし", "た", "。",
            "さん", "じゅう", "よん", "きょく", "が", "はいっ", "て", "います", "。",
            "アメリカ", "で", "じゅうろく", "てん", "ご", "まんまい", "ぶん", "うれ", "まし", "た", "。",
            "その", "多く", "が", "レコード", "です", "。"]
    step = 14.5 / len(toks)
    bounds = _bounds([(t, i * step, step * 0.95) for i, t in enumerate(toks)])

    strict = _map_boundaries_to_text(bounds, spoken)
    sequential = _map_boundaries_to_text(bounds, spoken, sequential=True)

    # 严格模式会把这些读音 token 的时间点整条丢掉（两边的词序列不同）
    assert strict != sequential
    # 顺序对齐：时间点贴住音频末端，且正文被完整覆盖一次（不缺字、不重复）
    assert _covered(sequential) > 14.5 * 0.95, (
        f"顺序对齐后仍未贴住音频：{_covered(sequential):.2f}s / 14.50s"
    )
    for word, start, end in sequential:
        assert end >= start
    joined = "".join(w for w, _s, _e in sequential).replace(" ", "")
    assert joined == spoken.replace(" ", ""), "正文未被完整覆盖（有缺字或重复）"
    times = [s for _w, s, _e in sequential]
    assert times == sorted(times), "时间点非单调"


def test_strict_mode_is_unchanged_for_english():
    """英语保持严格策略：定位不到就丢弃，不猜位置。"""
    spoken = normalize_for_tts("Scientists found a new frog.")
    bounds = _bounds([("Scientists", 0.0, 0.6), ("found", 0.6, 0.3),
                      ("twenty", 0.9, 0.3), ("frog", 1.2, 0.4)])
    units = _map_boundaries_to_text(bounds, spoken)
    joined = " ".join(u[0] for u in units)
    assert "twenty" not in joined
    assert "frog" in joined
