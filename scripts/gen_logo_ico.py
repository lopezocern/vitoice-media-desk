"""从品牌 logo 生成多分辨率 ico（16/20/24/32/40/48/64/128/256），供 exe/文件/任务栏图标使用。

压缩使用 PNG 存储（Vista+ 均支持 PNG-in-ICO），逐尺寸平滑缩放保留品牌 V 图形。

注意：ICO 目录项里的宽高必须写成真实像素（256 按规范写 0）。此前这里恒写 0，
所有尺寸都被声明成 256×256，资源管理器取 16×16 的图当 256 用，图标糊成一团。
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "app" / "assets" / "logo.png"
OUT_ICO = ROOT / "app" / "assets" / "logo.ico"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def write_ico(items: list[tuple[int, bytes]], path: Path) -> None:
    """items: [(边长, PNG 字节)]，目录项宽高写真实值（256 记作 0）。"""
    header = struct.pack("<HHH", 0, 1, len(items))
    offset = 6 + 16 * len(items)
    entries = bytearray()
    for size, png in items:
        dim = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    path.write_bytes(header + bytes(entries) + b"".join(png for _s, png in items))


def png_bytes(img) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QImageWriter

    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    w = QImageWriter(buf, b"png")
    w.write(img)
    buf.close()
    return bytes(buf.data())


def main() -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication, QPixmap

    if not SRC.exists():
        print(f"缺少源 logo: {SRC}")
        sys.exit(1)
    app = QGuiApplication([])
    src = QPixmap(str(SRC))
    if src.isNull():
        print(f"logo 解析失败: {SRC}")
        sys.exit(1)

    # 居中裁成正方形（图标容器须正方）
    edge = min(src.width(), src.height())
    src = src.copy((src.width() - edge) // 2, (src.height() - edge) // 2, edge, edge)

    pngs = [
        (s, png_bytes(src.scaled(s, s, Qt.AspectRatioMode.IgnoreAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation).toImage()))
        for s in SIZES
    ]
    write_ico(pngs, OUT_ICO)
    print(f"已生成 {OUT_ICO}（尺寸 {SIZES}）")


if __name__ == "__main__":
    main()