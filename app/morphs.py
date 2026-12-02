"""日语形态素分析：词边界、词书形与假名注音。

为什么在 ETL 做，而不是让 App 端算
--------------------------------
1. **熟字訓必须查词典**。`今日`=きょう、`大人`=おとな、`一人`=ひとり —— 任何
   「汉字 → 固定读音」的规则表都会拆成 今=きょ / 日=う，直接注错。只有词典可靠。
2. **一个汉字多个读音**。`生` 可读 せい / しょう / い / なま，`日` 可读 にち / ひ / か，
   端侧规则只能按最常见的给，错误率随文章变长线性上升。
3. **词典体积**。UniDic-lite 约 50MB，双端各背一份不划算；而 CI 因为 Kokoro 的
   日文 G2P 早就装了 `fugashi` + `unidic-lite`，这里等于零新增依赖。
4. **双端一致性**。iOS 没有与 MeCab 对等的实现，端侧各写一套规则必然不一致，
   违反「Android / iOS 同一轮同步」的底线。服务端出一份数据，两端读同一份。

产出格式（坐标与 `text` 字段一致，即 normalize_for_tts 之后的单行文本）
------------------------------------------------------------------
    [{"cs": 0, "ce": 2, "l": "此の", "r": "この"}, ...]

    cs / ce   词在 text 里的字符区间（UTF-16 偏移，和 timeline 同一坐标系）
    l         词书形，**仅当与表层不同才出现**（食べ → 食べる）
    r         假名读音，**仅当该词含汉字才出现**（片假名已转平假名）

App 侧用途：
    l  → 核心词匹配（词表给词书形，正文是活用形时靠它对上）
    r  → 汉字注音（ruby 画在 cs..ce 这段汉字上方）
    cs/ce → 长按查词的精确落点边界

读音只覆盖汉字段，不覆盖送り仮名。`食べ` 的 r 是「た」而不是「たべ」，
否则正文里已经有的「べ」会被重复标一遍。这条规则见 `_ruby_for`。
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Any

log = logging.getLogger("morphs")

# 汉字：CJK 统一表意文字 + 々（同の字点）+ 〆（締め字）
_KANJI = re.compile(r"[\u4e00-\u9fff\u3005\u3006]")

# 片假名 → 平假名：U+30A1..U+30F6 减 0x60 即对应平假名。
_KATA_RANGE = ("\u30a1", "\u30f6")

_TAGGER: Any = None
_TAGGER_LOCK = threading.Lock()
_TAGGER_FAILED = False


def _tagger() -> Any:
    """进程内复用 Tagger：词典加载虽只要几毫秒，但每次重建会拖慢批量导出。"""
    global _TAGGER, _TAGGER_FAILED
    if _TAGGER is not None or _TAGGER_FAILED:
        return _TAGGER
    with _TAGGER_LOCK:
        if _TAGGER is not None or _TAGGER_FAILED:
            return _TAGGER
        try:
            import fugashi

            _TAGGER = fugashi.Tagger()
        except Exception as exc:  # noqa: BLE001
            # 没装 kokoro 那套依赖时（本地只跑抓取/导出），不要炸掉发布流程：
            # App 拿不到 morphs 会回退旧的 token 匹配逻辑，功能降级但不报错。
            _TAGGER_FAILED = True
            log.warning("[morphs] fugashi 不可用，日语将不输出 morphs：%s", exc)
        return _TAGGER


def to_hiragana(text: str) -> str:
    lo, hi = _KATA_RANGE
    return "".join(
        chr(ord(ch) - 0x60) if lo <= ch <= hi else ch for ch in text
    )


def _kanji_spans(surface: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = -1
    for i, ch in enumerate(surface):
        if _KANJI.match(ch):
            if start < 0:
                start = i
        elif start >= 0:
            spans.append((start, i))
            start = -1
    if start >= 0:
        spans.append((start, len(surface)))
    return spans


def _is_kana(ch: str) -> bool:
    return "\u3041" <= ch <= "\u309f" or "\u30a1" <= ch <= "\u30fa" or ch == "\u30fc"


def _is_japanese_word(text: str) -> bool:
    """lemma 只保留纯汉字/假名：`ドル-dollar`、`．`、`111` 这类没有词形还原价值。"""
    return bool(text) and all(_KANJI.match(ch) or _is_kana(ch) for ch in text)


def _ruby_segments(surface: str, kana: str) -> list[tuple[int, int, str]]:
    """把词读音分配给它的每个汉字段；分配不可靠就整词不注（返回空）。

    核心做法：表记里假名是**已知锚点**，读音里同样的假名必然出现在对应位置。
    先用首尾假名剥掉前后缀，再从右向左用中间的假名段在读音里定位，两个锚点
    之间剩下的读音就属于中间的汉字段。

        食べ       漢[食] + 送り[べ]              たべ   → 剥尾 → 食=た
        お金       前导[お] + 漢[金]              おかね → 剥头 → 金=かね
        持ち帰る   漢[持] + [ち] + 漢[帰] + [る]  もちかえる → 持=も 帰=かえ
        今日       纯汉字                         きょう → 今天整段=きょう
        山田       纯汉字（熟字訓/人名）           やまだ → 整段=やまだ

    纯汉字词**不逐字拆**：`今日` 拆成 今=きょ / 日=う 就是错注。JIS X 4051 也以
    词（而非字）作为 ruby base。多段之间只要有假名锚点，就按锚点分段，这是可靠的：
    锚点是表记里已有的字符，不是猜的。
    """
    spans = _kanji_spans(surface)
    if not spans or not kana or kana == "*":
        return []
    # 读音必须全是假名（含长音符），带拉丁/符号的词典条目不可信。
    if not all(_is_kana(ch) for ch in to_hiragana(kana)):
        return []

    # 交替切段：(是否汉字, start, end)
    segs: list[tuple[bool, int, int]] = []
    pos = 0
    for start, end in spans:
        if start > pos:
            segs.append((False, pos, start))
        segs.append((True, start, end))
        pos = end
    if pos < len(surface):
        segs.append((False, pos, len(surface)))

    rest = to_hiragana(kana)
    # 剥前导假名（接頭辞，如 お金 の「お」）
    if not segs[0][0]:
        head = surface[segs[0][1]: segs[0][2]]
        if not rest.startswith(head):
            return []
        rest = rest[len(head):]
        segs.pop(0)
    # 剥送り仮名
    if not segs[-1][0]:
        tail = surface[segs[-1][1]: segs[-1][2]]
        if not rest.endswith(tail):
            return []
        rest = rest[: -len(tail)]
        segs.pop()
    if not rest:
        return []

    n = len(segs)
    ps = [0] * n
    pe = [0] * n
    rpos = len(rest)
    for i in range(n - 1, -1, -1):
        is_kanji, start, end = segs[i]
        if is_kanji:
            pe[i] = rpos
            continue
        piece = surface[start:end]
        found = rest.rfind(piece, 0, rpos)
        if found < 0:
            return []
        ps[i] = found
        pe[i] = found + len(piece)
        rpos = found

    prev_end = 0
    for i in range(n):
        if segs[i][0]:
            ps[i] = prev_end
        prev_end = pe[i]

    out: list[tuple[int, int, str]] = []
    for i, (is_kanji, start, end) in enumerate(segs):
        if not is_kanji:
            continue
        reading = rest[ps[i]: pe[i]]
        # 读音为空或区间反了，说明对齐失败，整词放弃比注错好。
        if not reading or ps[i] > pe[i]:
            return []
        out.append((start, end, reading))
    return out


def japanese_morphs(text: str) -> list[dict[str, Any]]:
    """把单行文本切成 morph 序列。``text`` 必须是 normalize_for_tts 的结果。

    偏移全部是**码点**下标，与 timeline 的 cs/ce 同一坐标系。
    Python 字符串下标就是码点，`tagger` 的 surface 长度也是码点；App 端已有一套
    「码点偏移 → Kotlin/Swift 下标」的换算（正文里的 emoji 占 1 码点、2 个 UTF-16 单位），
    morphs 直接复用那套，就不会和 timeline 错位。曾想让 morphs 直出 UTF-16 偏移，
    结果 App 要按字段分两种换算，反而更容易写歪。
    """
    tagger = _tagger()
    if tagger is None or not text:
        return []

    out: list[dict[str, Any]] = []
    cursor = 0
    try:
        words = tagger(text)
    except Exception as exc:  # noqa: BLE001
        log.warning("[morphs] 分词失败，本篇不输出 morphs：%s", exc)
        return []

    for word in words:
        surface = word.surface
        if not surface:
            continue
        # 分词器会原样吐出空白；空白不构成词，但游标要跟着走。
        if surface.isspace():
            cursor += len(surface)
            continue
        # 兜底：万一 surface 与原文对不上（归一化差异），以原文切片为准。
        if text[cursor: cursor + len(surface)] != surface:
            found = text.find(surface, cursor)
            if found < 0:
                continue
            cursor = found

        item: dict[str, Any] = {"cs": cursor, "ce": cursor + len(surface)}
        cursor += len(surface)

        feature = word.feature
        lemma = getattr(feature, "lemma", None)
        # lemma 为 None / "*" / 与表层相同都不输出，省体积；
        # 只保留纯汉字/假名的 lemma——`．`（全角点）、`ドル-dollar`、`111` 这些
        # 对词形还原没有意义，只会把 payload 撑大。
        if lemma and lemma != "*" and lemma != surface and _is_japanese_word(lemma):
            item["l"] = lemma

        kana = getattr(feature, "kana", None)
        segments = _ruby_segments(surface, kana or "")
        if segments:
            base = item["cs"]
            # 统一成二维数组而不是「单段扁平、多段另开字段」：App 只有一条解析路径，
            # 少一种分支就少一处两端写歪的机会。每项 = [汉字起点, 汉字终点, 读音]。
            item["rb"] = [
                [base + start, base + end, reading]
                for start, end, reading in segments
            ]

        out.append(item)
    return out
