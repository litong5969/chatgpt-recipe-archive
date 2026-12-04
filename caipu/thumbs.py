"""网格用缩略图(派生物,宽 720 的 WebP)。原图永不改动;没装 Pillow 时前端直接用原图。"""
from __future__ import annotations

from pathlib import Path

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

WIDTH = 720


def make(data_dir: Path, rel_original: str, sha: str) -> str | None:
    if Image is None:
        return None
    rel = f"thumbs/{sha[:2]}/{sha}.webp"
    dst = Path(data_dir) / rel
    if dst.exists():
        return rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(Path(data_dir) / rel_original) as im:
        im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
        if im.width > WIDTH:
            im = im.resize((WIDTH, round(im.height * WIDTH / im.width)), Image.LANCZOS)
        tmp = dst.with_suffix(".part")
        im.save(tmp, "WEBP", quality=82, method=4)
    tmp.replace(dst)
    return rel
