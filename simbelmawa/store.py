"""
Penyimpanan lokal (SQLite) untuk filler + synchronizer.

Dua peran:
  1. Antrian isian lokal yang BELUM disinkron (status='pending') -> di-push ke Simbelmawa.
  2. Cache entri remote hasil pull, supaya UI bisa nampilin tanpa hit API terus.

status entri lokal: pending -> synced (sukses) | error (gagal, lihat kolom error)
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kegiatan (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_usulan TEXT NOT NULL,
    kegiatan_yg_dilakukan TEXT NOT NULL,
    persentase_capaian TEXT NOT NULL,
    menit_pelaksanaan TEXT NOT NULL,
    tgl_pelaksanaan TEXT NOT NULL,
    berkas_path TEXT,
    remote_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    ai_draft INTEGER NOT NULL DEFAULT 0,   -- 1 = draft AI, perlu review anggota
    oleh TEXT,                             -- nama anggota yang mengisi
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS keuangan (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_usulan TEXT NOT NULL,
    keterangan TEXT NOT NULL,
    tgl_transaksi TEXT NOT NULL,
    satuan TEXT NOT NULL,
    harga_satuan TEXT NOT NULL,
    qty TEXT NOT NULL,
    total TEXT NOT NULL,
    berkas_path TEXT,
    remote_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    ai_draft INTEGER NOT NULL DEFAULT 0,
    oleh TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS remote_cache (
    jenis TEXT NOT NULL,          -- 'kegiatan' | 'keuangan'
    id_usulan TEXT NOT NULL,
    payload TEXT NOT NULL,        -- JSON list entri remote
    fetched_at REAL NOT NULL,
    PRIMARY KEY (jenis, id_usulan)
);

-- Anggota tim manual (override/cadangan di samping roster dari Simbelmawa).
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'Anggota',
    initials TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#3B5BDB',
    maintainer INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

-- Akun Simbelmawa per-pengguna (multi-account). Identitas & peran diambil
-- langsung dari Simbelmawa; enc_password hanya terisi bila "Ingat saya" dicentang.
CREATE TABLE IF NOT EXISTS accounts (
    username TEXT PRIMARY KEY,         -- <kode_pt>-<nomor_mahasiswa>, mis. 001034-2401479
    nomor TEXT,                        -- nomor_mahasiswa (bagian setelah '-')
    nama TEXT,                         -- nama lengkap dari Simbelmawa
    peran TEXT,                        -- peran dari Simbelmawa (Ketua Kelompok / Anggota N)
    kelompok TEXT,                     -- kd_kelompok_peran: 'DP' = dosen pendamping, 'MHS' = mahasiswa
    id_personal TEXT,
    prodi TEXT,
    enc_password TEXT,                 -- password terenkripsi (Fernet); NULL bila tak diingat
    remember INTEGER NOT NULL DEFAULT 0,
    color TEXT NOT NULL DEFAULT '#3B5BDB',
    maintainer INTEGER NOT NULL DEFAULT 0,
    last_login REAL,
    created_at REAL NOT NULL
);

-- Rencana / "draf kasar" kegiatan: blok jadwal di timeline yang TIDAK pernah
-- disinkron ke Simbelmawa. Murni perencanaan (boleh dibuat AI atau user). Bisa
-- "dipromosikan" jadi entri kegiatan resmi saat sudah terlaksana.
CREATE TABLE IF NOT EXISTS rencana (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_usulan TEXT NOT NULL,
    judul TEXT NOT NULL,
    tgl_mulai TEXT NOT NULL,
    tgl_selesai TEXT NOT NULL,
    warna TEXT NOT NULL DEFAULT 'indigo',
    catatan TEXT,
    sumber TEXT NOT NULL DEFAULT 'user',   -- 'user' | 'ai'
    promoted INTEGER NOT NULL DEFAULT 0,    -- 1 = sudah dipromosikan ke logbook
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- Antrian arsip: berkas yang di-"drop" anggota, menunggu ditarik maintainer
-- ke tabel logbook. processed=1 setelah masuk ke kegiatan/keuangan.
CREATE TABLE IF NOT EXISTS arsip (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_usulan TEXT NOT NULL,
    jenis TEXT NOT NULL,          -- 'keg' | 'keu'
    filename TEXT NOT NULL,
    berkas_path TEXT,
    oleh TEXT NOT NULL,
    note TEXT,
    tgl TEXT,
    processed INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

-- Berkas per entri logbook (kegiatan/keuangan). Simbelmawa mengizinkan sampai
-- 10 berkas per entri; tabel ini menyimpan SEMUA berkas suatu baris. Kolom
-- berkas_path di tabel kegiatan/keuangan tetap menyimpan berkas pertama (primary)
-- untuk thumbnail & pembacaan nota.
CREATE TABLE IF NOT EXISTS entry_berkas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jenis TEXT NOT NULL,          -- 'kegiatan' | 'keuangan'
    row_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    filename TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""

def fmt_num(value) -> str:
    """Angka bulat tanpa '.0' (rupiah tak berdesimal); selain itu apa adanya."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(f)) if f.is_integer() else str(f)


def _display_name(path: str | None) -> str:
    """Nama tampil berkas: buang prefiks timestamp '<ms>-' dari nama tersimpan."""
    if not path:
        return ""
    name = Path(path).name
    return name.split("-", 1)[-1] if "-" in name else name


FIELDS = {
    "kegiatan": [
        "kegiatan_yg_dilakukan", "persentase_capaian",
        "menit_pelaksanaan", "tgl_pelaksanaan",
    ],
    "keuangan": [
        "keterangan", "tgl_transaksi", "satuan",
        "harga_satuan", "qty", "total",
    ],
}


class Store:
    def __init__(self, path: str | Path = "data/simbelmawa.db"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()

    # --------------------------------------------------------------- helpers
    def _now(self) -> float:
        return time.time()

    def _migrate(self) -> None:
        """Tambah kolom baru ke DB lama (CREATE IF NOT EXISTS tak meng-ALTER)."""
        for table, col, decl in (
            ("kegiatan", "ai_draft", "INTEGER NOT NULL DEFAULT 0"),
            ("kegiatan", "oleh", "TEXT"),
            ("kegiatan", "arsip_id", "INTEGER"),
            ("keuangan", "ai_draft", "INTEGER NOT NULL DEFAULT 0"),
            ("keuangan", "oleh", "TEXT"),
            ("keuangan", "arsip_id", "INTEGER"),
            ("accounts", "kelompok", "TEXT"),
        ):
            cols = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        # Backfill entry_berkas dari berkas_path lama (idempotent: hanya bila belum ada).
        for jenis in ("kegiatan", "keuangan"):
            rows = self.db.execute(
                f"SELECT id, berkas_path FROM {jenis} "
                "WHERE berkas_path IS NOT NULL AND berkas_path <> ''").fetchall()
            for r in rows:
                exists = self.db.execute(
                    "SELECT 1 FROM entry_berkas WHERE jenis=? AND row_id=?",
                    (jenis, r["id"])).fetchone()
                if not exists:
                    self.db.execute(
                        "INSERT INTO entry_berkas (jenis, row_id, path, filename, created_at) "
                        "VALUES (?,?,?,?,?)",
                        (jenis, r["id"], r["berkas_path"],
                         _display_name(r["berkas_path"]), self._now()))

    def add(self, jenis: str, id_usulan: str, data: dict[str, Any],
            berkas_path: str | None = None, ai_draft: bool = False,
            oleh: str | None = None, arsip_id: int | None = None) -> int:
        cols = ["id_usulan", *FIELDS[jenis], "berkas_path", "status",
                "ai_draft", "oleh", "arsip_id", "created_at", "updated_at"]
        vals = [id_usulan, *[str(data.get(f, "")) for f in FIELDS[jenis]],
                berkas_path, "pending", 1 if ai_draft else 0, oleh, arsip_id,
                self._now(), self._now()]
        placeholders = ",".join("?" * len(cols))
        cur = self.db.execute(
            f"INSERT INTO {jenis} ({','.join(cols)}) VALUES ({placeholders})", vals
        )
        self.db.commit()
        row_id = cur.lastrowid
        # berkas pertama -> catat juga di entry_berkas (sumber tunggal daftar berkas)
        if berkas_path:
            self.add_berkas(jenis, row_id, berkas_path)
        return row_id

    def update_fields(self, jenis: str, row_id: int, data: dict[str, Any]) -> None:
        """Tulis sebagian field; hitung ulang total keuangan; reset error->pending."""
        row = self.get(jenis, row_id)
        if not row:
            return
        merged = {**row, **{k: str(v) for k, v in data.items() if k in FIELDS[jenis]}}
        if jenis == "keuangan":
            try:
                h, q = float(merged["harga_satuan"] or 0), float(merged["qty"] or 0)
                if h and q:
                    merged["total"] = fmt_num(h * q)
            except (TypeError, ValueError):
                pass
        sets = ", ".join(f"{f}=?" for f in FIELDS[jenis])
        args = [merged[f] for f in FIELDS[jenis]]
        # entri yang sempat 'error' lalu diedit -> kembali antri 'pending'
        status_clause = ", status='pending', error=NULL" if row["status"] == "error" else ""
        self.db.execute(
            f"UPDATE {jenis} SET {sets}{status_clause}, updated_at=? WHERE id=?",
            [*args, self._now(), row_id],
        )
        self.db.commit()

    def list(self, jenis: str, id_usulan: str | None = None,
             status: str | None = None) -> list[dict]:
        q = f"SELECT * FROM {jenis}"
        clauses, args = [], []
        if id_usulan:
            clauses.append("id_usulan = ?"); args.append(id_usulan)
        if status:
            clauses.append("status = ?"); args.append(status)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY id DESC"
        return [dict(r) for r in self.db.execute(q, args).fetchall()]

    def get(self, jenis: str, row_id: int) -> dict | None:
        r = self.db.execute(f"SELECT * FROM {jenis} WHERE id = ?", (row_id,)).fetchone()
        return dict(r) if r else None

    def pending(self, jenis: str, id_usulan: str | None = None) -> list[dict]:
        """Antrian siap sinkron: status pending DAN bukan draft AI (perlu review)."""
        rows = self.list(jenis, id_usulan=id_usulan, status="pending")
        return [r for r in rows if not r.get("ai_draft")]

    def mark_ai_draft(self, jenis: str, row_id: int, data: dict[str, Any]) -> None:
        """Isi field hasil AI dan tandai baris sebagai draft yang perlu di-review."""
        self.update_fields(jenis, row_id, data)
        self.db.execute(
            f"UPDATE {jenis} SET ai_draft=1, status='pending', error=NULL, updated_at=? "
            "WHERE id=?", (self._now(), row_id),
        )
        self.db.commit()

    def accept_draft(self, jenis: str, row_id: int) -> None:
        """Anggota mengonfirmasi draft AI -> jadi entri pending biasa."""
        self.db.execute(
            f"UPDATE {jenis} SET ai_draft=0, status='pending', updated_at=? WHERE id=?",
            (self._now(), row_id),
        )
        self.db.commit()

    def clear_ai_draft(self, jenis: str, row_id: int) -> None:
        """Lepas tanda draft AI (mis. setelah user mengedit/meninjau baris).

        Hanya menyentuh baris yang memang masih draft, supaya entri 'synced'
        atau 'error' tak ikut berubah statusnya.
        """
        self.db.execute(
            f"UPDATE {jenis} SET ai_draft=0, updated_at=? WHERE id=? AND ai_draft=1",
            (self._now(), row_id),
        )
        self.db.commit()

    def mark_synced(self, jenis: str, row_id: int, remote_id: str | None) -> None:
        self.db.execute(
            f"UPDATE {jenis} SET status='synced', remote_id=?, error=NULL, updated_at=? "
            "WHERE id=?", (remote_id, self._now(), row_id),
        )
        self.db.commit()

    def mark_error(self, jenis: str, row_id: int, error: str) -> None:
        self.db.execute(
            f"UPDATE {jenis} SET status='error', error=?, updated_at=? WHERE id=?",
            (error[:1000], self._now(), row_id),
        )
        self.db.commit()

    def reset_to_pending(self, jenis: str, row_id: int) -> None:
        self.db.execute(
            f"UPDATE {jenis} SET status='pending', error=NULL, updated_at=? WHERE id=?",
            (self._now(), row_id),
        )
        self.db.commit()

    def delete(self, jenis: str, row_id: int) -> None:
        row = self.get(jenis, row_id)
        if row and row.get("arsip_id"):
            self.db.execute("UPDATE arsip SET processed=0 WHERE id=?", (row["arsip_id"],))
        self.db.execute("DELETE FROM entry_berkas WHERE jenis=? AND row_id=?", (jenis, row_id))
        self.db.execute(f"DELETE FROM {jenis} WHERE id=?", (row_id,))
        self.db.commit()

    # --------------------------------------------------------- berkas per entri
    def add_berkas(self, jenis: str, row_id: int, path: str,
                   filename: str | None = None) -> int:
        """Tambah satu berkas ke entri. Set berkas_path (primary) bila masih kosong."""
        filename = filename or _display_name(path)
        cur = self.db.execute(
            "INSERT INTO entry_berkas (jenis, row_id, path, filename, created_at) "
            "VALUES (?,?,?,?,?)",
            (jenis, row_id, path, filename, self._now()),
        )
        row = self.get(jenis, row_id)
        if row is not None and not row.get("berkas_path"):
            self.db.execute(f"UPDATE {jenis} SET berkas_path=? WHERE id=?", (path, row_id))
        self.db.commit()
        return cur.lastrowid

    def list_berkas(self, jenis: str, row_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM entry_berkas WHERE jenis=? AND row_id=? ORDER BY id",
            (jenis, row_id))]

    def count_berkas(self, jenis: str, row_id: int) -> int:
        r = self.db.execute(
            "SELECT COUNT(*) AS c FROM entry_berkas WHERE jenis=? AND row_id=?",
            (jenis, row_id)).fetchone()
        return int(r["c"]) if r else 0

    def get_berkas(self, berkas_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM entry_berkas WHERE id=?", (berkas_id,)).fetchone()
        return dict(r) if r else None

    def delete_berkas(self, jenis: str, row_id: int, berkas_id: int) -> None:
        """Hapus satu berkas; perbarui berkas_path primary ke berkas tersisa pertama."""
        self.db.execute(
            "DELETE FROM entry_berkas WHERE id=? AND jenis=? AND row_id=?",
            (berkas_id, jenis, row_id))
        rest = self.list_berkas(jenis, row_id)
        primary = rest[0]["path"] if rest else None
        self.db.execute(f"UPDATE {jenis} SET berkas_path=? WHERE id=?", (primary, row_id))
        self.db.commit()

    # ----------------------------------------------------------- remote cache
    def save_remote(self, jenis: str, id_usulan: str, payload_json: str) -> None:
        self.db.execute(
            "INSERT INTO remote_cache (jenis, id_usulan, payload, fetched_at) "
            "VALUES (?,?,?,?) ON CONFLICT(jenis, id_usulan) DO UPDATE SET "
            "payload=excluded.payload, fetched_at=excluded.fetched_at",
            (jenis, id_usulan, payload_json, self._now()),
        )
        self.db.commit()

    def get_remote(self, jenis: str, id_usulan: str) -> dict | None:
        r = self.db.execute(
            "SELECT * FROM remote_cache WHERE jenis=? AND id_usulan=?",
            (jenis, id_usulan),
        ).fetchone()
        return dict(r) if r else None

    def counts(self, jenis: str, id_usulan: str | None = None) -> dict[str, int]:
        """Hitung per status. Draft AID dipisah dari 'pending' (belum siap sinkron)."""
        out = {"pending": 0, "synced": 0, "error": 0, "ai": 0, "total": 0}
        for r in self.list(jenis, id_usulan=id_usulan):
            out["total"] += 1
            if r.get("ai_draft"):
                out["ai"] += 1
            else:
                out[r["status"]] = out.get(r["status"], 0) + 1
        return out

    def sum_total(self, id_usulan: str | None = None) -> float:
        """Total rupiah keuangan tercatat (lokal)."""
        s = 0.0
        for r in self.list("keuangan", id_usulan=id_usulan):
            try:
                s += float(r["total"] or 0)
            except (TypeError, ValueError):
                pass
        return s

    # -------------------------------------------------------------- members
    def seed_members(self) -> None:
        pass  # tidak ada anggota default; tambah lewat UI

    def list_members(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM members ORDER BY maintainer DESC, id ASC")]

    def get_member(self, member_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
        return dict(r) if r else None

    def add_member(self, name: str, role: str, maintainer: bool = False,
                   color: str = "#3B5BDB") -> int:
        initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
        cur = self.db.execute(
            "INSERT INTO members (name, role, initials, color, maintainer, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (name, role or "Anggota", initials, color, 1 if maintainer else 0, self._now()),
        )
        self.db.commit()
        return cur.lastrowid

    def delete_member(self, member_id: int) -> None:
        self.db.execute("DELETE FROM members WHERE id=?", (member_id,))
        self.db.commit()

    def update_member(self, member_id: int, name: str, role: str, maintainer: bool) -> None:
        initials = "".join(w[0] for w in name.split()[:2]).upper() or "?"
        self.db.execute(
            "UPDATE members SET name=?, role=?, initials=?, maintainer=? WHERE id=?",
            (name, role or "Anggota", initials, 1 if maintainer else 0, member_id),
        )
        self.db.commit()

    # ------------------------------------------------------------- accounts
    def upsert_account(self, username: str, ident: dict, *, enc_password: str | None,
                       remember: bool, color: str | None = None,
                       maintainer: bool | None = None) -> dict:
        """Simpan/segarkan akun Simbelmawa. `ident` = {nama, peran, nomor, id_personal, prodi}."""
        existing = self.get_account(username)
        color = color or (existing["color"] if existing else None) or "#3B5BDB"
        if maintainer is None:
            maintainer = (existing["maintainer"] if existing else 0) or \
                ("ketua" in (ident.get("peran", "") or "").lower())
        created = existing["created_at"] if existing else self._now()
        self.db.execute(
            "INSERT INTO accounts (username, nomor, nama, peran, kelompok, id_personal, prodi, "
            "enc_password, remember, color, maintainer, last_login, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET nomor=excluded.nomor, nama=excluded.nama, "
            "peran=excluded.peran, kelompok=excluded.kelompok, "
            "id_personal=excluded.id_personal, prodi=excluded.prodi, "
            "enc_password=excluded.enc_password, remember=excluded.remember, "
            "color=excluded.color, maintainer=excluded.maintainer, last_login=excluded.last_login",
            (username, ident.get("nomor", ""), ident.get("nama", ""), ident.get("peran", ""),
             ident.get("kelompok", ""), ident.get("id_personal", ""), ident.get("prodi", ""),
             enc_password, 1 if remember else 0, color, 1 if maintainer else 0,
             self._now(), created),
        )
        self.db.commit()
        return self.get_account(username)

    def get_account(self, username: str) -> dict | None:
        r = self.db.execute("SELECT * FROM accounts WHERE username=?", (username,)).fetchone()
        return dict(r) if r else None

    def list_accounts(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM accounts ORDER BY maintainer DESC, last_login DESC")]

    def account_for_nomor(self, nomor: str) -> dict | None:
        if not nomor:
            return None
        r = self.db.execute("SELECT * FROM accounts WHERE nomor=?", (str(nomor),)).fetchone()
        return dict(r) if r else None

    def remembered_accounts(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM accounts WHERE remember=1 AND enc_password IS NOT NULL")]

    def clear_remember(self, username: str) -> None:
        """Lupakan password tersimpan (mis. saat logout) tapi pertahankan baris akun."""
        self.db.execute(
            "UPDATE accounts SET remember=0, enc_password=NULL WHERE username=?", (username,))
        self.db.commit()

    def forget_account(self, username: str) -> None:
        self.db.execute("DELETE FROM accounts WHERE username=?", (username,))
        self.db.commit()

    # ---------------------------------------------------------------- arsip
    def add_arsip(self, id_usulan: str, jenis: str, filename: str, oleh: str,
                  note: str = "", tgl: str = "", berkas_path: str | None = None) -> int:
        cur = self.db.execute(
            "INSERT INTO arsip (id_usulan, jenis, filename, berkas_path, oleh, note, "
            "tgl, processed, created_at) VALUES (?,?,?,?,?,?,?,0,?)",
            (id_usulan, jenis, filename, berkas_path, oleh, note, tgl, self._now()),
        )
        self.db.commit()
        return cur.lastrowid

    def list_arsip(self, id_usulan: str | None = None, jenis: str | None = None,
                   processed: bool | None = None, oleh: str | None = None) -> list[dict]:
        q, clauses, args = "SELECT * FROM arsip", [], []
        if id_usulan:
            clauses.append("id_usulan=?"); args.append(id_usulan)
        if jenis:
            clauses.append("jenis=?"); args.append(jenis)
        if processed is not None:
            clauses.append("processed=?"); args.append(1 if processed else 0)
        if oleh:
            clauses.append("oleh=?"); args.append(oleh)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY id DESC"
        return [dict(r) for r in self.db.execute(q, args)]

    def get_arsip(self, arsip_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM arsip WHERE id=?", (arsip_id,)).fetchone()
        return dict(r) if r else None

    def mark_arsip_processed(self, arsip_id: int) -> None:
        self.db.execute("UPDATE arsip SET processed=1 WHERE id=?", (arsip_id,))
        self.db.commit()

    def delete_arsip(self, arsip_id: int) -> None:
        self.db.execute("DELETE FROM arsip WHERE id=?", (arsip_id,))
        self.db.commit()

    # --------------------------------------------------------------- rencana
    def add_rencana(self, id_usulan: str, judul: str, tgl_mulai: str, tgl_selesai: str,
                    warna: str = "indigo", catatan: str = "", sumber: str = "user") -> int:
        now = self._now()
        cur = self.db.execute(
            "INSERT INTO rencana (id_usulan, judul, tgl_mulai, tgl_selesai, warna, "
            "catatan, sumber, promoted, created_at, updated_at) VALUES (?,?,?,?,?,?,?,0,?,?)",
            (id_usulan, judul, tgl_mulai, tgl_selesai, warna, catatan, sumber, now, now),
        )
        self.db.commit()
        return cur.lastrowid

    def list_rencana(self, id_usulan: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM rencana", []
        if id_usulan:
            q += " WHERE id_usulan=?"; args.append(id_usulan)
        q += " ORDER BY tgl_mulai ASC, id ASC"
        return [dict(r) for r in self.db.execute(q, args)]

    def get_rencana(self, rid: int) -> dict | None:
        r = self.db.execute("SELECT * FROM rencana WHERE id=?", (rid,)).fetchone()
        return dict(r) if r else None

    def update_rencana(self, rid: int, data: dict[str, Any]) -> None:
        allowed = ("judul", "tgl_mulai", "tgl_selesai", "warna", "catatan", "promoted")
        fields = {k: data[k] for k in allowed if k in data}
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(
            f"UPDATE rencana SET {sets}, updated_at=? WHERE id=?",
            [*fields.values(), self._now(), rid],
        )
        self.db.commit()

    def delete_rencana(self, rid: int) -> None:
        self.db.execute("DELETE FROM rencana WHERE id=?", (rid,))
        self.db.commit()

    def close(self) -> None:
        self.db.close()
