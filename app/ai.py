"""
Lapisan AI untuk PKM Manager — dengan grounding deterministik.

Dua kemampuan yang dipakai UI:
  - read_nota()         : ekstrak item/harga/qty dari foto nota/struk keuangan
  - autofill_kegiatan() : susun deskripsi kegiatan dari catatan singkat + berkas

Provider default: Gemini (sesuai desain). Aktif bila GEMINI_API_KEY diset —
panggilan REST langsung pakai httpx (sudah jadi dependency), tanpa SDK tambahan.
Tanpa kunci, fungsi tetap mengembalikan hasil heuristik deterministik supaya UI
sepenuhnya berfungsi untuk demo/offline.

PRINSIP KEPERCAYAAN (anti-halusinasi):
  - Model BOLEH mengembalikan null bila satu field tak terbaca — tidak dipaksa menebak.
  - Confidence TIDAK pernah dikarang. Tiap field dinilai oleh cek deterministik:
        ok      -> "Terverifikasi"  (lolos cek: konsisten/valid, dari model live)
        check   -> "Perlu cek"      (ada tapi tak bisa diverifikasi / tak konsisten)
        missing -> "Tak terbaca"    (kosong / model mengaku tak bisa baca)
  - Cek: total == harga × qty, tanggal valid & tak di masa depan, angka benar-benar ada.
  - Jalur heuristik (tanpa kunci) TAK PERNAH "ok" — paling tinggi "check": itu tebakan,
    bukan pembacaan.
  - autofill_kegiatan TIDAK mengarang persen capaian / menit (tak ada sumbernya);
    field itu dibiarkan kosong agar diisi manual.

CATATAN: hasil AI SELALU ditandai `ai_draft` di store dan WAJIB di-review anggota
sebelum bisa disinkron ke Simbelmawa — AI tidak pernah menulis langsung ke server.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")
_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Status grounding per field (dipakai template untuk badge & peringatan).
OK = "ok"            # terverifikasi cek deterministik
CHECK = "check"      # ada, tapi belum/ tak terverifikasi — wajib dilihat
MISSING = "missing"  # tak terbaca / model mengaku tak tahu

_STATUS_LABEL = {OK: "Terverifikasi", CHECK: "Perlu cek", MISSING: "Tak terbaca"}


def _key() -> str:
    return os.getenv("GEMINI_API_KEY", "").strip()


def is_live() -> bool:
    """True bila kunci AI tersedia (pakai model sungguhan, bukan heuristik)."""
    return bool(_key())


def provider_label() -> str:
    return f"Gemini · {GEMINI_MODEL}" if is_live() else "Heuristik lokal (tanpa kunci AI)"


def status_label(status: str) -> str:
    return _STATUS_LABEL.get(status, "Perlu cek")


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
        "generationConfig": {"temperature": 0.0, "response_mime_type": "application/json"},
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
    Ekstrak SEMUA baris item dari satu nota/struk dengan grounding deterministik.

    Satu nota umumnya berisi banyak item (mis. 5 barang + admin + ongkir). Tiap
    item dikembalikan sebagai baris tersendiri agar bisa jadi banyak entri logbook.

    Kembalikan dict siap pakai UI:
        {store, tgl, live, warnings: [str],
         items: [{keterangan, satuan, harga, qty, total, fields, needs_review}, ...]}
    """
    prompt = (
        "Kamu asisten pembukuan PKM. Baca nota/struk belanja ini dan ekstrak SEMUA "
        "baris item belanja sebagai array. Satu nota biasanya punya beberapa item — "
        "pisahkan tiap barang menjadi satu item. Biaya admin, biaya layanan, dan "
        "ongkos kirim (ongkir) DIMASUKKAN sebagai item tersendiri (qty 1). "
        f"Catatan dari pengguna: \"{note or '-'}\". "
        "Gunakan angka Rupiah TANPA titik/koma. Tanggal transaksi satu untuk seluruh nota. "
        "PENTING: jika sebuah nilai tidak terbaca dengan yakin, kembalikan null untuk "
        "field itu — JANGAN menebak. Lebih baik null daripada salah."
    )
    schema = (
        'Balas HANYA JSON: {"store": str|null, "tgl": "YYYY-MM-DD"|null, '
        '"items": [{"keterangan": str|null, "satuan": str|null, "harga": int|null, '
        '"qty": int|null, "total": int|null}]}. Sertakan SEMUA item; jangan gabungkan.'
    )
    data = _gemini(prompt, berkas_path, schema)
    live = data is not None
    if not data:
        data = _heuristic_nota(berkas_path, note)

    tgl_raw = (data.get("tgl") or "").strip()
    tgl, tgl_status, tgl_hint = _check_date(tgl_raw)
    store_name = str(data.get("store") or "").strip() or "NOTA"

    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        # bentuk lama / heuristik: satu item dari field tingkat-atas
        raw_items = [data]

    warnings: list[str] = []
    if not live:
        warnings.append("Tanpa kunci AI: nilai di bawah adalah tebakan kasar, wajib dicek.")
    if tgl_status != OK and tgl_hint:
        warnings.append(tgl_hint)

    items: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            continue
        item = _build_nota_item(raw, note if idx == 1 else "", tgl, tgl_status,
                                tgl_hint, live, idx, warnings)
        items.append(item)

    if not items:  # jaga-jaga: selalu ada minimal satu baris untuk diisi
        items.append(_build_nota_item({}, note, tgl, tgl_status, tgl_hint, live, 1, warnings))

    return {
        "store": store_name,
        "tgl": tgl,
        "live": live,
        "warnings": warnings,
        "items": items,
    }


def _build_nota_item(raw: dict[str, Any], note: str, tgl: str, tgl_status: str,
                     tgl_hint: str, live: bool, idx: int,
                     warnings: list[str]) -> dict[str, Any]:
    """Susun satu baris item nota + status grounding per field."""
    harga = _to_int_opt(raw.get("harga"))
    qty = _to_int_opt(raw.get("qty"))
    total = _to_int_opt(raw.get("total"))
    satuan = (str(raw.get("satuan") or "").strip() or "pcs")
    keterangan = str(raw.get("keterangan") or note or "").strip()

    expected = (harga * qty) if (harga is not None and qty is not None) else None
    arith_consistent = (
        expected is not None and total is not None
        and abs(expected - total) <= max(1, round(0.01 * max(total, 1)))
    )

    def num_status(val: int | None) -> str:
        if val is None:
            return MISSING
        if live and arith_consistent:
            return OK
        return CHECK

    harga_status = num_status(harga)
    qty_status = num_status(qty)
    total_status = num_status(total)

    label = f"Item {idx}"
    if expected is not None and total is not None and not arith_consistent:
        warnings.append(
            f"{label}: harga × qty = {_rp(expected)}, tapi total {_rp(total)} — tak cocok.")
        harga_status = total_status = qty_status = CHECK
    elif total is None and (harga is not None or qty is not None):
        warnings.append(f"{label}: total tak terbaca — isi/cek manual.")

    ket_status = CHECK if keterangan else MISSING
    fields = [
        {"label": "Keterangan", "value": keterangan or "—", "status": ket_status,
         "hint": "Periksa ejaan & maksud terhadap berkas."},
        {"label": "Harga", "value": _rp(harga), "status": harga_status,
         "hint": "" if harga_status == OK else "Cocokkan dengan angka di nota."},
        {"label": "Qty", "value": f"{qty if qty is not None else '—'} {satuan}",
         "status": qty_status, "hint": ""},
        {"label": "Total", "value": _rp(total), "status": total_status,
         "hint": "" if total_status == OK else "Pastikan = harga × qty."},
    ]
    return {
        "keterangan": keterangan,
        "satuan": satuan,
        "harga": str(harga) if harga is not None else "",
        "qty": str(qty) if qty is not None else "",
        "total": str(total) if total is not None else "",
        "fields": fields,
        "needs_review": any(f["status"] != OK for f in fields),
    }


# --------------------------------------------------------------- kegiatan draft
def autofill_kegiatan(note: str = "", filename: str = "",
                      context: str = "") -> dict[str, Any]:
    """
    Susun draft kegiatan. AI HANYA menulis deskripsi (nilai tambah nyatanya);
    persen capaian & menit TIDAK dikarang — dibiarkan kosong untuk diisi manual.

    `context` = ringkasan proyek + kegiatan sebelumnya, supaya kalimat draft
    nyambung secara LINEAR dengan alur kegiatan tim (bukan kalimat lepas).

    Kembalikan {kegiatan, capaian, menit, tgl, live, needs_review, warnings, fields}.
    """
    prompt = (
        "Kamu asisten logbook PKM. Dari catatan singkat dan nama berkas, tulis SATU "
        "kalimat kegiatan yang jelas & formal untuk logbook harian. JANGAN mengarang "
        "angka persen capaian atau durasi menit — itu hanya diketahui anggota. "
        "Jika tanggal tidak jelas, kembalikan null. "
        + (f"Konteks proyek & kegiatan sebelumnya (agar kalimat nyambung "
           f"linear):\n{context}\n" if context else "")
        + f"Catatan: \"{note or '-'}\". Berkas: \"{filename or '-'}\"."
    )
    schema = 'Balas HANYA JSON: {"kegiatan": str, "tgl": "YYYY-MM-DD"|null}.'
    data = _gemini(prompt, None, schema)
    live = data is not None
    if not data:
        data = _heuristic_kegiatan(note, filename)

    kegiatan = str(data.get("kegiatan") or note or "").strip()
    tgl_raw = (data.get("tgl") or "").strip()
    tgl, tgl_status, tgl_hint = _check_date(tgl_raw)

    warnings: list[str] = ["Persen capaian & menit tidak diisi AI — isi manual sesuai fakta."]
    if not live:
        warnings.insert(0, "Tanpa kunci AI: deskripsi disusun heuristik, periksa kalimatnya.")

    return {
        "kegiatan": kegiatan or "Kegiatan pengembangan proyek",
        # sengaja kosong: AI tak punya dasar untuk angka ini
        "capaian": "",
        "menit": "",
        "tgl": tgl,
        "live": live,
        "needs_review": True,
        "warnings": warnings,
        "fields": [
            {"label": "Kegiatan", "value": kegiatan or "—",
             "status": CHECK if kegiatan else MISSING,
             "hint": "Periksa kalimatnya sebelum simpan."},
            {"label": "Tanggal", "value": tgl or "—", "status": tgl_status, "hint": tgl_hint},
            {"label": "% Capaian", "value": "—", "status": MISSING, "hint": "Isi manual."},
            {"label": "Menit", "value": "—", "status": MISSING, "hint": "Isi manual."},
        ],
    }


# --------------------------------------------------------------- rencana / plan
# Fase generik proyek PKM — dipakai jalur heuristik (tanpa kunci AI) untuk
# menyusun "draf kasar" timeline yang linear & berurutan.
_PKM_PHASES = [
    ("Studi literatur & persiapan", 14),
    ("Perancangan / desain solusi", 14),
    ("Pengadaan alat & bahan", 10),
    ("Pengembangan / implementasi", 21),
    ("Pengujian & pengambilan data", 14),
    ("Evaluasi & perbaikan", 10),
    ("Penyusunan laporan & luaran", 14),
]
_PLAN_COLORS = ["indigo", "teal", "amber", "rose", "violet", "cyan", "lime"]


def plan_kegiatan(judul: str = "", skema: str = "", tahun: str = "",
                  existing: list[str] | None = None,
                  mulai: str = "") -> dict[str, Any]:
    """
    Susun "draf kasar" rencana kegiatan sebagai blok jadwal LINEAR (berurutan,
    tak tumpang tindih). Ini perencanaan — TIDAK pernah disinkron ke Simbelmawa.

    Kembalikan {blocks: [{judul, tgl_mulai, tgl_selesai, catatan, warna}], live}.
    """
    start = _parse_date(mulai) or date.today()
    existing = existing or []
    prompt = (
        "Kamu perencana proyek PKM. Susun rencana kegiatan KASAR sebagai blok "
        "jadwal yang BERURUTAN & LINEAR (tahap berikutnya mulai setelah tahap "
        "sebelumnya, boleh sedikit beririsan). 5–7 blok. Mulai dari "
        f"{start.isoformat()}. "
        f"Proyek: \"{judul or '-'}\" (skema {skema or '-'}, tahun {tahun or '-'}). "
        + (f"Sudah ada rencana: {', '.join(existing)}. Jangan duplikat.\n"
           if existing else "")
        + "Tiap blok punya judul kegiatan ringkas + rentang tanggal masuk akal."
    )
    schema = (
        'Balas HANYA JSON: {"blocks": [{"judul": str, "tgl_mulai": "YYYY-MM-DD", '
        '"tgl_selesai": "YYYY-MM-DD", "catatan": str}]}.'
    )
    data = _gemini(prompt, None, schema)
    live = data is not None
    raw = (data or {}).get("blocks") if isinstance(data, dict) else None
    blocks: list[dict[str, Any]] = []

    if live and isinstance(raw, list):
        for i, b in enumerate(raw):
            if not isinstance(b, dict):
                continue
            m = _parse_date(str(b.get("tgl_mulai") or ""))
            s = _parse_date(str(b.get("tgl_selesai") or ""))
            judul_b = str(b.get("judul") or "").strip()
            if not (judul_b and m):
                continue
            if not s or s < m:
                s = m + timedelta(days=7)
            blocks.append({
                "judul": judul_b[:120], "tgl_mulai": m.isoformat(),
                "tgl_selesai": s.isoformat(), "catatan": str(b.get("catatan") or "").strip(),
                "warna": _PLAN_COLORS[i % len(_PLAN_COLORS)],
            })

    if not blocks:                       # fallback heuristik: fase generik berurutan
        live = False
        cur = start
        for i, (judul_b, dur) in enumerate(_PKM_PHASES):
            end = cur + timedelta(days=dur - 1)
            blocks.append({
                "judul": judul_b, "tgl_mulai": cur.isoformat(),
                "tgl_selesai": end.isoformat(),
                "catatan": "Draf kasar otomatis — sesuaikan tanggalnya.",
                "warna": _PLAN_COLORS[i % len(_PLAN_COLORS)],
            })
            cur = end + timedelta(days=1)

    return {"blocks": blocks, "live": live}


# --------------------------------------------------------------- grounding utils
def _parse_date(val: str) -> date | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val)[:10]).date()
    except (ValueError, TypeError):
        return None


def _check_date(val: str) -> tuple[str, str, str]:
    """Validasi tanggal. Kembalikan (nilai_bersih, status, hint)."""
    if not val:
        return "", MISSING, ""
    try:
        d = datetime.fromisoformat(val[:10]).date()
    except (ValueError, TypeError):
        return "", MISSING, f"Tanggal '{val}' tak terbaca — isi manual."
    today = date.today()
    if d > today:
        return d.isoformat(), CHECK, f"Tanggal {d.isoformat()} di masa depan — periksa."
    if (today - d).days > 365 * 3:
        return d.isoformat(), CHECK, f"Tanggal {d.isoformat()} terlalu lampau — periksa."
    return d.isoformat(), OK, ""


# --------------------------------------------------------------- heuristik (fallback)
def _heuristic_nota(berkas_path: str | None, note: str) -> dict[str, Any]:
    """Tebakan minimal saat tak ada kunci AI. Sengaja TIDAK mengarang nominal."""
    ket = (note or "").strip().capitalize() or None
    harga = None
    m = re.search(r"(\d[\d.\s]{2,})", note or "")
    if m:
        harga = _to_int_opt(m.group(1))
    return {"store": None, "keterangan": ket, "satuan": "pcs",
            "harga": harga, "qty": None, "total": None, "tgl": None}


def _heuristic_kegiatan(note: str, filename: str) -> dict[str, Any]:
    base = (note or Path(filename or "").stem.replace("-", " ").replace("_", " ")).strip()
    kalimat = base[:1].upper() + base[1:] if base else "Kegiatan pengembangan proyek"
    return {"kegiatan": kalimat, "tgl": None}


# --------------------------------------------------------------------- utils
def _to_int_opt(v: Any) -> int | None:
    """Int atau None — None bila tak ada/tak ada digit (biar 'tak terbaca' jujur)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    digits = re.sub(r"[^\d]", "", str(v))
    return int(digits) if digits else None


def _rp(n: Any) -> str:
    v = _to_int_opt(n)
    return f"Rp {v:,}".replace(",", ".") if v else "—"
