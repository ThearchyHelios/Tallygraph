"""多模态图片与扫描版文档解析增强（`files/multimodal.py`）。

核心能力：
1. 纯标准库确定性结构抽取（零第三方强依赖）：
   - `.svg`（`image/svg+xml`）：安全解析 XML 树，提取宽高视图属性与 `<title>`、`<desc>`、`<text>`、`<tspan>` 内嵌文本标签；
   - `.png`（`image/png`）：解析 `IHDR` 宽高色深、`tEXt` / `zTXt` / `iTXt` 内嵌文本块及 `eXIf` 元数据；
   - `.jpg` / `.jpeg`（`image/jpeg`）：解析 `SOF0` / `SOF1` / `SOF2` 图像宽高、`COM` 注释段及 `APP1` EXIF 拍摄与设备标签。
2. 可选视觉模型深度抽取：
   - 当显式传入 `use_vision=True`、`vision_callable` 或全局配置开启视觉解析时，调用已配置的视觉模型将票据、图表或扫描件
     转换为结构化 Markdown 表格与要点摘要；未配置视觉模型或处于离线环境时安全回退至本地元数据与内嵌文本结果。
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import logging
import os
from pathlib import Path
import re
import struct
from typing import Any
import xml.etree.ElementTree as ET
import zlib

from app.core.config import settings

logger = logging.getLogger(__name__)

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SOI = b"\xff\xd8"

_EXIF_TAGS: dict[int, str] = {
    0x010E: "ImageDescription",
    0x010F: "Make",
    0x0110: "Model",
    0x0112: "Orientation",
    0x0131: "Software",
    0x0132: "DateTime",
    0x013B: "Artist",
    0x8298: "Copyright",
    0x8769: "ExifOffset",
    0x9003: "DateTimeOriginal",
    0xA002: "PixelXDimension",
    0xA003: "PixelYDimension",
}

_PNG_COLOR_TYPES: dict[int, str] = {
    0: "灰度",
    2: "RGB",
    3: "索引色",
    4: "灰度透明",
    6: "RGBA",
}

VISION_TABLE_PROMPT = (
    "你是一名严谨的企业票据与图表结构化解析助手。请提取图像中的全部可见文字、指标与数据明细：\n"
    "1. 若图像包含表格、票据明细或柱状/折线图数值，请输出标准 Markdown 表格（含清晰表头与精确数值，严禁估算未标注数值）；\n"
    "2. 若存在标题、时间区间、单位或备注说明，请在表格上方简要列出。"
)


class MultimodalResult(dict):
    """兼容字典键值访问与字符串直接读取的多模态抽取结果。"""

    def __str__(self) -> str:
        return str(self.get("text") or "")


def is_multimodal_enabled() -> bool:
    """判断全局配置是否开启了 `file_text` 自动多模态抽取（默认关闭以保持纯离线兜底行为）。"""
    if bool(getattr(settings, "multimodal_extract", False)):
        return True
    env_flag = os.environ.get("AGENTLAB_MULTIMODAL_EXTRACT", "").strip().lower()
    return env_flag in ("1", "true", "yes", "on")


def is_vision_enabled() -> bool:
    """判断是否允许调用视觉大模型将图表或票据转为 Markdown 表格。"""
    if bool(getattr(settings, "multimodal_vision", False)):
        return True
    env_flag = os.environ.get("AGENTLAB_MULTIMODAL_VISION", "").strip().lower()
    return env_flag in ("1", "true", "yes", "on")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_svg(data: bytes) -> dict[str, Any]:
    head_str = data[:4096].decode("utf-8", errors="ignore")
    if re.search(r"<!ENTITY\b", head_str, re.IGNORECASE):
        raise ValueError("SVG 包含外部实体声明，已拒绝解析")

    text_xml = data.decode("utf-8", errors="replace")
    # 剥离 DOCTYPE 声明防止潜在解析器差异
    text_xml = re.sub(r"<!DOCTYPE[^>]*>", "", text_xml, count=1, flags=re.IGNORECASE)
    root = ET.fromstring(text_xml)

    width = root.attrib.get("width") or ""
    height = root.attrib.get("height") or ""
    view_box = root.attrib.get("viewBox") or root.attrib.get("viewbox") or ""
    if (not width or not height) and view_box:
        parts = view_box.replace(",", " ").split()
        if len(parts) == 4:
            width = width or parts[2]
            height = height or parts[3]

    labels: list[str] = []
    for elem in root.iter():
        lname = _local_tag(elem.tag)
        if lname in ("title", "desc", "text", "tspan", "textpath"):
            own = (elem.text or "").strip()
            if own and (not labels or labels[-1] != own):
                labels.append(own)
            for child in elem:
                tail = (child.tail or "").strip()
                if tail and (not labels or labels[-1] != tail):
                    labels.append(tail)

    return {
        "format": "svg",
        "width": width,
        "height": height,
        "view_box": view_box,
        "labels": labels,
        "exif": {},
        "text_chunks": {},
    }


def _parse_tiff_exif(tiff: bytes) -> dict[str, Any]:
    if len(tiff) < 8:
        return {}
    endian_mark = tiff[:2]
    if endian_mark == b"II":
        endian = "<"
    elif endian_mark == b"MM":
        endian = ">"
    else:
        return {}
    magic, ifd_offset = struct.unpack(f"{endian}HI", tiff[2:8])
    if magic != 42:
        return {}

    out: dict[str, Any] = {}
    visited: set[int] = set()

    def _read_ifd(offset: int) -> None:
        if offset in visited or offset + 2 > len(tiff):
            return
        visited.add(offset)
        (num_entries,) = struct.unpack(f"{endian}H", tiff[offset : offset + 2])
        pos = offset + 2
        for _ in range(min(num_entries, 128)):
            if pos + 12 > len(tiff):
                break
            tag, field_type, count, val_or_off = struct.unpack(f"{endian}HHII", tiff[pos : pos + 12])
            pos += 12
            tag_name = _EXIF_TAGS.get(tag)
            if not tag_name:
                continue
            if tag_name == "ExifOffset":
                _read_ifd(val_or_off)
                continue
            # ASCII string (type 2)
            if field_type == 2 and count > 0:
                if count <= 4:
                    raw_bytes = tiff[pos - 4 : pos - 4 + count]
                elif val_or_off + count <= len(tiff):
                    raw_bytes = tiff[val_or_off : val_or_off + count]
                else:
                    continue
                val_str = raw_bytes.rstrip(b"\x00").decode("utf-8", errors="replace").strip()
                if val_str:
                    out[tag_name] = val_str
            # SHORT (type 3)
            elif field_type == 3 and count == 1:
                raw_short = tiff[pos - 4 : pos - 2]
                (sval,) = struct.unpack(f"{endian}H", raw_short)
                out[tag_name] = sval
            # LONG (type 4)
            elif field_type == 4 and count == 1:
                out[tag_name] = val_or_off

    _read_ifd(ifd_offset)
    return out


def _parse_png(data: bytes) -> dict[str, Any]:
    if not data.startswith(_PNG_SIG):
        raise ValueError("不是有效的 PNG 图像头")
    pos = 8
    width: int | None = None
    height: int | None = None
    bit_depth: int | None = None
    color_type_label = ""
    text_chunks: dict[str, str] = {}
    exif: dict[str, Any] = {}

    while pos + 8 <= len(data):
        length, ctype_bytes = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        if pos + length > len(data):
            break
        chunk = data[pos : pos + length]
        pos += length + 4  # 跳过 4 字节 CRC
        ctype = ctype_bytes.decode("ascii", errors="replace")

        if ctype == "IHDR" and len(chunk) >= 13:
            w, h, bd, ct = struct.unpack(">IIBB", chunk[:10])
            width, height, bit_depth = int(w), int(h), int(bd)
            color_type_label = _PNG_COLOR_TYPES.get(ct, str(ct))
        elif ctype == "tEXt" and b"\x00" in chunk:
            kw_b, val_b = chunk.split(b"\x00", 1)
            kw = kw_b.decode("latin-1", errors="replace").strip() or "text"
            text_chunks[kw] = val_b.decode("utf-8", errors="replace").strip()
        elif ctype == "zTXt" and b"\x00" in chunk:
            kw_b, rest = chunk.split(b"\x00", 1)
            if len(rest) >= 2 and rest[0] == 0:
                try:
                    decomp = zlib.decompress(rest[1:])
                    kw = kw_b.decode("latin-1", errors="replace").strip() or "ztxt"
                    text_chunks[kw] = decomp.decode("utf-8", errors="replace").strip()
                except zlib.error:
                    pass
        elif ctype == "iTXt" and b"\x00" in chunk:
            parts = chunk.split(b"\x00", 5)
            if len(parts) >= 6:
                kw = parts[0].decode("latin-1", errors="replace").strip() or "itxt"
                comp_flag = parts[1][0] if parts[1] else 0
                raw_txt = parts[5]
                if comp_flag == 1:
                    try:
                        raw_txt = zlib.decompress(raw_txt)
                    except zlib.error:
                        raw_txt = b""
                if raw_txt:
                    text_chunks[kw] = raw_txt.decode("utf-8", errors="replace").strip()
        elif ctype == "eXIf":
            exif.update(_parse_tiff_exif(chunk))
        elif ctype == "IEND":
            break

    return {
        "format": "png",
        "width": width,
        "height": height,
        "bit_depth": bit_depth,
        "color_type": color_type_label,
        "exif": exif,
        "text_chunks": text_chunks,
        "labels": list(text_chunks.values()),
    }


def _parse_jpeg(data: bytes) -> dict[str, Any]:
    if not data.startswith(_JPEG_SOI):
        raise ValueError("不是有效的 JPEG 图像头")
    pos = 2
    width: int | None = None
    height: int | None = None
    exif: dict[str, Any] = {}
    comments: list[str] = []

    sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while pos + 2 <= len(data):
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            if marker == 0xD9:
                break
            continue
        if pos + 2 > len(data):
            break
        (seg_len,) = struct.unpack(">H", data[pos : pos + 2])
        if seg_len < 2 or pos + seg_len > len(data):
            break
        seg = data[pos + 2 : pos + seg_len]
        pos += seg_len

        if marker in sof_markers and len(seg) >= 5:
            _, h, w = struct.unpack(">BHH", seg[:5])
            height, width = int(h), int(w)
        elif marker == 0xE1 and seg.startswith(b"Exif\x00\x00"):
            exif.update(_parse_tiff_exif(seg[6:]))
        elif marker == 0xFE:
            txt = seg.decode("utf-8", errors="replace").strip()
            if txt:
                comments.append(txt)
        elif marker == 0xDA:  # SOS 图像扫描数据段开始，元数据已读完
            break

    text_chunks = {f"comment_{i + 1}": c for i, c in enumerate(comments)}
    if "ImageDescription" in exif and exif["ImageDescription"]:
        text_chunks.setdefault("description", str(exif["ImageDescription"]))
    return {
        "format": "jpeg",
        "width": width,
        "height": height,
        "exif": exif,
        "text_chunks": text_chunks,
        "labels": list(text_chunks.values()),
    }


async def _invoke_vision_model_async(data: bytes, mime: str) -> str | None:
    """调用系统配置的视觉模型将票据或图表转为结构化 Markdown 表格。"""
    from langchain_core.messages import HumanMessage

    from app.db.base import SessionLocal
    from app.engine.state import message_text
    from app.providers.budget import MAX_OUTPUT_TOKENS, wrap_budget_fallback
    from app.providers.factory import ModelSpec, get_chat_model

    b64 = base64.b64encode(data).decode("ascii")
    msg = HumanMessage(
        content=[
            {"type": "text", "text": VISION_TABLE_PROMPT},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]
    )
    try:
        spec = ModelSpec(max_tokens=MAX_OUTPUT_TOKENS)
        async with SessionLocal() as session:
            model, model_id = await get_chat_model(session, spec)
        model = wrap_budget_fallback(model, spec, model_id, fallback=4096, get_model=get_chat_model)
        reply = await model.ainvoke([msg])
        out = message_text(reply).strip()
        return out or None
    except Exception:  # noqa: BLE001
        logger.debug("视觉模型多模态抽取未成功，回退本地元数据结果", exc_info=True)
        return None


def _run_vision_sync(data: bytes, mime: str) -> str | None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_invoke_vision_model_async(data, mime))
    # 当前已在事件循环内时，放到独立工作线程运行新的事件循环，避免阻塞或重入报错
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(lambda: asyncio.run(_invoke_vision_model_async(data, mime)))
        return fut.result(timeout=30.0)


def _format_markdown_summary(info: dict[str, Any], filename: str, vision_md: str | None) -> str:
    fmt = str(info.get("format") or "image").upper()
    header_bits = [f"格式：{fmt}"]
    if info.get("width") and info.get("height"):
        header_bits.append(f"尺寸：{info['width']}×{info['height']}")
    if info.get("color_type"):
        header_bits.append(f"色彩：{info['color_type']}")

    lines: list[str] = [f"### 图像结构化解析（{filename or fmt}）", " ｜ ".join(header_bits)]

    exif = info.get("exif") or {}
    if exif:
        exif_items = [f"{k}={v}" for k, v in exif.items()]
        lines.append("EXIF 元数据：" + "，".join(exif_items))

    text_chunks = info.get("text_chunks") or {}
    if text_chunks:
        lines.append("内嵌文本块：")
        for k, v in text_chunks.items():
            if v:
                lines.append(f"- {k}：{v}")

    labels = info.get("labels") or []
    if info.get("format") == "svg" and labels:
        lines.append("SVG 文本标签：")
        for lb in labels:
            lines.append(f"- {lb}")

    if vision_md:
        lines.append("")
        lines.append(vision_md.strip())

    return "\n".join(lines).strip()


def extract_multimodal(
    data: bytes,
    mime: str = "",
    filename: str = "",
    *,
    use_vision: bool | None = None,
    vision_callable: Callable[[bytes, str, str], str | None] | None = None,
) -> MultimodalResult:
    """提取 SVG、PNG、JPEG 图像与扫描件的结构化元数据、内嵌文本及可选视觉模型 Markdown 表格。"""
    if not data:
        return MultimodalResult(
            format="empty",
            width=None,
            height=None,
            exif={},
            text_chunks={},
            labels=[],
            vision_markdown=None,
            vision_used=False,
            text="",
            markdown="",
        )

    ext = Path(filename or "").suffix.lower()
    clean_mime = (mime or "").split(";", 1)[0].strip().lower()

    if clean_mime == "image/svg+xml" or ext == ".svg" or b"<svg" in data[:1024].lower():
        info = _parse_svg(data)
        eff_mime = "image/svg+xml"
    elif clean_mime == "image/png" or ext == ".png" or data.startswith(_PNG_SIG):
        info = _parse_png(data)
        eff_mime = "image/png"
    elif clean_mime in ("image/jpeg", "image/jpg") or ext in (".jpg", ".jpeg") or data.startswith(_JPEG_SOI):
        info = _parse_jpeg(data)
        eff_mime = "image/jpeg"
    else:
        info = {
            "format": clean_mime or ext.lstrip(".") or "binary",
            "width": None,
            "height": None,
            "exif": {},
            "text_chunks": {},
            "labels": [],
        }
        eff_mime = clean_mime or "application/octet-stream"

    vision_md: str | None = None
    want_vision = vision_callable is not None or (is_vision_enabled() if use_vision is None else bool(use_vision))
    if want_vision and info.get("format") != "svg":
        if vision_callable is not None:
            vision_md = vision_callable(data, eff_mime, filename)
        else:
            vision_md = _run_vision_sync(data, eff_mime)

    summary_md = _format_markdown_summary(info, filename, vision_md)
    return MultimodalResult(
        **info,
        mime=eff_mime,
        filename=filename,
        vision_markdown=vision_md,
        vision_used=bool(vision_md),
        text=summary_md,
        markdown=summary_md,
    )
