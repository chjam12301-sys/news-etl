"""TTS + 逐词时间轴。

edge-tts 免费、无需鉴权，且流式返回 WordBoundary 事件（offset/duration 单位为
100ns），正好满足 App 端「跟读高亮 / 单词点击定位」的需求。

合成失败明确抛错，不能把静音占位当作成功音频。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .config import settings

log = logging.getLogger(__name__)

TICKS_PER_SECOND = 10_000_000  # edge-tts 的 offset/duration 是 100ns


@dataclass(slots=True)
class WordTiming:
    index: int
    text: str
    start: float          # 秒，保留 3 位
    end: float
    start_ms: int
    end_ms: int
    char_start: int       # 在全文纯文本中的字符区间，供 App 高亮定位
    char_end: int
    sentence_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "i": self.index,
            "w": self.text,
            "s": self.start,
            "e": self.end,
            "sm": self.start_ms,
            "em": self.end_ms,
            "cs": self.char_start,
            "ce": self.char_end,
            "si": self.sentence_index,
        }


@dataclass(slots=True)
class TTSResult:
    audio_bytes: bytes
    duration: float
    timings: list[WordTiming] = field(default_factory=list)
    engine: str = "edge-tts"
    voice: str = ""

    def timeline_dict(self) -> list[dict[str, Any]]:
        return [t.to_dict() for t in self.timings]

    def boundaries_dict(self) -> list[dict[str, Any]]:
        """原始 boundary（100ns 制），便于后续换算/校准。"""
        return [
            {"offset": int(t.start * TICKS_PER_SECOND), "duration": int((t.end - t.start) * TICKS_PER_SECOND), "text": t.text}
            for t in self.timings
        ]


# --------------------------------------------------------------------------- #
# 文本规整：送给 TTS 的文本必须与时间轴对齐的文本完全一致
# --------------------------------------------------------------------------- #
_KANA_ONLY = re.compile(r"^[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9faf\s、。「」『』（）ー・]+$")


def split_sentences(text: str) -> list[str]:
    """按语言切句：英文按 .!?，日文按 。！？。"""
    text = text.strip()
    if not text:
        return []
    if re.search(r"[぀-ヿ一-鿿]", text):
        parts = re.split(r"(?<=[。！？!?])\s*", text)
    else:
        parts = re.split(r"(?<=[.!?])\s+(?=[A-Z\"'(])", text)
    return [p.strip() for p in parts if p and p.strip()]


def normalize_for_tts(text: str) -> str:
    """去掉换行并压成单行 —— edge-tts 的 boundary 只给词，段落信息需我们自己补。

    ⚠️ 时间轴里的 cs/ce 字符偏移是相对这个「压平后」的文本，
    App 端做逐词高亮时必须用同一份文本（详情 JSON 的 `text` 字段）来 slice，
    直接用带换行的 body 会错位。
    """
    return re.sub(r"\s*\n\s*", " ", text).strip()


# 语义化别名，便于调用方理解「这个文本才是时间轴的坐标系」
spoken_text = normalize_for_tts


def _tokenize(text: str, lang: str) -> list[tuple[str, int, int]]:
    """把文本切成 (token, char_start, char_end)，日文不按空格切。"""
    out: list[tuple[str, int, int]] = []
    for m in re.finditer(r"[A-Za-z]+(?:['’-][A-Za-z]+)*|[0-9]+(?:[.,][0-9]+)*|[぀-ヿ一-鿿]+|[^\sA-Za-z0-9぀-ヿ一-鿿]", text):
        out.append((m.group(0), m.start(), m.end()))
    return out


# --------------------------------------------------------------------------- #
# edge-tts
# --------------------------------------------------------------------------- #
def _pick_voice(lang: str) -> str:
    return settings.tts_voice_ja if lang == "ja" else settings.tts_voice_en


#: 中日标点 → ASCII（全部 1:1，翻译后长度不变，字符下标仍然成立）
_PUNCT_FOLD = str.maketrans({
    "。": ".", "、": ",", "．": ".", "，": ",",
    "！": "!", "？": "?", "：": ":", "；": ";",
})


def _align_key(text: str) -> str:
    """对齐用的规范化：NFKC + 中日标点折叠，且**长度必须不变**。

    - NFKC：misaki 会把数字原样吐成全角（正文 `11月` → `１１月`），不归一化找不到；
    - 标点折叠：引擎吐的是 ASCII `.` / `,`，正文是 `。` / `、`。不折叠时 `find('.')`
      会越过句号一路找到 `16.5` 的小数点（实测 article 113 ja_n5），cursor 一下
      跳过十几个字符，后面的词全部错位 —— 比「找不到」更糟，它会静默地把时间轴
      揉成一团。
    - 长度不变：半角浊音（`ｶﾞ` → `ガ`）这类归一化会改变长度，字符下标就对不上了，
      此时宁可退回原文。
    """
    norm = unicodedata.normalize("NFKC", text)
    if len(norm) != len(text):
        norm = text
    return norm.translate(_PUNCT_FOLD)


def _nfkc_same_len(text: str) -> str:
    """兼容旧名：只做 NFKC（长度可能变化时不采用）。"""
    norm = unicodedata.normalize("NFKC", text)
    return norm if len(norm) == len(text) else text


def _anchor_and_spread(
    boundaries: list[dict[str, Any]], hay: str, dropped: list[str]
) -> list[tuple[int, int, float, float]]:
    """日语对齐：find 命中的当锚点，没命中的按字符比例铺进相邻锚点之间。

    返回的 (cs, ce, t0, t1) 覆盖整段文本、char 区间单调不重叠、时间单调不减。
    """
    n = len(hay)
    # 先给每条 boundary 定锚点（None = 没命中）
    items: list[tuple[str, float, float] | None] = []
    anchors: list[tuple[int, int, float, float] | None] = []
    cursor = 0
    for b in boundaries:
        btext = (b.get("text") or "").strip()
        if not btext:
            continue
        key = _align_key(btext)
        start = b.get("offset", 0) / TICKS_PER_SECOND
        dur = b.get("duration", 0) / TICKS_PER_SECOND
        items.append((key, start, start + max(dur, 0.04)))
        idx = hay.find(key, cursor)
        if idx == -1:
            anchors.append(None)
            if len(dropped) < 8:
                dropped.append(btext)
            continue
        anchors.append((idx, idx + len(key), start, start + max(dur, 0.04)))
        cursor = idx + len(key)

    spans: list[tuple[int, int, float, float]] = []
    i = 0
    while i < len(anchors):
        anchor = anchors[i]
        if anchor is not None:
            spans.append(anchor)
            i += 1
            continue
        j = i
        while j < len(anchors) and anchors[j] is None:
            j += 1
        prev = spans[-1] if spans else None
        nxt = anchors[j] if j < len(anchors) else None
        cs = prev[1] if prev else 0
        ce = nxt[0] if nxt else n
        t0 = prev[3] if prev else 0.0
        # 尾部没有下一个锚点时，用最后一条 boundary 的结束时刻当上界 —— 它已经被
        # 拉到音频末端，于是这段字会摊在整个剩余音频上，而不是全压在最后一个词上。
        t1 = nxt[2] if nxt else items[j - 1][2]
        keys = [items[k][0] for k in range(i, j) if items[k] is not None]
        spans.extend(_spread_chars(keys, cs, ce, max(t0, 0.0), max(t1, t0)))
        i = j
    return spans


def _spread_chars(
    keys: list[str], cs: int, ce: int, t0: float, t1: float
) -> list[tuple[int, int, float, float]]:
    """把 keys 按字符数比例铺进 [cs, ce)，时间在 [t0, t1] 上线性插值。

    没有字符空间（缺口已被相邻锚点占满）时返回空 —— 这些 boundary 的时间点确实
    无处安放，忽略比错位更安全。
    """
    if ce <= cs or not keys:
        return []
    total = sum(max(len(k), 1) for k in keys) or 1
    span = max(t1 - t0, 0.0)
    out: list[tuple[int, int, float, float]] = []
    acc_chars = 0
    acc_secs = 0.0
    for key in keys:
        share = max(len(key), 1)
        start_c = cs + acc_chars * (ce - cs) // total
        acc_chars += share
        end_c = cs + acc_chars * (ce - cs) // total if acc_chars < total else ce
        s = t0 + acc_secs
        acc_secs += span * share / total
        e = t1 if acc_chars >= total else t0 + acc_secs
        if end_c > start_c:
            out.append((start_c, end_c, s, max(e, s + 0.02)))
    return out


def _map_boundaries_to_text(
    boundaries: list[dict[str, Any]], spoken: str, *, sequential: bool = False
) -> list[tuple[str, float, float]]:
    """把 TTS 引擎的 boundary 序列对齐到我们自己送进去的文本。

    策略（按可靠性排序）：
      1. 对每个 boundary，在原文中做**精确子串定位**，消费掉对应字符区间；
         定位成功即得到完全可信的时间片段。
      2. 引擎改写文本导致定位失败时（如数字读作 twenty twenty four）直接跳过，
         不猜测、不错位。
      3. 所有 boundary 处理完后，原文里剩下的「未覆盖缺口」（通常是标点、逗号、
         被跳过的词）按字符长度在相邻已知时间点之间**等比插值**。

    由此保证：char 区间单调递增、不重叠、并 100% 覆盖全文 —— 这三点是 App 端
    逐词高亮不跳字的前提。

    `sequential=True`（日语专用）改的是第 2 步：日语的 `find` 失败不是零星个案，
    而是**系统性**的 —— misaki 会把数字念成读音 token（正文 `34` → `三`/`十`/`四`、
    `20日` → `二十日`），这些词在正文里根本不存在。全丢掉之后剩下的锚点很稀疏，
    尾部一长串 boundary 连一个能匹配的都没有，时间点就全压在最后一条上：
    article 113 ja_n5 的 55 条 boundary 只匹配上 11 条，15 秒音频的时间轴压到 6.7 秒。

    日语的做法是**锚点 + 缺口铺开**：先按 find 定锚点；相邻两个锚点之间那串没命中的
    boundary，按字符数比例铺进两者的字符缺口、时间在两条锚点之间线性插值；尾部那串
    则一直铺到音频末端。这样时间点一个不丢、字符区间仍然单调不重叠，而且比「找不到
    就按字符数硬吃」稳 —— 读音 token 的字符数和原文对不上（`16.5` 四个读音共 8 个
    假名，原文只有 4 个字符），硬吃会一路漂移最后整段溢出。

    匹配前两侧都做 NFKC：misaki 输出全角数字（正文 `11月` → `１１月`），不归一化
    连字符数都对不上。
    """
    hay = _align_key(spoken)

    # 1) 精确子串定位
    spans: list[tuple[int, int, float, float]] = []  # (cs, ce, t_start, t_end)
    dropped: list[str] = []
    if sequential:
        spans = _anchor_and_spread(boundaries, hay, dropped)
    else:
        cursor = 0
        for b in boundaries:
            btext = (b.get("text") or "").strip()
            if not btext:
                continue
            key = _align_key(btext)
            idx = hay.find(key, cursor)
            if idx == -1:
                idx = hay.find(key)
                if idx == -1 or idx < cursor:
                    idx = -1
            if idx == -1:
                if len(dropped) < 8:
                    dropped.append(btext)
                continue
            start = b.get("offset", 0) / TICKS_PER_SECOND
            dur = b.get("duration", 0) / TICKS_PER_SECOND
            spans.append((idx, idx + len(key), start, start + max(dur, 0.04)))
            cursor = idx + len(key)

    if os.environ.get("TTS_DEBUG_CHUNKS"):
        # 排障用：文本匹配失败会让时间轴停在最后一个匹配上的词上（时间本身没错），
        # 与「分帧丢时间」是两种完全不同的病因，必须能分开看。
        print(
            f"[diag] map boundaries={len(boundaries)} spans={len(spans)} dropped={len(dropped)} "
            f"first_dropped={dropped} spoken={len(spoken)} "
            f"last_ce={spans[-1][1] if spans else -1} last_t={(spans[-1][3] if spans else 0.0):.2f}",
            flush=True,
        )
        print(
            "[diag] bound_tail="
            + repr([((b.get("text") or "")[:10],
                     round(b.get("offset", 0) / TICKS_PER_SECOND, 2)) for b in boundaries[-10:]])
            + f" spoken_tail={hay[-24:]!r}",
            flush=True,
        )

    if not spans:
        return []

    # 2) 补齐首尾与内部缺口
    first_start = spans[0][0]
    if first_start > 0:
        spans.insert(0, (0, first_start, 0.0, max(0.0, spans[0][2] * 0.0)))
    last_end = spans[-1][1]
    if last_end < len(spoken):
        tail_start = spans[-1][3]
        spans.append((last_end, len(spoken), tail_start, tail_start + 0.25))

    filled: list[tuple[int, int, float, float]] = [spans[0]]
    for span in spans[1:]:
        prev = filled[-1]
        gap_cs, gap_ce = prev[1], span[0]
        if gap_ce > gap_cs:
            filled.extend(
                _interpolate_gap(spoken, gap_cs, gap_ce, prev[3], span[2])
            )
        filled.append(span)

    # 3) 在每个字符区间内按 token 切词；无 boundary 的区间整块当作一个单元
    units: list[tuple[str, float, float]] = []
    for cs, ce, t0, t1 in filled:
        seg = spoken[cs:ce]
        if not seg.strip():
            continue
        toks = _tokenize(seg, "en")
        if not toks:
            units.append((seg, t0, t1))
            continue
        total_chars = sum(len(t[0]) for t in toks) or 1
        span_secs = max(t1 - t0, 0.01)
        acc = 0.0
        for i, (tok, s_cs, s_ce) in enumerate(toks):
            share = len(tok) / total_chars * span_secs
            t_start = t0 + acc
            acc += share
            t_end = t0 + acc if i < len(toks) - 1 else t1
            units.append((tok, t_start, max(t_end, t_start + 0.02)))

    return units


def _interpolate_gap(
    spoken: str, gap_start: int, gap_end: int, t0: float, t1: float
) -> list[tuple[int, int, float, float]]:
    """把一个未覆盖的字符区间按 token 字符数比例插值到 [t0, t1]。"""
    seg = spoken[gap_start:gap_end]
    toks = _tokenize(seg, "en")
    if not toks:
        return [(gap_start, gap_end, t0, max(t1, t0 + 0.08))]

    total = sum(len(t[0]) for t in toks) or 1
    span_secs = max(t1 - t0, 0.05)
    out: list[tuple[int, int, float, float]] = []
    acc = 0.0
    for i, (tok, s_cs, _s_ce) in enumerate(toks):
        share = len(tok) / total * span_secs
        s = t0 + acc
        acc += share
        e = t0 + acc if i < len(toks) - 1 else t1
        out.append((gap_start + s_cs, gap_start + s_cs + len(tok), s, max(e, s + 0.02)))
    return out


def _build_char_index(spoken: str, alignments: list[tuple[str, float, float]]) -> list[WordTiming]:
    """_dedupe_and_align 已把文本定位好，这里按顺序填 char 区间并标记句子边界。"""
    timings: list[WordTiming] = []
    cursor = 0
    sent_i = 0
    for word, start, end in alignments:
        idx = spoken.find(word, cursor)
        if idx == -1:
            idx = cursor
        ce = idx + len(word)
        timings.append(
            WordTiming(
                index=len(timings),
                text=word,
                start=round(start, 3),
                end=round(end, 3),
                start_ms=int(start * 1000),
                end_ms=int(end * 1000),
                char_start=idx,
                char_end=ce,
                sentence_index=sent_i,
            )
        )
        cursor = ce
        if word.endswith((".", "!", "?", "。", "！", "？")):
            sent_i += 1
    return timings


# 微软会轮换 readaloud 接受的 Edge 版本；edge-tts 写死的常量过期后会 403。
# 这里在运行时覆盖为当前稳定版（默认 155.0.4283.45，2026-10-08 发布），
# 可用环境变量 EDGE_TTS_CHROMIUM_VERSION 调整，方便下次微软再轮换时只改一处。
_EDGE_TTS_VERSION_PATCHED = False


def _patch_edge_tts_version() -> None:
    global _EDGE_TTS_VERSION_PATCHED
    if _EDGE_TTS_VERSION_PATCHED:
        return
    import edge_tts
    import edge_tts.constants as C

    ver = os.environ.get("EDGE_TTS_CHROMIUM_VERSION", "155.0.4283.45")
    C.CHROMIUM_FULL_VERSION = ver
    C.CHROMIUM_MAJOR_VERSION = ver.split(".", 1)[0]
    C.SEC_MS_GEC_VERSION = f"1-{ver}"
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        f" (KHTML, like Gecko) Chrome/{C.CHROMIUM_MAJOR_VERSION}.0.0.0 Safari/537.36"
        f" Edg/{C.CHROMIUM_MAJOR_VERSION}.0.0.0"
    )
    C.BASE_HEADERS["User-Agent"] = ua
    for d in (C.WSS_HEADERS, C.VOICE_HEADERS):
        d.update(C.BASE_HEADERS)
    C.VOICE_HEADERS["Sec-CH-UA"] = (
        f'" Not;A Brand";v="99", "Microsoft Edge";v="{C.CHROMIUM_MAJOR_VERSION}",'
        f' "Chromium";v="{C.CHROMIUM_MAJOR_VERSION}"'
    )
    edge_tts.communicate.SEC_MS_GEC_VERSION = C.SEC_MS_GEC_VERSION
    _EDGE_TTS_VERSION_PATCHED = True


async def _synth_edge(text: str, voice: str) -> TTSResult:
    """合成音频 + 逐词时间轴。

    默认走本地 edge-tts；若设置 TTS_RELAY_URL，则改为调用自建的
    Cloudflare Worker 中继（微软调用从 Cloudflare 非中国边缘发出，同时绕开
    本机/CI 的 403 地域墙与数据中心 IP 墙）。两种路径返回的 boundaries 结构一致，
    下游对齐逻辑 (_map_boundaries_to_text) 无需改动。
    """
    relay_url = os.environ.get("TTS_RELAY_URL") or None
    if relay_url:
        audio_bytes, boundaries = await _synth_via_relay(relay_url, text, voice)
    else:
        audio_bytes, boundaries = await _synth_via_edge_tts(text, voice)

    if not boundaries:
        raise RuntimeError("未收到任何 WordBoundary 事件")

    spoken = normalize_for_tts(text)
    alignments = _map_boundaries_to_text(boundaries, spoken)
    timings = _build_char_index(spoken, alignments)
    duration = timings[-1].end if timings else 0.0
    return TTSResult(
        audio_bytes=audio_bytes,
        duration=round(duration, 3),
        timings=timings,
        engine="edge-tts-relay" if relay_url else "edge-tts",
        voice=voice,
    )


async def _synth_via_edge_tts(text: str, voice: str) -> tuple[bytes, list[dict[str, Any]]]:
    import edge_tts

    _patch_edge_tts_version()

    # 仅当显式设置 EDGE_TTS_PROXY 时才走代理；默认直连（住宅 IP 即可）。
    # 不要自动读全局 HTTPS_PROXY：本机可能挂着未启动/非住宅的全局代理，
    # 一旦误用会导致连代理就被拒（ClientProxyConnectionError），反而掩盖真实问题。
    proxy = os.environ.get("EDGE_TTS_PROXY") or None
    # edge-tts>=6.1 把 boundary 提到 Communicate.__init__，默认只回句边界，
    # 必须显式要 WordBoundary 才有逐词时间戳。
    try:
        communicate = edge_tts.Communicate(text, voice, boundary="WordBoundary", proxy=proxy)
    except TypeError:
        # 兼容旧版（boundary 在 stream 上）
        communicate = edge_tts.Communicate(text, voice, proxy=proxy)

    audio = bytearray()
    boundaries: list[dict[str, Any]] = []
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
        elif chunk["type"] == "WordBoundary":
            boundaries.append(
                {
                    "offset": chunk.get("offset", 0),
                    "duration": chunk.get("duration", 0),
                    "text": chunk.get("text", ""),
                }
            )
        elif chunk["type"] == "SentenceBoundary" and not boundaries:
            boundaries.append(
                {
                    "offset": chunk.get("offset", 0),
                    "duration": chunk.get("duration", 0),
                    "text": chunk.get("text", ""),
                }
            )

    if not audio:
        raise RuntimeError("TTS returned empty audio")
    return bytes(audio), boundaries


async def _synth_via_relay(
    relay_url: str, text: str, voice: str
) -> tuple[bytes, list[dict[str, Any]]]:
    """调用自建 Cloudflare Worker 中继，返回 (audio_bytes, boundaries)。

    中继接口：POST {relay_url}  body={text, voice}
    响应：{audio_base64, boundaries:[{offset,duration,text}], format}
    boundaries 坐标系与 edge-tts 一致（100ns tick，已含跨分片补偿）。
    """
    import base64
    import json
    import urllib.error
    import urllib.request

    key = os.environ.get("TTS_RELAY_KEY") or ""

    def _post() -> tuple[bytes, list[dict[str, Any]]]:
        payload = json.dumps({"text": text, "voice": voice}).encode("utf-8")
        req = urllib.request.Request(
            relay_url,
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "x-api-key": key},
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")
            except Exception:
                pass
            raise RuntimeError(f"relay HTTP {e.code}: {detail}") from e
        data = json.loads(raw)
        if "error" in data:
            raise RuntimeError(f"relay error: {data['error']}")
        audio_b64 = data.get("audio_base64") or ""
        audio_bytes = base64.b64decode(audio_b64)
        boundaries = data.get("boundaries") or []
        if not audio_bytes:
            raise RuntimeError("relay returned empty audio")
        cleaned = [
            {
                "offset": int(b.get("offset", 0)),
                "duration": int(b.get("duration", 0)),
                "text": b.get("text", ""),
            }
            for b in boundaries
        ]
        return audio_bytes, cleaned

    return await asyncio.to_thread(_post)


# --------------------------------------------------------------------------- #
# Kokoro OSS TTS（CI 内自托管，免费不绑卡，替代被微软 403 封锁的 edge-tts）
# --------------------------------------------------------------------------- #
_KOKORO_PIPELINES: dict[str, Any] = {}  # lang_code -> KPipeline（进程内复用，避免重复加载模型）


def _kokoro_voice(lang: str) -> str:
    """Kokoro 模式下的 voice id，由 env TTS_VOICE_EN/JA 驱动，与 edge-tts 的
    微软 voice 解耦。默认 en=af_heart / ja=jf_alpha（均为 Kokoro 官方音色）。"""
    if lang == "ja":
        return os.environ.get("TTS_VOICE_JA") or "jf_alpha"
    return os.environ.get("TTS_VOICE_EN") or "af_heart"


def _get_kokoro_pipeline(lang_code: str):
    if lang_code not in _KOKORO_PIPELINES:
        from kokoro import KPipeline

        _KOKORO_PIPELINES[lang_code] = KPipeline(lang_code=lang_code)
    return _KOKORO_PIPELINES[lang_code]


# 日文分词器（进程内复用）：kokoro 0.7.x 内置的 ja.JAG2P() 走 cutlet，其 __call__
# 返回 (phonemes, None)，而 kokoro 的日文分支写成 `ps = self.g2p(text)`（把元组当字符串
# 直接喂给模型）→ 产出的日文音频近乎静音、且不带任何 token 时间戳。
# 这里改用 misaki 的 pyopenjtalk 版 JAG2P：它返回 (phonemes, List[MToken])，token 与
# kokoro 的 join_timestamps/generate_from_tokens 同构，可据此重建日文词级时间轴；
# 且该路径不依赖 fugashi/MeCab。
_JA_G2P: Any = None


def _get_ja_g2p():
    global _JA_G2P
    if _JA_G2P is None:
        from misaki import ja

        _JA_G2P = ja.JAG2P(version="pyopenjtalk")
    return _JA_G2P


def _encode_mp3(pcm: bytes, sample_rate: int = 24000, bitrate: int = 48) -> bytes | None:
    """把 16-bit 单声道 PCM 编成 MP3（体积约为 WAV 的 1/8）。

    Kokoro 原生输出是 24kHz float→int16 PCM（即 WAV），体积约为 MP3 的 8~16 倍
    （一条 2 分钟音频 ~6MB vs ~0.7MB）。压成 MP3 既大幅降体积，也让 `audio.url`
    回到 App 早已支持的 `.mp3`（与 edge-tts 时期一致）。

    用纯 Python 的 lameenc（自带 LAME，无系统依赖 —— GitHub runner 上不保证有 ffmpeg）。
    未安装/lameenc 失败则返回 None，由调用方回退 WAV。
    """
    try:
        import lameenc
    except Exception as exc:  # noqa: BLE001
        log.warning("[tts] 未安装 lameenc，Kokoro 音频将保留 WAV（体积较大）：%s", exc)
        return None
    try:
        enc = lameenc.Encoder()
        enc.set_bit_rate(bitrate)
        enc.set_in_sample_rate(sample_rate)
        enc.set_channels(1)
        enc.set_quality(2)
        mp3 = enc.encode(pcm) + enc.flush()
    except Exception as exc:  # noqa: BLE001
        log.warning("[tts] lameenc 编码异常，回退 WAV：%s", exc)
        return None
    if not mp3:
        log.warning("[tts] lameenc 返回空，回退 WAV")
        return None
    return mp3


# Kokoro 的 pred_dur 一帧 = 600 samples @ 24kHz = 0.025s（model.forward 里
# repeat_interleave 用它把音素摊成帧）。时间戳换算成秒就靠这个常数。
KOKORO_FRAME_SECONDS = 0.025
KOKORO_SAMPLE_RATE = 24000


def _proportional_timings(tokens: list[Any], audio_secs: float) -> list[tuple[str, float, float]]:
    """按字符数把整段音频时长摊给各 token。

    兜底用：当 pred_dur 分帧失效（某个 chunk 一个 token 都没认领到帧）时，
    至少让这段音频在时间轴上有人认领，而不是整块消失。精度不如 pred_dur
    （汉字与假名的单位时长不同，误差约 ±10%），但比「时间轴只有音频的 1/3」
    好得多，而且保证 100% 覆盖。
    """
    if audio_secs <= 0:
        return []
    items = [(t.text.strip(), max(1, len(t.text.strip()))) for t in tokens if (getattr(t, "text", "") or "").strip()]
    if not items:
        return []
    total = sum(w for _, w in items)
    out: list[tuple[str, float, float]] = []
    acc = 0.0
    for text, weight in items:
        end = acc + audio_secs * weight / total
        out.append((text, acc, end))
        acc = end
    # 浮点累加收尾，保证末端精确等于音频时长
    if out:
        out[-1] = (out[-1][0], out[-1][1], audio_secs)
    return out


def _kokoro_chunk_timings(
    tokens: list[Any], pred_dur: Any, vocab: dict[str, Any], audio_secs: float = 0.0
) -> list[tuple[str, float, float]]:
    """给一个合成 chunk 里的每个 token 算出 (文本, 起始秒, 结束秒)。

    ⚠️ 为什么不用 kokoro 自带的 `KPipeline.join_timestamps`：

    它用 **token.phonemes 的原始字符数**推进 pred_dur 下标，而 `model.forward` 真正
    喂进模型的是 `filter(self.vocab.get, phonemes)` 之后的音素子集。日语 misaki 会给
    出 Kokoro 词表里没有的音素（声调、鼻化、促音变体等），两边长度一对不上，它就
    `if j >= len(pred_dur): break` —— 从那里往后的 token 全部拿不到 start_ts/end_ts，
    调用方按 `st is not None` 过滤，尾部整段消失。结果时间轴比音频短得多：
    线上实测 8 个日语版本里有 6 个对不上，`ja_n5` 声明 6.95s 而音频实际 15.02s，
    `ja_n1` 声明 9.88s 而音频 48.94s（App 上表现就是「进度条 6 秒」「字幕越播越快」）。

    这里改为按**过滤后**的音素数推进，并且永不提前 break：
      - 每个 token 消耗 `sum(ch in vocab for ch in phonemes)` 个帧；
      - 帧数不够就截断到剩余帧，绝不丢弃 token；
      - 走完后剩余帧（eos、没被任何 token 认领的音素）并进最后一条，
        使时间轴末端精确落在音频总长上。
    词与词之间不留空档（上一词的结束即下一词的开始），静音由下游按拍点使用。
    """
    if not tokens or pred_dur is None or len(pred_dur) < 3:
        return []
    try:
        frames = [int(v) for v in pred_dur.tolist()]
    except Exception:  # noqa: BLE001 —— 非 tensor 输入时按普通序列处理
        frames = [int(v) for v in list(pred_dur)]

    total = len(frames)
    cursor = 1                       # frames[0] 是 <bos>
    start = frames[0] * KOKORO_FRAME_SECONDS
    out: list[tuple[str, float, float]] = []
    debug = bool(os.environ.get("TTS_DEBUG_CHUNKS"))
    for token in tokens:
        text = (getattr(token, "text", "") or "").strip()
        # 必须和 kokoro 送进模型的音素串同口径：en_tokenize 会拼上 whitespace，
        # 空格本身也占一个音素位，漏算就会让 cursor 落后、帧堆到末尾。
        phonemes = (getattr(token, "phonemes", "") or "") + (getattr(token, "whitespace", "") or "")
        kept = sum(1 for ch in phonemes if ch in vocab)
        if debug:
            print(
                f"[diag] tok {text!r} phon={phonemes!r} kept={kept} cursor={cursor} "
                f"start={start:.2f}s 周边帧={frames[cursor:cursor + max(kept, 1)][:8]}",
                flush=True,
            )
        if kept <= 0:
            continue                  # 没有可发声音素的 token 不占帧
        remaining = total - cursor
        if remaining <= 0:
            # 帧用完但仍有余下的 token：给零宽区间而不是丢弃。丢一条等于正文里
            # 那一段没有时间轴，而零宽度至少让 _map_boundaries_to_text 能定位到文本、
            # 由相邻时间点插值兜住。
            if text:
                out.append((text, start, start))
            continue
        kept = min(kept, remaining)
        end = start + sum(frames[cursor: cursor + kept]) * KOKORO_FRAME_SECONDS
        # 纯标点 token（misaki 会给空 text）照样消耗帧，只是不产出时间点，
        # 保证后续词的起始时间不会前移。
        if text:
            out.append((text, start, end))
        start = end
        cursor += kept
    if out and cursor < total:
        # 尾部残余帧（<eos> 等）并进最后一条，让时间轴末端对齐音频总长
        out[-1] = (out[-1][0], out[-1][1], start + sum(frames[cursor:]) * KOKORO_FRAME_SECONDS)

    # 兜底：这套 chunk 的 token 与 pred_dur 严重错位时（vocab 外的音素把帧吃光、
    # 或者 misaki 给的 token 根本没音素），pred_dur 只能覆盖音频的一小段。
    # 此时整体改用字符比例 —— 精度差一点，但字幕不会在三分之一处停住。
    if audio_secs > 0 and (not out or out[-1][2] < audio_secs * 0.7):
        covered = out[-1][2] if out else 0.0
        print(
            f"[diag] pred_dur 仅覆盖 {100 * covered / audio_secs:.0f}%（{covered:.2f}/{audio_secs:.2f}s），"
            f"该 chunk 改用字符比例分帧", flush=True,
        )
        return _proportional_timings(tokens, audio_secs)
    return out


async def _synth_kokoro(text: str, lang: str, voice: str | None = None) -> TTSResult:
    """Kokoro OSS 合成：返回 WAV 音频 + 词级 boundaries，复用下游 _map_boundaries_to_text。

    Kokoro 的 KPipeline 原生暴露 result.tokens（misaki MToken），每个 token 带
    .text（词级原文）、.start_ts/.end_ts（秒，相对当前 chunk）、.whitespace（词后空白）。
    这里累加每个 chunk 的音频时长得到全局偏移，转成与 edge-tts 一致的
    {offset(100ns), duration(100ns), text} boundaries，App 端时间轴 schema 零改动。

    空音频 / 无 token 时间戳必须 raise（no-silent-tts），不得产出静默占位。
    """
    lang_code = "j" if lang == "ja" else "a"
    voice = voice or _kokoro_voice(lang)
    pipeline = await asyncio.to_thread(_get_kokoro_pipeline, lang_code)
    spoken = normalize_for_tts(text)

    def _run() -> tuple[bytes, list[dict[str, Any]], float]:
        import io

        import numpy as np
        import soundfile as sf

        chunks_audio: list[np.ndarray] = []
        boundaries: list[dict[str, Any]] = []
        offset_sec = 0.0
        # 日语自己按 pred_dur 分帧（见 _kokoro_chunk_timings）；英语目前没有错位报告，
        # 继续用 kokoro 自带的 join_timestamps，避免无谓的行为变更。
        vocab = getattr(getattr(pipeline, "model", None), "vocab", {}) or {}
        if lang == "ja":
            # 日文必须走 token API：misaki(pyopenjtalk) 分词 → kokoro 逐 token 合成。
            # 这样才有 result.tokens 且带 start_ts/end_ts；kokoro 0.7.x 的日文 __call__
            # 分支既不产 tokens 也不调 join_timestamps。
            _, ja_tokens = _get_ja_g2p()(spoken)
            result_iter = pipeline.generate_from_tokens(ja_tokens, voice=voice)
        else:
            result_iter = pipeline(spoken, voice=voice)
        for index, result in enumerate(result_iter):
            audio = getattr(result, "audio", None)
            toks = getattr(result, "tokens", None)
            pdur = getattr(result, "pred_dur", None)
            if audio is None and isinstance(result, (tuple, list)):
                audio = result[2] if len(result) > 2 else None
            if audio is None or not len(audio):
                continue
            if os.environ.get("TTS_DEBUG_CHUNKS"):
                # 排障用：时间轴偏短时靠这几行区分「分块丢了」还是「帧分错了」
                kept = sum(
                    sum(1 for ch in ((getattr(t, "phonemes", "") or "") + (getattr(t, "whitespace", "") or ""))
                        if ch in vocab)
                    for t in (toks or [])
                )
                print(
                    f"[diag] chunk#{index} audio={len(audio) / KOKORO_SAMPLE_RATE:.2f}s "
                    f"tokens={len(toks) if toks else 0} "
                    f"pred_dur={len(pdur) if pdur is not None else None} "
                    f"frames={int(sum(int(v) for v in pdur.tolist())) if pdur is not None else None} "
                    f"kept={kept} first={getattr(toks[0], 'text', '') if toks else ''!r} "
                    f"last={getattr(toks[-1], 'text', '') if toks else ''!r}",
                    flush=True,
                )
            chunks_audio.append(audio)
            if lang == "ja" and toks:
                for txt, st, et in _kokoro_chunk_timings(
                    toks, getattr(result, "pred_dur", None), vocab,
                    audio_secs=len(audio) / KOKORO_SAMPLE_RATE,
                ):
                    boundaries.append(
                        {
                            "offset": int((offset_sec + st) * TICKS_PER_SECOND),
                            "duration": max(1, int((et - st) * TICKS_PER_SECOND)),
                            "text": txt,
                        }
                    )
            elif toks:
                for t in toks:
                    txt = getattr(t, "text", "") or ""
                    st = getattr(t, "start_ts", None)
                    et = getattr(t, "end_ts", None)
                    if txt and st is not None and et is not None:
                        boundaries.append(
                            {
                                "offset": int((offset_sec + float(st)) * TICKS_PER_SECOND),
                                "duration": max(1, int((float(et) - float(st)) * TICKS_PER_SECOND)),
                                "text": txt,
                            }
                        )
            offset_sec += len(audio) / KOKORO_SAMPLE_RATE
        if not chunks_audio:
            raise RuntimeError("Kokoro 未返回音频（模型推理失败或文本为空）")
        # 尾部对齐：最后一个 chunk 没有可用 token（toks 为空）时，上面的循环一条
        # boundary 都不会产出，时间轴会停在前一段末尾。把最后一条 boundary 的时长
        # 拉到音频总长，词边界不动，只是最后一个词一直亮到结尾。
        if boundaries and offset_sec > 0:
            last = boundaries[-1]
            want = int(offset_sec * TICKS_PER_SECOND)
            have = last["offset"] + last["duration"]
            if want > have:
                last["duration"] = want - last["offset"]
        full = np.concatenate(chunks_audio) if len(chunks_audio) > 1 else chunks_audio[0]
        full = np.asarray(full, dtype=np.float32)
        audio_secs = len(full) / KOKORO_SAMPLE_RATE
        # 优先编 MP3（体积小、且与 App 一贯的 .mp3 一致）；ffmpeg 不可用则回退 WAV
        pcm = (np.clip(full, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
        mp3 = _encode_mp3(pcm)
        if mp3:
            return mp3, boundaries, audio_secs
        buf = io.BytesIO()
        sf.write(buf, full, 24000, format="WAV")
        return buf.getvalue(), boundaries, audio_secs

    audio_bytes, boundaries, audio_secs = await asyncio.to_thread(_run)
    if not audio_bytes:
        raise RuntimeError("Kokoro 返回空音频")
    if not boundaries:
        raise RuntimeError("Kokoro 未返回 token 时间戳（请确认 kokoro>=0.7 且 WLT 已启用）")

    # 日语走顺序对齐：misaki 的数字读音 token 会让 find 大面积失败（55 条只匹配上
    # 11 条），时间点被丢光后只能在稀疏点之间插值，字幕挤在音频前段。英语没有这个
    # 问题，保持「定位不到就丢弃、不猜」的严格策略。
    alignments = _map_boundaries_to_text(boundaries, spoken, sequential=(lang == "ja"))
    if not alignments:
        raise RuntimeError("Kokoro 时间戳无法对齐到文本")

    # 尾部对齐：misaki 会把数字和符号输出成**读音 token**（正文 `1998` → 分词结果
    # `千`/`九`/`百`/`九`/`十`/`八`），这些词在正文里 find 不到，会在对齐阶段被丢掉，
    # 时间也跟着丢。极端例子 article 65 ja_n3：153 条 boundary 只匹配上 21 条，
    # 时间轴停在 13.3 秒而音频 36.7 秒。把最后一条对齐结果拉到音频末端，
    # 至少保证总时长、进度条、句循环的时间基准是对的（最后一个词会亮到结尾）。
    if audio_secs > 0 and alignments[-1][2] < audio_secs:
        word, start, _end = alignments[-1]
        alignments[-1] = (word, start, audio_secs)

    timings = _build_char_index(spoken, alignments)
    duration = timings[-1].end if timings else 0.0
    # no-silent-tts 的延伸：时间轴**短于**音频等于坏数据（App 上表现为进度条提前
    # 走满、字幕越播越快），宁可让这条任务失败重试，也不要把错位的时间轴发出去。
    # 反方向（尾部插值让最后一条略长于音频）是正常的收尾，不该拦 —— 端侧对
    # `timeline 末端 > audio.duration` 是硬校验，超一点整篇就会「暂时无法加载」，
    # 所以 duration 取两者较大值。
    if audio_secs > 0.5 and duration < audio_secs - max(0.35, audio_secs * 0.05):
        raise RuntimeError(
            f"Kokoro 时间轴短于音频：timeline {duration:.2f}s / audio {audio_secs:.2f}s"
        )
    # 时长向上取整到毫秒：端侧对 `timeline 末端 > audio.duration` 是硬校验，
    # 而两边都会做一次截断（这里是 round(3) 再乘 1000，那里是 toLong()），
    # 恰好落在 .xxxx5 上就会差 1ms 把整篇判成坏数据。ceil 一次到底。
    safe_duration = math.ceil(max(duration, audio_secs) * 1000) / 1000
    return TTSResult(
        audio_bytes=audio_bytes,
        duration=safe_duration,
        timings=timings,
        engine="kokoro",
        voice=voice,
    )


async def synthesize(text: str, lang: str, voice: str | None = None) -> TTSResult:
    """合成音频和时间轴；失败时由调用方保留缺失状态。

    引擎由 env TTS_ENGINE 选择：
      - kokoro（自 v2.8 起默认）：CI 内自托管 OSS，免费不绑卡，替代被微软 403 封锁的 edge-tts
      - edge-tts（回退）：本地 edge-tts 或自建 Cloudflare Worker 中继
    """
    if not text.strip():
        raise ValueError("TTS text is empty")
    if not settings.tts_enabled:
        raise RuntimeError("TTS is disabled")
    engine = os.environ.get("TTS_ENGINE", "kokoro").strip().lower()
    try:
        if engine == "kokoro":
            res = await asyncio.wait_for(_synth_kokoro(text, lang, voice), timeout=300)
        else:
            res = await asyncio.wait_for(_synth_edge(text, voice or _pick_voice(lang)), timeout=180)
    except Exception as exc:
        # 把内部异常的真实信息与 traceback 一起抛出，CI 日志可见根因
        # （曾因只记类名，漏掉 transformers 5.x 的
        #  "Boolean value of Tensor with more than one value is ambiguous"）。
        log.exception("TTS synthesis crashed")
        status = getattr(exc, "status", None) or getattr(exc, "code", None)
        suffix = f" [HTTP {status}]" if status else ""
        raise RuntimeError(
            f"TTS synthesis failed ({type(exc).__name__}): {exc}{suffix}"
        ) from exc
    if not res.audio_bytes:
        raise RuntimeError("TTS returned empty audio")
    return res


# --------------------------------------------------------------------------- #
# SRT / VTT 导出（给 App 字幕轨，可选）
# --------------------------------------------------------------------------- #
def to_srt(timings: list[WordTiming]) -> str:
    def ts(ms: int) -> str:
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, msec = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{msec:03d}"

    # 每 6 个词合成一条字幕
    out: list[str] = []
    idx = 1
    for i in range(0, len(timings), 6):
        chunk = timings[i : i + 6]
        if not chunk:
            continue
        out.append(
            f"{idx}\n{ts(chunk[0].start_ms)} --> {ts(chunk[-1].end_ms)}\n"
            + " ".join(t.text for t in chunk)
            + "\n"
        )
        idx += 1
    return "\n".join(out)


def timeline_json(timings: list[WordTiming]) -> str:
    return json.dumps([t.to_dict() for t in timings], ensure_ascii=False)