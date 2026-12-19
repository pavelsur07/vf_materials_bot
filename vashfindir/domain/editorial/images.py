from io import BytesIO

from PIL import Image, ImageOps


def normalize_cover(content: bytes) -> bytes:
    if len(content) > 24_000_000:
        raise ValueError("invalid input size")
    with Image.open(BytesIO(content), formats=["PNG"]) as source:
        w, h = source.size
        if (
            w < 1200
            or h < 675
            or max(w, h) > 8192
            or w * h > 16_000_000
            or getattr(source, "is_animated", False)
        ):
            raise ValueError("invalid dimensions")
        image = ImageOps.fit(source.convert("RGB"), (1200, 675), method=Image.Resampling.LANCZOS)
        image.info.clear()
        out = BytesIO()
        image.save(out, format="PNG")
        if out.tell() > 12_000_000:
            raise ValueError("invalid output size")
        return out.getvalue()
