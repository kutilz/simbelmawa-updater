"""
Render halaman PDF nota menjadi gambar PNG, supaya UI bisa menampilkannya
sebagai <img> yang bisa di-zoom & di-pan (seragam dengan foto struk).

Fitur OPSIONAL: bergantung pada PyMuPDF (`fitz`). Bila paket tak terpasang atau
render gagal, `available()` False dan caller jatuh kembali ke tautan unduh PDF
biasa — app tetap berjalan tanpa dependensi ini.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_IMPORT_ERR: str | None = None


@lru_cache(maxsize=1)
def available() -> bool:
    """True bila PyMuPDF bisa di-import (cek sekali, hasilnya di-cache)."""
    global _IMPORT_ERR
    try:
        import fitz  # noqa: F401  (PyMuPDF)
        return True
    except Exception as e:  # noqa: BLE001 - paket opsional
        _IMPORT_ERR = repr(e)
        return False


def page_count(pdf_path: str | Path) -> int:
    """Jumlah halaman PDF; 0 bila tak terbaca / PyMuPDF tak ada."""
    if not available():
        return 0
    import fitz
    try:
        with fitz.open(str(pdf_path)) as doc:
            return doc.page_count
    except Exception:  # noqa: BLE001
        return 0


def render_png(pdf_path: str | Path, page: int = 0, zoom: float = 2.0) -> bytes | None:
    """
    Render satu halaman PDF -> PNG (bytes). None bila gagal / PyMuPDF tak ada.
    `zoom` 2.0 ~ 144 DPI: cukup tajam untuk dibaca + di-zoom lagi di klien.
    """
    if not available():
        return None
    import fitz
    try:
        with fitz.open(str(pdf_path)) as doc:
            if doc.page_count == 0:
                return None
            idx = max(0, min(page, doc.page_count - 1))
            mat = fitz.Matrix(zoom, zoom)
            pix = doc.load_page(idx).get_pixmap(matrix=mat, alpha=False)
            return pix.tobytes("png")
    except Exception:  # noqa: BLE001
        return None
