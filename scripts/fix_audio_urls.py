"""把音频的 `public_url` 对齐到当前音频基址。

为什么需要
----------
音频早年被写进过 Git（`cdn.jsdelivr.net/.../content/audio/...`），而 `content/audio`
在 `.gitignore` 里、jsDelivr 又对仓库有 50MB 上限，那些地址**全是 404**。后来音频改
托管到对象存储，但库里历史行的 `public_url` 仍指着旧 CDN：

    article 31 / 32 共 18 个音轨的 public_url 是 jsdelivr（404），
    R2 上的文件其实一直都在，体积也和 size_bytes 完全一致。

详情 payload 的音频地址是 `public_audio_url(file_path)` 现拼的，所以 App 播放不受
影响；但 `/api/v1/audio/{id}.mp3` 的 302 会用库里的 `public_url`，那就是个死链。

用法
----
    python scripts/fix_audio_urls.py --dry   # 只看差异
    python scripts/fix_audio_urls.py         # 就地更新
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_ENV = Path(__file__).resolve().parent.parent / ".env"
if _ENV.is_file():
    for _line in _ENV.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ[_k.strip()] = _v.strip()

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://neondb_owner:npg_MbZs6iN8axdj@"
    "ep-quiet-art-b3edqp3u-pooler.c-4.ap-southeast-1.aws.neon.tech/"
    "neondb?sslmode=require",
)


def main() -> int:
    p = argparse.ArgumentParser(description="把 audio_assets.public_url 对齐到当前音频基址")
    p.add_argument("--dry", action="store_true", help="只列出差异，不写库")
    args = p.parse_args()

    from sqlalchemy import select

    from app.audio_store import public_audio_url
    from app.db import AudioAsset, SessionLocal, init_db

    init_db()
    db = SessionLocal()
    rows = db.execute(select(AudioAsset)).scalars().all()
    changed = 0
    for asset in rows:
        want = public_audio_url(file_path=asset.file_path or "")
        if not want or want == (asset.public_url or ""):
            continue
        print(f"  {'(dry) ' if args.dry else ''}{asset.file_path}: "
              f"{(asset.public_url or '')[:60]} → {want}")
        if not args.dry:
            asset.public_url = want
        changed += 1
    if not args.dry and changed:
        db.commit()
    print(f"\n{'待修' if args.dry else '已修'} {changed} / {len(rows)} 个音轨")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
