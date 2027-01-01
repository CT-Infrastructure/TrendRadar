# coding=utf-8
"""
报告品牌资源模块

将打包在 assets/ 下的 CompleteTech 标识与 Poppins 字体转为 data URI，
使网页版 HTML 报告保持单文件、离线可用。模块导入时读取一次并常驻缓存。
"""

from base64 import b64encode
from pathlib import Path

_ASSETS_DIR = Path(__file__).parent / "assets"

_FONT_FILES = (
    (400, "Poppins-Regular-latin.woff2"),
    (500, "Poppins-Medium-latin.woff2"),
    (600, "Poppins-SemiBold-latin.woff2"),
)


def _data_uri(filename: str, mime: str) -> str:
    """读取资源文件并编码为 data URI"""
    encoded = b64encode((_ASSETS_DIR / filename).read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


MARK_DATA_URI = _data_uri("complete-tech-mark-128.png", "image/png")

FONT_FACE_CSS = "\n".join(
    f"            @font-face {{ font-family: 'Poppins'; font-style: normal; "
    f"font-weight: {weight}; font-display: swap; "
    f"src: url({_data_uri(filename, 'font/woff2')}) format('woff2'); }}"
    for weight, filename in _FONT_FILES
)
