import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from caipu.store import Store  # noqa: E402


def make_image(fmt="PNG", size=(30, 40), color=(200, 80, 40)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


@pytest.fixture
def store(tmp_path):
    (tmp_path / "secrets.json").write_text('{"ingest_token": "t0ken-for-tests"}')
    return Store(tmp_path)
