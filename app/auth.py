"""
Manajemen login multi-akun Simbelmawa.

Setiap pengguna login dengan akun Simbelmawa-nya sendiri. AuthManager memegang:
  - registry klien hidup per-username (token di server, bukan di cookie),
  - enkripsi password untuk fitur "Ingat saya" (Fernet, kunci dari SECRET_KEY),
  - cache daftar proyek + roster tim per-username,
  - resolusi identitas (nama & peran) langsung dari Simbelmawa.

Identitas diambil dari roster proyek: username berformat `<kode_pt>-<nomor_mahasiswa>`,
lalu dicocokkan ke `ketua` / `mahasiswa[]` yang memuat `nama` & `peran`.

Ada dua jenis akun, dibedakan lewat `GET /user` -> `active_perans[].kd_kelompok_peran`:

  "MHS" (default) — mahasiswa; memakai endpoint /mahasiswa, mengisi logbook.
  "DP"            — dosen pendamping; memakai endpoint /dosen, memvalidasi logbook.

Keduanya tidak saling tembus (endpoint lawan balas 401), jadi jenis akun ikut
menentukan sumber proyek, identitas, dan layar mana yang boleh dibuka.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from pathlib import Path

import httpx
from cryptography.fernet import Fernet, InvalidToken

from simbelmawa import (
    AuthError,
    OTPRequired,
    SimbelmawaClient,
    SimbelmawaError,
    Store,
)

# Palet warna avatar; dipilih deterministik dari nomor mahasiswa.
_PALETTE = [
    "#3B5BDB", "#0CA678", "#E8590C", "#9C36B5", "#1098AD",
    "#F08C00", "#D6336C", "#2F9E44", "#4263EB", "#7048E8",
]


# kd_kelompok_peran dari Simbelmawa.
KELOMPOK_DOSEN = "DP"
KELOMPOK_MHS = "MHS"


def initials(name: str) -> str:
    return "".join(w[0] for w in (name or "").split()[:2]).upper() or "?"


def color_for(seed: str) -> str:
    if not seed:
        return _PALETTE[0]
    n = int(hashlib.sha256(seed.encode()).hexdigest(), 16)
    return _PALETTE[n % len(_PALETTE)]


def load_secret_key(data_dir: Path, env_value: str | None) -> str:
    """SECRET_KEY stabil: pakai env bila ada, kalau tidak simpan kunci acak ke disk.

    Kunci stabil penting supaya cookie sesi DAN password "Ingat saya" tetap valid
    setelah server di-restart.
    """
    if env_value:
        return env_value
    key_file = data_dir / "secret.key"
    if key_file.exists():
        return key_file.read_text(encoding="utf-8").strip()
    key = secrets.token_hex(32)
    key_file.write_text(key, encoding="utf-8")
    return key


def nomor_of(username: str) -> str:
    """Ambil nomor_mahasiswa dari username `<kode_pt>-<nomor>`."""
    return (username or "").split("-")[-1].strip()


def _person(m: dict, ketua: bool) -> dict:
    return {
        "nomor": str(m.get("nomor_mahasiswa", "") or ""),
        "name": m.get("nama", "") or "",
        "role": m.get("peran", "") or ("Ketua Kelompok" if ketua else "Anggota"),
        "prodi": m.get("nama_program_studi", "") or "",
        "id_personal": m.get("id_personal", "") or "",
        "ketua": ketua,
    }


def _build_roster(usulan: dict) -> list[dict]:
    people: list[dict] = []
    k = usulan.get("ketua")
    if isinstance(k, dict):
        people.append(_person(k, ketua=True))
    for m in usulan.get("mahasiswa") or []:
        if isinstance(m, dict):
            people.append(_person(m, ketua=False))
    return people


class AuthManager:
    def __init__(self, store: Store, secret_key: str, cache_ttl: float = 60.0):
        self.store = store
        self._fernet = Fernet(base64.urlsafe_b64encode(
            hashlib.sha256(secret_key.encode()).digest()))
        self._clients: dict[str, SimbelmawaClient] = {}
        self._proj_cache: dict[str, dict] = {}   # username -> {"list": [...], "ts": float}
        self._cache_ttl = cache_ttl

    # ----------------------------------------------------------------- crypto
    def encrypt(self, plain: str) -> str:
        return self._fernet.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str | None:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except (InvalidToken, ValueError):
            return None

    # ------------------------------------------------------------------ login
    def login(self, username: str, password: str, remember: bool) -> dict:
        """Login & simpan akun. Raise OTPRequired/AuthError/SimbelmawaError bila gagal."""
        username = username.strip()
        client = SimbelmawaClient(username, password)
        client.login()  # raises on failure
        self._clients[username] = client
        self._proj_cache.pop(username, None)
        ident = self._resolve_identity(client, username)
        # Dosen bukan "maintainer tim" — perannya memvalidasi, bukan mengisi.
        enc = self.encrypt(password) if remember else None
        return self.store.upsert_account(
            username, ident,
            enc_password=enc, remember=remember,
            color=color_for(ident["nomor"] or username),
            maintainer=False if ident.get("kelompok") == KELOMPOK_DOSEN else None,
        )

    def logout(self, username: str) -> None:
        client = self._clients.pop(username, None)
        if client:
            client.close()
        self._proj_cache.pop(username, None)
        if username:
            self.store.clear_remember(username)  # lupakan password, simpan baris untuk roster

    # --------------------------------------------------------------- klien
    def client_for(self, username: str | None) -> SimbelmawaClient | None:
        """Klien hidup untuk username. Rebuild dari password tersimpan bila perlu
        (mis. setelah server restart). None bila tak bisa (tak diingat / gagal)."""
        if not username:
            return None
        client = self._clients.get(username)
        if client is not None:
            return client  # token auto-refresh ditangani SimbelmawaClient sendiri
        acc = self.store.get_account(username)
        if not acc or not acc["remember"] or not acc["enc_password"]:
            return None
        pwd = self.decrypt(acc["enc_password"])
        if pwd is None:
            return None
        client = SimbelmawaClient(username, pwd)
        try:
            client.login()
        except (SimbelmawaError, httpx.HTTPError, OSError):
            # Upstream/jaringan lagi mati: anggap saja belum login. Dicoba lagi
            # di request berikutnya, bukan meledakkan pemanggilnya.
            return None
        self._clients[username] = client
        return client

    def warm_remembered(self) -> int:
        """Pra-login akun yang diingat (best-effort) saat startup. Kembalikan jumlah sukses.

        Tidak pernah raise: dipanggil dari startup hook, dan exception di sana
        bikin uvicorn exit lalu systemd restart-loop tanpa henti.
        """
        ok = 0
        try:
            accounts = self.store.remembered_accounts()
        except Exception:
            return 0
        for acc in accounts:
            try:
                if self.client_for(acc["username"]) is not None:
                    ok += 1
            except Exception:
                continue
        return ok

    # ------------------------------------------------------------ jenis akun
    def kelompok(self, username: str | None) -> str:
        """'DP' bila akun dosen pendamping, 'MHS' bila mahasiswa."""
        if not username:
            return KELOMPOK_MHS
        acc = self.store.get_account(username)
        return (acc["kelompok"] if acc else "") or KELOMPOK_MHS

    def is_dosen(self, username: str | None) -> bool:
        return self.kelompok(username) == KELOMPOK_DOSEN

    @staticmethod
    def _kelompok_from_whoami(who: dict) -> str:
        """Baca kd_kelompok_peran dari `GET /user`. Default mahasiswa."""
        for peran in who.get("active_perans") or []:
            kd = (peran.get("kd_kelompok_peran") or "").strip().upper()
            if kd == KELOMPOK_DOSEN:
                return KELOMPOK_DOSEN
        return KELOMPOK_MHS

    # -------------------------------------------------------- proyek & roster
    def projects(self, username: str | None, force: bool = False) -> list[dict]:
        """Daftar proyek (dengan roster) milik akun. [] bila tak login."""
        if not username:
            return []
        cache = self._proj_cache.get(username)
        if not force and cache and time.time() - cache["ts"] < self._cache_ttl:
            return cache["list"]
        client = self.client_for(username)
        if not client:
            return cache["list"] if cache else []
        try:
            out = self._fetch_projects(client, self.kelompok(username))
            self._proj_cache[username] = {"list": out, "ts": time.time()}
            return out
        except SimbelmawaError:
            self._proj_cache[username] = {"list": [], "ts": time.time()}
            return []

    @staticmethod
    def _fetch_projects(client: SimbelmawaClient,
                        kelompok: str = KELOMPOK_MHS) -> list[dict]:
        """Proyek + roster, dari endpoint yang sesuai jenis akun.

        Dosen melihat semua usulan bimbingannya (bisa lebih dari satu tim);
        mahasiswa hanya usulan timnya sendiri.
        """
        if kelompok == KELOMPOK_DOSEN:
            usulan = client.list_dosen_usulan()
        else:
            usulan = client.list_kegiatan() + client.list_keuangan()
        seen: dict[str, dict] = {}
        for u in usulan:
            idu = u.get("id_usulan_kegiatan")
            if not idu or idu in seen:
                continue
            seen[idu] = {
                "id_usulan": idu,
                "judul": u.get("judul", "(tanpa judul)"),
                "skema": u.get("nama_skema", ""),
                "tahun": str(u.get("tahun", "")),
                "roster": _build_roster(u),
                "dosen": (u.get("dosen") or {}).get("nama", ""),
                "dana": u.get("dana_disetujui", ""),
            }
        return list(seen.values())

    def _resolve_identity(self, client: SimbelmawaClient, username: str) -> dict:
        """Identitas asli dari Simbelmawa, sesuai jenis akun."""
        try:
            who = client.whoami()
        except SimbelmawaError:
            who = {}
        kelompok = self._kelompok_from_whoami(who)
        if kelompok == KELOMPOK_DOSEN:
            return self._identity_dosen(client, username, who)
        return self._identity_mahasiswa(client, username)

    @staticmethod
    def _identity_dosen(client: SimbelmawaClient, username: str, who: dict) -> dict:
        """Dosen: nama bergelar dari `/user`, prodi dari blok `dosen` di usulan."""
        personal = who.get("personal") or {}
        nama = personal.get("nama_gelar") or personal.get("nama") or username
        prodi = ""
        try:
            for u in client.list_dosen_usulan():
                d = u.get("dosen") or {}
                if d.get("nama_program_studi"):
                    prodi = d["nama_program_studi"]
                    break
        except SimbelmawaError:
            pass
        return {
            "nomor": nomor_of(username),          # NIDN
            "nama": nama,
            "peran": "Dosen Pendamping",
            "kelompok": KELOMPOK_DOSEN,
            "id_personal": personal.get("id_personal", "") or who.get("id_personal", ""),
            "prodi": prodi,
        }

    def _identity_mahasiswa(self, client: SimbelmawaClient, username: str) -> dict:
        """Cari diri sendiri di roster (cocokkan nomor_mahasiswa) -> nama & peran asli."""
        nomor = nomor_of(username)
        try:
            projects = self._fetch_projects(client, KELOMPOK_MHS)
        except SimbelmawaError:
            projects = []
        for p in projects:
            for person in p["roster"]:
                if person["nomor"] and person["nomor"] == nomor:
                    return {
                        "nomor": nomor, "nama": person["name"], "peran": person["role"],
                        "kelompok": KELOMPOK_MHS,
                        "id_personal": person["id_personal"], "prodi": person["prodi"],
                    }
        # tak ketemu di roster: tetap simpan dengan nama = username
        return {"nomor": nomor, "nama": username, "peran": "", "kelompok": KELOMPOK_MHS,
                "id_personal": "", "prodi": ""}
