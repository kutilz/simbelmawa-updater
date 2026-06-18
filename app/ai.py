"""
Lapisan AI untuk PKM Manager.

Dua kemampuan yang dipakai UI:
  - read_nota()         : ekstrak item/harga/qty dari foto nota/struk keuangan
  - autofill_kegiatan() : susun deskripsi kegiatan dari catatan singkat + berkas

Provider default: Gemini (sesuai desain). Aktif bila GEMINI_API_KEY diset —
panggilan REST langsung pakai httpx (sudah jadi dependency), tanpa SDK tambahan.
Tanpa kunci, fungsi tetap mengembalikan hasil heuristik deterministik supaya UI
sepenuhnya berfungsi untuk demo/offline; hasilnya ditandai keyakinan rendah.

CATATAN: hasil AI SELALU ditandai `ai_draft` di store dan WAJIB di-review anggota
sebelum bisa disinkron ke Simbelmawa — AI tidak pernah menulis langsung ke server.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
from pathlib import Path
from typing import Any

import httpx

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")
_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _key() -> str:
    return os.getenv("GEMINI_API_KEY", "").strip()


def is_live() -> bool:
    """True bila kunci AI tersedia (pakai model sungguhan, bukan heuristik)."""
    return bool(_key())


def provider_label() -> str:
    return f"Gemini · {GEMINI_MODEL}" if is_live() else "Heuristik lokal (tanpa kunci AI)"


# --------------------------------------------------------------------- Gemini
def _gemini(prompt: str, berkas_path: str | None, schema_hint: str) -> dict[str, Any] | None:
    """Panggil Gemini generateContent dan kembalikan JSON terstruktur (atau None)."""
    key = _key()
    if not key:
        return None
    parts: list[dict[str, Any]] = [{"text": prompt + "\n\n" + schema_hint}]
    p = Path(berkas_path) if berkas_path else None
    if p and p.is_file() and (p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".pdf"}):
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        parts.append({
            "inline_data": {
                "mime_type": mime,
                "data": base64.b64encode(p.read_bytes()).decode(),
            }
        })
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.2, "response_mime_type": "application/json"},
    }
    try:
        r = httpx.post(
            _ENDPOINT.format(model=GEMINI_MODEL),
            params={"key": key}, json=body, timeout=45.0,
        )
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(_strip_fence(text))
    except Exception:
        return None


def _strip_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    return text.strip()


# ----------------------------------------------------------------- nota / struk
def read_nota(berkas_path: str | None, note: str = "") -> dict[str, Any]:
    """
    Ekstrak data transaksi dari nota. Kembalikan dict siap pakai UI:
        {store, keterangan, satuan, harga, qty, total, tgl, live, fields[]}
    fields = [{label, value, conf}] untuk preview di drawer.
    """
    prompt = (
        "Kamu asisten pembukuan PKM. Baca nota/struk belanja ini dan ekstrak satu "
        "baris pengeluaran utama. Catatan dari pengguna: "
        f"\"{note or '-'}\". Gunakan Rupiah tanpa titik/koma untuk angka."
    )
    schema = (
        'Balas HANYA JSON: {"store": str, "keterangan": str, "satuan": str, '
        '"harga": int, "qty": int, "total": int, "tgl": "YYYY-MM-DD"}.'
    )
    data = _gemini(prompt, berkas_path, schema)
    live = data is not None
    if not data:
        data = _heuristic_nota(berkas_path, note)
    harga = _to_int(data.get("harga"))
    qty = _to_int(data.get("qty")) or 1
    total = _to_int(data.get("total")) or (harga * qty if harga else 0)
    out = {
        "store": str(data.get("store") or "NOTA"),
        "keterangan": str(data.get("keterangan") or note or "Pembelian"),
        "satuan": str(data.get("satuan") or "pcs"),
        "harga": str(harga or ""),
        "qty": str(qty or ""),
        "total": str(total or ""),
        "tgl": str(data.get("tgl") or ""),
        "live": live,
    }
    conf = (lambda hi, lo: hi if live else lo)
    out["fields"] = [
        {"label": "Keterangan", "value": out["keterangan"], "conf": conf("95%", "60%")},
        {"label": "Tanggal", "value": out["tgl"] or "—", "conf": conf("92%", "40%")},
        {"label": "Harga satuan", "value": _rp(harga), "conf": conf("97%", "55%")},
        {"label": "Qty / Satuan", "value": f"{qty} {out['satuan']}", "conf": conf("89%", "50%")},
    ]
    return out


# --------------------------------------------------------------- kegiatan draft
def autofill_kegiatan(note: str = "", filename: str = "") -> dict[str, Any]:
    """Susun draft baris kegiatan. Kembalikan {kegiatan, capaian, menit, tgl, live}."""
    prompt = (
        "Kamu asisten logbook PKM. Dari catatan singkat dan nama berkas, tulis satu "
        "kalimat kegiatan yang jelas dan formal untuk logbook harian, lalu perkirakan "
        f"persen capaian (0-100) dan durasi menit. Catatan: \"{note or '-'}\". "
        f"Berkas: \"{filename or '-'}\"."
    )
    schema = ('Balas HANYA JSON: {"kegiatan": str, "capaian": int, '
              '"menit": int, "tgl": "YYYY-MM-DD"}.')
    data = _gemini(prompt, None, schema)
    live = data is not None
    if not data:
        data = _heuristic_kegiatan(note, filename)
    return {
        "kegiatan": str(data.get("kegiatan") or note or "Kegiatan pengembangan proyek"),
        "capaian": str(_to_int(data.get("capaian")) or 50),
        "menit": str(_to_int(data.get("menit")) or 120),
        "tgl": str(data.get("tgl") or ""),
        "live": live,
    }


# --------------------------------------------------------------- heuristik (fallback)
def _heuristic_nota(berkas_path: str | None, note: str) -> dict[str, Any]:
    """Tebakan sederhana saat tak ada kunci AI — biar UI tetap jalan."""
    ket = (note or "Pembelian komponen").strip().capitalize()
    harga = 50000
    m = re.search(r"(\d[\d.\s]{2,})", note or "")
    if m:
        harga = _to_int(m.group(1)) or harga
    return {"store": "NOTA (perkiraan)", "keterangan": ket, "satuan": "pcs",
            "harga": harga, "qty": 1, "total": harga, "tgl": ""}


def _heuristic_kegiatan(note: str, filename: str) -> dict[str, Any]:
    base = (note or Path(filename or "kegiatan").stem.replace("-", " ").replace("_", " ")).strip()
    kalimat = base[:1].upper() + base[1:] if base else "Kegiatan pengembangan proyek"
    return {"kegiatan": kalimat, "capaian": 50, "menit": 120, "tgl": ""}


# --------------------------------------------------------------------- utils
def _to_int(v: Any) -> int:
    if v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    digits = re.sub(r"[^\d]", "", str(v))
    return int(digits) if digits else 0


def _rp(n: Any) -> str:
    v = _to_int(n)
    return f"Rp {v:,}".replace(",", ".") if v else "—"
