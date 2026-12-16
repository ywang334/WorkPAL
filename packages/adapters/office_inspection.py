"""Render pixels from an authorized attachment or a page requested by the agent."""

import base64
import io
from pathlib import Path

from packages.workpal import office_limit

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


def visual_part(path, page=1):
    from PIL import Image, ImageOps

    path = Path(path)
    edge = office_limit("visual_edge")
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium

        with pdfium.PdfDocument(path) as pdf:
            if not 1 <= page <= len(pdf):
                raise ValueError("预览页码超出文档范围")
            p = pdf[page - 1]
            try:
                scale = min(2.5, edge / max(p.get_size()))
                bitmap = p.render(scale=scale)
                try:
                    image = bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                p.close()
    elif path.suffix.lower() in IMAGE_TYPES:
        with Image.open(path) as source:
            if not 1 <= page <= getattr(source, "n_frames", 1):
                raise ValueError("预览帧号超出图片范围")
            source.seek(page - 1)
            source.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(source).convert("RGBA")
    else:
        raise ValueError("视觉预览支持图片和 PDF 页面")
    image = image.convert("RGBA")
    background = Image.new("RGB", image.size, "white")
    background.paste(image, mask=image.getchannel("A"))
    stream = io.BytesIO()
    background.save(stream, format="PNG")
    mime = "image/png"
    if stream.tell() > office_limit("visual_png_bytes"):
        stream = io.BytesIO()
        background.save(stream, format="JPEG", quality=88)
        mime = "image/jpeg"
    return {
        "type": "file",
        "filename": f"page-{page}." + ("png" if mime == "image/png" else "jpg"),
        "mime": mime,
        "url": "data:" + mime + ";base64," + base64.b64encode(stream.getvalue()).decode("ascii"),
    }
