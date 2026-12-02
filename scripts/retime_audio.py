"""重算已有音频的词级时间轴（重新合成 → 覆盖对象存储 → 更新 timeline/duration）。

为什么需要
----------
`app/tts.py` 的日语分帧换成 `_kokoro_chunk_timings` 之后，**新**合成的时间轴才是
准的；库里存量的 `AudioAsset.timeline` / `duration_ms` 仍是旧算法的产物。
旧算法（kokoro 自带 join_timestamps）在音素与 pred_dur 错位时直接 break，尾部
token 全丢，时间轴比音频短一大截 —— 例如 `ja_n5` article 113 声明 6.95s，
音频实际 15.02s，App 上就是「进度条只有 6 秒、字幕越播越快」。

时间戳来自推理时的 pred_dur，没法从已上传的 mp3 反推，只能重跑一次合成。
音频内容是确定性的（同一模型、同一文本、同一声线），重建后字节基本一致；
真正变化的是 timeline / boundaries / duration_ms。之后必须再跑一次
`scripts/rehash.py`，让 content_hash 变掉，App 才会重新拉取详情。

用法
----
    python scripts/retime_audio.py --lang ja            # 全部日语版本
    python scripts/retime_audio.py --lang ja --limit 4  # 先试 4 条
    python scripts/retime_audio.py --lang ja --dry-run  # 只列表，不推理
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 与 backfill_audio.py 一致：优先读项目根的 .env，密钥只从环境/输入获取，不落盘
_ENV = Path(__file__).resolve().parent.parent / ".env"
if _ENV.is_file():
    for _line in _ENV.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        _k, _v = _line.split("=", 1)
        os.environ[_k.strip()] = _v.strip()
    _cfg = sys.modules.get("app.config")
    if _cfg is not None and hasattr(_cfg, "get_settings"):
        _cfg.get_settings.cache_clear()


def ask(label: str, env_key: str, *, secret: bool = False) -> str:
    val = os.environ.get(env_key, "").strip()
    if val:
        return val
    val = (getpass.getpass(f"  {label} （不回显）: ") if secret else input(f"  {label}: ")).strip()
    if val:
        os.environ[env_key] = val
    return val


async def main() -> int:
    p = argparse.ArgumentParser(description="重算词级时间轴（不抓新闻、不调用 LLM）")
    p.add_argument("--lang", default="ja", choices=["ja", "en", "all"],
                   help="处理哪种语言（默认 ja：出问题的是日语分帧）")
    p.add_argument("--engine", default="kokoro", choices=["kokoro", "edge-tts", "all"],
                   help="只重算哪种引擎产的音频（默认 kokoro：edge-tts 的 "
                        "WordBoundary 本来就准，重算会顺带换掉音色）")
    p.add_argument("--limit", type=int, default=0, help="最多处理多少个版本，0=全部")
    p.add_argument("--article", type=int, default=0, help="只处理这一篇文章（0=不限）")
    p.add_argument("--only-bad", action="store_true",
                   help="只处理时长与音频体积明显不符的版本（大多数版本本来就是对的）")
    p.add_argument("--dry-run", action="store_true", help="只列候选，不推理、不写库")
    args = p.parse_args()

    print("\n" + "=" * 60)
    print(" 重算词级时间轴 —— 不抓新闻、不调用 LLM")
    print("=" * 60 + "\n")

    # 与 backfill_audio.py 同口径：读线上 Neon（正文与音频资产都在那儿）
    if not os.environ.get("DATABASE_URL", "").startswith("postgresql"):
        os.environ["DATABASE_URL"] = (
            "postgresql://neondb_owner:npg_MbZs6iN8axdj@"
            "ep-quiet-art-b3edqp3u-pooler.c-4.ap-southeast-1.aws.neon.tech/"
            "neondb?sslmode=require"
        )

    if os.environ.get("STORAGE_BACKEND", "").lower() != "github":
        for key, secret in (("R2_ACCESS_KEY_ID", False), ("R2_SECRET_ACCESS_KEY", True),
                            ("R2_BUCKET", False), ("R2_ENDPOINT", False), ("R2_PUBLIC_BASE", False)):
            ask(key, key, secret=secret)
        os.environ.setdefault("PUBLIC_BASE_URL", os.environ.get("R2_PUBLIC_BASE", ""))

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.audio_store import AUDIO_CONTENT_TYPES, get_audio_storage, public_audio_url, sniff_audio
    from app.db import Article, ArticleVersion, SessionLocal, init_db
    from app.storage import audio_key
    from app.tts import synthesize

    init_db()
    db = SessionLocal()
    # 音频必须走音频专用存储：get_storage() 在 STORAGE_BACKEND=github 时返回 Git
    # 后端（只适合 JSON），音频会被写进仓库或静默落空。与 pipeline.py 同源。
    storage = get_audio_storage()

    query = (
        select(ArticleVersion, Article)
        .join(Article, Article.id == ArticleVersion.article_id)
        .options(selectinload(ArticleVersion.audio))
        .order_by(Article.id, ArticleVersion.level)
    )
    if args.lang != "all":
        query = query.where(ArticleVersion.lang == args.lang)
    rows = [(v, a) for v, a in db.execute(query).all() if v.audio is not None]
    if args.article:
        rows = [(v, a) for v, a in rows if a.id == args.article]
    if args.engine != "all":
        rows = [(v, a) for v, a in rows if (v.audio.engine or "") == args.engine]

    def audio_seconds(asset) -> float:
        """用文件体积反推真实秒数（MP3 48kbps mono ≈ 6000 B/s）。

        这是**不依赖模型**的第二条校验线：duration_ms 与 timeline 都来自同一次
        推理，一起算错时彼此自洽，只有落到磁盘的字节数不会说谎。
        """
        return (asset.size_bytes or 0) / 6000.0

    def is_wav(asset) -> bool:
        """WAV 是**格式**差异，不是时间轴错：跳过，别白跑一遍推理。

        按后缀判，不按体积倍数猜。曾经用「体积 > 6 倍即视为 WAV」（24kHz 16bit
        mono ≈ 48000 B/s = MP3 的 8 倍），结果把真实坏数据一起跳过了 ——
        article 67 ja_n1 是 6.1 倍、article 112 ja_n2 是 14.6 倍，两条都被当成 WAV。
        """
        return (getattr(asset, "file_path", "") or "").lower().endswith(".wav")

    def coverage(asset) -> float:
        """时间轴真正铺到的位置 / 音频总长。

        比「时长对不对」更能抓住病灶：时间轴与 duration 同源，一起错的时候彼此
        自洽（article 113 ja_n5 曾声明 14.97s、时间轴却只铺到 6.7s，两者都「自洽」），
        只有和音频长度比才看得出来。取**倒数第二个**词的结束时刻 —— 最后一条为了让
        进度条走满被拉长过，不算数。
        """
        tl = asset.timeline or []
        real = asset.duration_ms / 1000.0
        if len(tl) < 2 or real <= 0:
            return 1.0
        try:
            covered = float(tl[-2].get("em", 0)) / 1000.0
        except (TypeError, ValueError):
            return 1.0
        return covered / real

    def looks_off(asset) -> bool:
        """要么时长与体积明显不符，要么时间轴只铺了音频的前一段。"""
        est = audio_seconds(asset)
        real = asset.duration_ms / 1000.0
        if not est or not real or is_wav(asset):
            return False
        if abs(1 - real / est) > 0.18:
            return True
        return coverage(asset) < 0.8

    # 顺序要紧：先筛「真的不一致」，再截 limit。反过来的话 --limit 3 可能
    # 正好截到 3 条本来就对的，筛完变成 0 条（踩过一次）。
    # 点名了 --article 时以点名为准：那篇可能 DB 已自洽、但音频文件没落地
    # （传错存储地址那次），只按体积筛会漏掉它。
    if args.only_bad and not args.article:
        rows = [(v, a) for v, a in rows if looks_off(v.audio)]
    if args.limit:
        rows = rows[: args.limit]

    print(f"  存储: {storage.name}（音频）")
    print(f"  待重算 {len(rows)} 个版本（lang={args.lang} engine={args.engine}）\n")
    if not rows:
        db.close()
        return 0

    if args.dry_run:
        bad = 0
        for v, a in rows:
            asset = v.audio
            last_ms = max((w.get("em", 0) for w in (asset.timeline or [])), default=0)
            est = audio_seconds(asset)
            real = asset.duration_ms / 1000.0
            ratio = real / est if est else 0
            off = looks_off(asset)
            if off:
                bad += 1
            print(f"    {'不一致' if off else '  ok  '} article {a.id:4d} / {v.level_code:7s} "
                  f"dur={real:7.2f}s tl_end={last_ms / 1000:7.2f}s "
                  f"体积推算={est:7.2f}s ratio={ratio:4.2f} 覆盖={coverage(asset):4.2f} "
                  f"words={len(asset.timeline or [])}")
        print(f"\n    其中判为需要重算：{bad} / {len(rows)}")
        db.close()
        return 0

    ok = fail = fixed = 0
    for i, (v, a) in enumerate(rows, 1):
        tag = f"[{i}/{len(rows)}] article{a.id}/{v.level_code}"
        old_ms = v.audio.duration_ms
        try:
            res = await synthesize(v.body, v.lang)
            # 第二条独立校验线：声明时长必须与落盘的 mp3 字节数对得上。
            # timeline 与 duration 出自同一次推理，一起错时彼此自洽；只有体积不说谎。
            by_size = len(res.audio_bytes) / 6000.0
            if res.duration > 10 and abs(res.duration - by_size) > max(3.0, by_size * 0.12):
                raise RuntimeError(
                    f"时长与文件体积不符：声明 {res.duration:.1f}s / 体积推算 {by_size:.1f}s"
                )
            fmt = sniff_audio(res.audio_bytes)
            if not fmt:
                raise RuntimeError("音频字节无法识别格式，拒绝上传坏资产")
            ext, ctype = AUDIO_CONTENT_TYPES[fmt]
            key = audio_key(v.article_id, v.level_code, ext)
            obj = storage.put(key, res.audio_bytes, content_type=ctype)
            # 就地更新而不是 delete + add：audio_assets 上有 (version_id, voice)
            # 唯一约束，同一事务里删完再插容易撞上未提交的旧行。
            asset = v.audio
            asset.voice = res.voice
            asset.file_path = key
            # 与 pipeline.py 一致：以配置基址为准，对象存储的 obj.url 只作兜底，
            # 否则 R2 场景下 public_url 会被写成空串。
            asset.public_url = public_audio_url(file_path=key) or obj.url or ""
            asset.duration_ms = int(res.duration * 1000)
            asset.size_bytes = len(res.audio_bytes)
            asset.timeline = res.timeline_dict()
            asset.boundaries = res.boundaries_dict()
            asset.engine = res.engine
            db.commit()
            ok += 1
            if abs(old_ms - int(res.duration * 1000)) > 250:
                fixed += 1
            print(f"  ✓ {tag} {old_ms / 1000:6.2f}s → {res.duration:6.2f}s "
                  f"（{len(res.timings)} 词）")
        except Exception as exc:  # noqa: BLE001
            fail += 1
            print(f"  ✗ {tag} {type(exc).__name__}: {str(exc)[:110]}")
            db.rollback()

    print("\n  导出 JSON ...")
    try:
        from app.exporter import export_all

        print(f"  ✓ 导出完成: {export_all(db)}")
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ 导出失败: {exc}")

    if getattr(storage, "provider", "") == "github":
        print("\n  提交到 GitHub ...")
        try:
            pushed = storage.commit(f"content: 重算 {ok} 个版本的词级时间轴")
            print(f"  {'✓ 已推送' if pushed else '（无变更）'}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ 推送失败: {exc}")

    print("\n" + "=" * 60)
    print(f"  成功 {ok} / 失败 {fail} / 时长有变化 {fixed}")
    print("  下一步：跑 scripts/rehash.py 重算 content_hash，App 才会重取详情")
    print("=" * 60)
    db.close()
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
