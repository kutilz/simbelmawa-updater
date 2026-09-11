"""
Mode dosen: memantau & memvalidasi logbook mahasiswa bimbingan.

Alasan modul ini ada — UI dosen bawaan Simbelmawa punya dua cacat yang bikin
kerja dosen lambat, dan keduanya diperbaiki di sini:

  1. Tombol "Setujui Semua" / "Tolak Semua" di SPA resmi tidak berfungsi.
     ("Setujui Semua" dirender tanpa handler onClick sama sekali; "Tolak Semua"
     hanya menutup panel.) Di sini aksi massal benar-benar memanggil API,
     satu per satu, dan melaporkan berapa yang berhasil/gagal.

  2. Tabel resmi dipaginasi 10 baris dan SELALU kembali ke halaman 1 setiap
     kali satu baris divalidasi — dosen yang bekerja di halaman 4 harus
     menavigasi ulang tiap klik. Server memaksa `per_page=10` (parameter
     per_page diabaikan), jadi paginasi diratakan DI SINI: semua halaman
     ditarik sekali lalu disimpan di cache proses, dan keputusan per-baris
     memperbarui cache di tempat — tak ada refetch, tak ada lompat halaman.

Cache bersifat per-proses & per-akun (username), TTL pendek. Ini cache
tampilan, bukan sumber kebenaran: `force=True` selalu bisa menariknya ulang.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from simbelmawa import SimbelmawaClient, SimbelmawaError

# Simbelmawa menyimpan tanggal transaksi dalam UTC (mis. "…T17:00:00Z" untuk
# tanggal WIB berikutnya). Geser ke WIB sebelum diformat supaya tidak meleset sehari.
WIB = timezone(timedelta(hours=7))

STATUS_PENDING = "Belum Diproses"
STATUS_OK = "Disetujui"
STATUS_NO = "Ditolak"

# label status -> kunci internal untuk filter & styling
_STATUS_KEY = {STATUS_PENDING: "pending", STATUS_OK: "ok", STATUS_NO: "no"}

_BULAN = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
          "Jul", "Agu", "Sep", "Okt", "Nov", "Des")

IMAGE_TYPES = {"jpg", "jpeg", "png", "webp", "gif"}


def status_key(label: str | None) -> str:
    return _STATUS_KEY.get((label or "").strip(), "pending")


def entry_id_of(entry: dict) -> str:
    """ID entri, apa pun jenis logbook-nya."""
    return str(entry.get("id_catatan_harian") or entry.get("id_catatan_keuangan") or "")


# --------------------------------------------------------------- pemformatan
def _parse_tgl(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        if "T" in text:                       # ISO + zona (keuangan)
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(WIB)
        return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=WIB)
    except (ValueError, TypeError):
        return None


def fmt_tgl(value: Any) -> str:
    d = _parse_tgl(value)
    return f"{d.day} {_BULAN[d.month - 1]} {d.year}" if d else str(value or "—")


def sort_key(value: Any) -> str:
    d = _parse_tgl(value)
    return d.strftime("%Y-%m-%d") if d else ""


def fmt_rupiah(value: Any) -> str:
    try:
        v = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return str(value or "—")
    return "Rp " + f"{int(round(v)):,}".replace(",", ".")


def fmt_durasi(menit: Any) -> str:
    try:
        m = int(float(menit))
    except (TypeError, ValueError):
        return "—"
    jam, sisa = divmod(m, 60)
    if jam and sisa:
        return f"{jam} j {sisa} m"
    return f"{jam} jam" if jam else f"{sisa} menit"


def fmt_ukuran(b: Any) -> str:
    try:
        n = float(b)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _berkas_view(entry: dict) -> list[dict]:
    out = []
    for b in entry.get("berkas") or []:
        tipe = (b.get("tipe_berkas") or "").lower()
        out.append({
            "nama": b.get("nama_berkas") or "berkas",
            "url": b.get("nama_file") or "",
            "tipe": tipe,
            "is_image": tipe in IMAGE_TYPES,
            "ukuran": fmt_ukuran(b.get("ukuran_berkas")),
        })
    return out


def to_row(entry: dict, jenis: str) -> dict:
    """Entri API -> baris siap render (satu bentuk untuk kegiatan & keuangan)."""
    label = (entry.get("status_validasi_dosen") or STATUS_PENDING).strip()
    tgl_raw = entry.get("tgl_pelaksanaan") if jenis == "kegiatan" else entry.get("tgl_transaksi")
    row = {
        "id": entry_id_of(entry),
        "jenis": jenis,
        "status": label,
        "skey": status_key(label),
        "pending": status_key(label) == "pending",
        "tgl": fmt_tgl(tgl_raw),
        "tgl_sort": sort_key(tgl_raw),
        "berkas": _berkas_view(entry),
    }
    if jenis == "kegiatan":
        try:
            capaian = int(float(entry.get("persentase_capaian") or 0))
        except (TypeError, ValueError):
            capaian = 0
        row.update({
            "judul": (entry.get("kegiatan_yg_dilakukan") or "").strip() or "(tanpa uraian)",
            "durasi": fmt_durasi(entry.get("menit_pelaksanaan")),
            "capaian": capaian,
        })
    else:
        row.update({
            "judul": (entry.get("keterangan") or "").strip() or "(tanpa keterangan)",
            "satuan": entry.get("satuan") or "",
            "qty": entry.get("jumlah") or "",
            "harga": fmt_rupiah(entry.get("harga_satuan")),
            "total": fmt_rupiah(entry.get("total")),
            "total_num": _as_float(entry.get("total")),
            "ada_bukti": bool(entry.get("is_ada_bukti")),
        })
    return row


def _as_float(value: Any) -> float:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------ hasil aksi
class BulkResult:
    """Ringkasan aksi massal: berapa sukses, berapa gagal, dan kenapa."""

    def __init__(self, setuju: bool):
        self.setuju = setuju
        self.ok = 0
        self.gagal = 0
        self.errors: list[str] = []

    @property
    def total(self) -> int:
        return self.ok + self.gagal

    def pesan(self) -> str:
        kata = "disetujui" if self.setuju else "ditolak"
        if not self.total:
            return "Tidak ada entri yang diproses."
        if not self.gagal:
            return f"{self.ok} entri {kata}."
        if not self.ok:
            return f"Gagal: {self.errors[0][:120]}"
        return f"{self.ok} entri {kata}, {self.gagal} gagal — {self.errors[0][:90]}"


# --------------------------------------------------------------------- service
class DosenReview:
    """Sumber data layar dosen: tarik semua halaman sekali, simpan, validasi."""

    def __init__(self, ttl: float = 90.0):
        self._cache: dict[tuple[str, str, str], dict] = {}
        self._lock = threading.Lock()
        self._ttl = ttl

    # ------------------------------------------------------------- pengambilan
    def entries(self, client: SimbelmawaClient, username: str, jenis: str,
                id_usulan: str, force: bool = False) -> dict:
        """Semua entri lintas halaman + info jadwal. Dari cache bila masih segar."""
        key = (username, jenis, id_usulan)
        with self._lock:
            hit = self._cache.get(key)
            if hit and not force and time.time() - hit["ts"] < self._ttl:
                return hit
        data, info = client.iter_dosen_entries(jenis, id_usulan)
        bundle = {"entries": data, "info": info, "ts": time.time()}
        with self._lock:
            self._cache[key] = bundle
        return bundle

    def invalidate(self, username: str, jenis: str | None = None,
                   id_usulan: str | None = None) -> None:
        with self._lock:
            for key in list(self._cache):
                if key[0] != username:
                    continue
                if jenis and key[1] != jenis:
                    continue
                if id_usulan and key[2] != id_usulan:
                    continue
                self._cache.pop(key, None)

    def _patch_status(self, username: str, jenis: str, id_usulan: str,
                      entry_id: str, label: str) -> dict | None:
        """Perbarui status satu entri di cache — inilah pengganti refetch.

        Karena baris yang sama tetap di tempatnya, dosen tidak kehilangan posisi
        gulir maupun filter setelah menekan Setujui/Tolak.
        """
        with self._lock:
            hit = self._cache.get((username, jenis, id_usulan))
            if not hit:
                return None
            for entry in hit["entries"]:
                if entry_id_of(entry) == entry_id:
                    entry["status_validasi_dosen"] = label
                    return entry
        return None

    # ------------------------------------------------------------------ aksi
    def validasi(self, client: SimbelmawaClient, username: str, jenis: str,
                 id_usulan: str, entry_id: str, setuju: bool) -> dict | None:
        """Setujui/tolak satu entri, lalu selaraskan cache. Raise SimbelmawaError bila gagal."""
        client.set_validasi_dosen(jenis, id_usulan, entry_id, setuju)
        return self._patch_status(username, jenis, id_usulan, entry_id,
                                  STATUS_OK if setuju else STATUS_NO)

    def validasi_banyak(self, client: SimbelmawaClient, username: str, jenis: str,
                        id_usulan: str, entry_ids: list[str], setuju: bool) -> BulkResult:
        """Aksi massal yang benar-benar jalan (versi resmi tombolnya mati).

        Dikirim satu per satu karena API tidak punya endpoint batch. Satu entri
        gagal tidak menghentikan sisanya — kegagalan dikumpulkan lalu dilaporkan.
        """
        res = BulkResult(setuju)
        for entry_id in entry_ids:
            try:
                self.validasi(client, username, jenis, id_usulan, entry_id, setuju)
                res.ok += 1
            except SimbelmawaError as e:
                res.gagal += 1
                res.errors.append(str(e))
            except Exception as e:  # noqa: BLE001 — satu baris jangan menjegal batch
                res.gagal += 1
                res.errors.append(repr(e))
        return res

    # ------------------------------------------------------------------ tampilan
    def view(self, client: SimbelmawaClient, username: str, jenis: str,
             id_usulan: str, force: bool = False) -> dict:
        """Baris + ringkasan untuk dirender."""
        bundle = self.entries(client, username, jenis, id_usulan, force=force)
        rows = [to_row(e, jenis) for e in bundle["entries"]]
        rows.sort(key=lambda r: r["tgl_sort"], reverse=True)
        counts = {"pending": 0, "ok": 0, "no": 0}
        for r in rows:
            counts[r["skey"]] += 1
        info = bundle.get("info") or {}
        jadwal = info.get("info_jadwal") or {}
        return {
            "rows": rows,
            "counts": counts,
            "total": len(rows),
            "pending_ids": [r["id"] for r in rows if r["pending"]],
            "jadwal_pesan": jadwal.get("pesan") or "",
            "aktif": bool(info.get("is_kegiatan_aktif")),
            "fetched_at": bundle["ts"],
        }
