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
    p.add_argument("--limit", type=int, default=0, help="最多处理多少个版本，0=全部")
    p.add_argument("--dry-run", action="store_true", help="只列候选，不推理、不写库")
    args = p.parse_args()

    print("\n" + "=" * 60)
    print(" 重算词级时间轴 —— 不抓新闻、不调用 LLM")
    print("=" * 60 + "\n")

    if os.environ.get("STORAGE_BACKEND", "").lower() != "github":
        for key, secret in (("R2_ACCESS_KEY_ID", False), ("R2_SECRET_ACCESS_KEY", True),
                            ("R2_BUCKET", False), ("R2_ENDPOINT", False), ("R2_PUBLIC_BASE", False)):
            ask(key, key, secret=secret)
        os.environ.setdefault("PUBLIC_BASE_URL", os.environ.get("R2_PUBLIC_BASE", ""))

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.audio_store import AUDIO_CONTENT_TYPES, sniff_audio
    from app.db import Article, ArticleVersion, AudioAsset, SessionLocal, init_db
    from app.storage import audio_key, get_storage
    from app.tts import synthesize

    init_db()
    db = SessionLocal()
    storage = get_storage()

    query = (
        select(ArticleVersion, Article)
        .join(Article, Article.id == ArticleVersion.article_id)
        .options(selectinload(ArticleVersion.audio))
        .order_by(Article.id, ArticleVersion.level)
    )
    if args.lang != "all":
        query = query.where(ArticleVersion.lang == args.lang)
    rows = [(v, a) for v, a in db.execute(query).all() if v.audio is not None]
    if args.limit:
        rows = rows[: args.limit]

    print(f"  存储: {storage.name}")
    print(f"  待重算 {len(rows)} 个版本（lang={args.lang}）\n")
    if not rows:
        db.close()
        return 0

    if args.dry_run:
        for v, a in rows:
            asset = v.audio
            last_ms = max((w.get("em", 0) for w in (asset.timeline or [])), default=0)
            print(f"    article {a.id:4d} / {v.level_code:7s} "
                  f"duration={asset.duration_ms / 1000:7.2f}s timeline_end={last_ms / 1000:7.2f}s "
                  f"words={len(asset.timeline or [])}")
        db.close()
        return 0

    ok = fail = fixed = 0
    for i, (v, a) in enumerate(rows, 1):
        tag = f"[{i}/{len(rows)}] article{a.id}/{v.level_code}"
        old_ms = v.audio.duration_ms
        try:
            res = await synthesize(v.body, v.lang)
            fmt = sniff_audio(res.audio_bytes)
            if not fmt:
                raise RuntimeError("音频字节无法识别格式，拒绝上传坏资产")
            ext, ctype = AUDIO_CONTENT_TYPES[fmt]
            key = audio_key(v.article_id, v.level_code, ext)
            obj = storage.put(key, res.audio_bytes, content_type=ctype)
            db.delete(v.audio)
            db.flush()
            db.add(
                AudioAsset(
                    version_id=v.id,
                    lang=v.lang,
                    voice=res.voice,
                    file_path=key,
                    public_url=obj.url or "",
                    duration_ms=int(res.duration * 1000),
                    size_bytes=len(res.audio_bytes),
                    timeline=res.timeline_dict(),
                    boundaries=res.boundaries_dict(),
                    engine=res.engine,
                )
            )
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
