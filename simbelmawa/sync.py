"""
Synchronizer: jembatan antara Store lokal dan SimbelmawaClient.

Alur:
  pull(jenis, id_usulan)  -> tarik entri remote, simpan ke cache lokal
  push(jenis, id_usulan)  -> kirim semua entri 'pending' ke Simbelmawa,
                             tandai 'synced' (sukses) atau 'error' (gagal)

push aman dipanggil berulang (idempotent terhadap status lokal): hanya entri
ber-status 'pending' yang dikirim. Entri yang sudah 'synced' dilewati.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .client import SimbelmawaClient, SimbelmawaError
from .store import Store


@dataclass
class PushResult:
    ok: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.ok + self.failed


class Synchronizer:
    def __init__(self, client: SimbelmawaClient, store: Store):
        self.client = client
        self.store = store

    # ------------------------------------------------------------------ pull
    def pull(self, jenis: str, id_usulan: str) -> list[dict[str, Any]]:
        if jenis == "kegiatan":
            entries = self.client.iter_kegiatan_entries(id_usulan)
        elif jenis == "keuangan":
            entries = self.client.iter_keuangan_entries(id_usulan)
        else:
            raise ValueError(f"jenis tak dikenal: {jenis}")
        self.store.save_remote(jenis, id_usulan, json.dumps(entries))
        return entries

    # ------------------------------------------------------------------ push
    def push(self, jenis: str, id_usulan: str | None = None) -> PushResult:
        res = PushResult()
        for row in self.store.pending(jenis, id_usulan=id_usulan):
            try:
                remote = self._send_one(jenis, row)
                remote_id = self._extract_remote_id(remote)
                self.store.mark_synced(jenis, row["id"], remote_id)
                res.ok += 1
            except SimbelmawaError as e:
                self.store.mark_error(jenis, row["id"], str(e))
                res.failed += 1
                res.errors.append(f"#{row['id']}: {e}")
            except Exception as e:  # noqa: BLE001 - jangan biarkan satu baris menjegal batch
                self.store.mark_error(jenis, row["id"], repr(e))
                res.failed += 1
                res.errors.append(f"#{row['id']}: {e!r}")
        return res

    def push_one(self, jenis: str, row_id: int) -> PushResult:
        res = PushResult()
        row = self.store.get(jenis, row_id)
        if not row or row["status"] == "synced":
            return res
        try:
            remote = self._send_one(jenis, row)
            self.store.mark_synced(jenis, row_id, self._extract_remote_id(remote))
            res.ok += 1
        except Exception as e:  # noqa: BLE001
            self.store.mark_error(jenis, row_id, str(e))
            res.failed += 1
            res.errors.append(str(e))
        return res

    # ---------------------------------------------------------------- delete
    def delete_remote(self, jenis: str, id_usulan: str, entry_id: str) -> dict:
        if jenis == "kegiatan":
            return self.client.delete_kegiatan(id_usulan, entry_id)
        if jenis == "keuangan":
            return self.client.delete_keuangan(id_usulan, entry_id)
        raise ValueError(f"jenis tak dikenal: {jenis}")

    @staticmethod
    def entry_id(entry: dict) -> str | None:
        for k in ("id_catatan_keuangan", "id_catatan_harian",
                  "id_logbook", "id", "uuid"):
            if entry.get(k):
                return str(entry[k])
        return None

    # --------------------------------------------------------------- internal
    def _send_one(self, jenis: str, row: dict) -> dict:
        # Semua berkas entri (Simbelmawa terima sampai 10 per entri).
        paths = [b["path"] for b in self.store.list_berkas(jenis, row["id"])]
        if not paths and row.get("berkas_path"):
            paths = [row["berkas_path"]]
        files = paths or None
        if jenis == "kegiatan":
            # AI sengaja tak mengisi capaian/menit (tak ada sumbernya). Bila anggota
            # menerima draft tanpa mengisinya, kirim "0" (non-jawaban jujur) — jangan
            # biarkan kosong yang bisa ditolak server.
            return self.client.create_kegiatan(
                row["id_usulan"],
                kegiatan_yg_dilakukan=row["kegiatan_yg_dilakukan"],
                persentase_capaian=row["persentase_capaian"] or "0",
                menit_pelaksanaan=row["menit_pelaksanaan"] or "0",
                tgl_pelaksanaan=row["tgl_pelaksanaan"],
                files=files,
            )
        if jenis == "keuangan":
            return self.client.create_keuangan(
                row["id_usulan"],
                keterangan=row["keterangan"],
                tgl_transaksi=row["tgl_transaksi"],
                satuan=row["satuan"],
                harga_satuan=row["harga_satuan"],
                qty=row["qty"],
                total=row["total"],
                files=files,
            )
        raise ValueError(f"jenis tak dikenal: {jenis}")

    @staticmethod
    def _extract_remote_id(resp: dict | None) -> str | None:
        if not isinstance(resp, dict):
            return None
        data = resp.get("data", resp)
        if isinstance(data, dict):
            for k in ("id_catatan_keuangan", "id_catatan_harian",
                      "id_logbook", "id", "uuid"):
                if data.get(k):
                    return str(data[k])
        return None
