"""
Klien API Simbelmawa (Logbook Mahasiswa).

Endpoint & field di-reverse-engineer dari SPA resmi
(https://simbelmawa.kemdiktisaintek.go.id/v2). Semua write pakai
multipart/form-data persis seperti front-end aslinya.

Kontrak yang sudah divalidasi live:

  POST /api/auth/login                 (multipart: username, password)
       -> { access_token, token_type, expires_in,
            requires_otp?, email_masked?, requires_email_setup?,
            active_perans?: [{id_peran, nama_peran}] }

  GET  /api/mahasiswa/logbook-kegiatan
  GET  /api/mahasiswa/logbook-keuangan
       -> { data: [ { id_usulan_kegiatan, judul, tahun, mahasiswa[...] } ] }

  GET  /api/mahasiswa/logbook-{jenis}/{id_usulan}/isi-logbook?page=N
       -> paginasi Laravel { data, meta, links, is_kegiatan_aktif }

  POST /api/mahasiswa/logbook-kegiatan/{id_usulan}/isi-logbook   (create)
       fields: kegiatan_yg_dilakukan, persentase_capaian,
               menit_pelaksanaan, tgl_pelaksanaan,
               berkas_catatan_harian[] (file, opsional, multi)

  POST /api/mahasiswa/logbook-keuangan/{id_usulan}/isi-logbook   (create)
       fields: keterangan, tgl_transaksi, satuan, harga_satuan,
               qty, total, berkas_catatan_keuangan[] (file, opsional, multi)

  POST /api/mahasiswa/logbook-{jenis}/{id_usulan}/isi-logbook/{entry_id}
       update -> sama + field _method=PATCH (spoofing ala Laravel)
"""

from __future__ import annotations

import mimetypes
import ssl
import time
from pathlib import Path
from typing import Any, Iterable

import httpx

DEFAULT_BASE_URL = "https://simbelmawa.kemdiktisaintek.go.id/api"


def _make_ssl_context() -> "ssl.SSLContext | bool":
    """
    Windows: pakai trust store OS lewat `truststore` (CA gov ada di sini).
    Linux/Mac: CA gov Indonesia sering tidak ada di bundle sistem -> skip verify.
    """
    import sys
    if sys.platform == "win32":
        try:
            import truststore  # type: ignore
            return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except Exception:
            pass
    return False


class SimbelmawaError(Exception):
    """Error umum dari API Simbelmawa."""


class AuthError(SimbelmawaError):
    """Username / password salah, atau sesi tidak bisa diperbarui."""


class OTPRequired(SimbelmawaError):
    """Akun butuh verifikasi OTP via email sebelum dapat token."""

    def __init__(self, email_masked: str | None = None):
        self.email_masked = email_masked
        super().__init__(
            f"Akun butuh OTP (dikirim ke {email_masked or 'email terdaftar'}). "
            "Login otomatis tidak bisa dilanjutkan tanpa kode OTP."
        )


def _guess_part(path: str | Path) -> tuple[str, bytes, str]:
    """Baca file jadi tuple multipart (filename, bytes, content_type)."""
    p = Path(path)
    if not p.is_file():
        raise SimbelmawaError(f"Berkas tidak ditemukan: {p}")
    ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    return (p.name, p.read_bytes(), ctype)


class SimbelmawaClient:
    """
    Klien stateful: simpan token, auto-login & auto-refresh saat 401 / kedaluwarsa.

    Pemakaian:
        c = SimbelmawaClient("001034-2401479", "916629")
        c.login()
        for lb in c.list_kegiatan():
            print(lb["judul"])
    """

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
    ):
        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self._token: str | None = None
        self._token_exp: float = 0.0
        self._http = httpx.Client(
            timeout=timeout, follow_redirects=True, verify=_make_ssl_context()
        )

    # ------------------------------------------------------------------ auth
    def login(self) -> dict[str, Any]:
        """Login dan simpan access_token. Raise AuthError / OTPRequired bila gagal."""
        parts = [
            ("username", (None, self.username)),
            ("password", (None, self.password)),
        ]
        r = self._http.post(f"{self.base_url}/auth/login", files=parts)
        if r.status_code == 400:
            raise AuthError("Username atau Password salah.")
        if r.status_code >= 500:
            raise SimbelmawaError(f"Server error saat login: HTTP {r.status_code}")
        data = self._json(r)

        if data.get("requires_otp"):
            raise OTPRequired(data.get("email_masked"))
        if data.get("requires_email_setup"):
            raise AuthError("Akun butuh setup/verifikasi email dulu di web resmi.")

        token = data.get("access_token")
        if not token:
            raise AuthError(f"Respons login tak terduga: {data}")

        self._token = token
        # beri buffer 60 dtk sebelum kedaluwarsa
        self._token_exp = time.time() + int(data.get("expires_in", 18000)) - 60
        return data

    @property
    def token(self) -> str | None:
        return self._token

    def set_token(self, token: str, expires_in: int = 18000) -> None:
        """Pakai token yang sudah ada (mis. hasil login manual yang lewat OTP)."""
        self._token = token
        self._token_exp = time.time() + int(expires_in) - 60

    def _ensure_token(self) -> str:
        if not self._token or time.time() >= self._token_exp:
            self.login()
        assert self._token
        return self._token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._ensure_token()}",
            "Accept": "application/json",
        }

    # --------------------------------------------------------------- request
    def _request(self, method: str, path: str, *, retry_auth: bool = True,
                 retry_transient: bool = True, **kw):
        url = f"{self.base_url}{path}"
        headers = {**self._headers(), **kw.pop("headers", {})}
        try:
            r = self._http.request(method, url, headers=headers, **kw)
        except httpx.TransportError:
            # koneksi keep-alive basi diputus server -> coba sekali lagi
            if retry_transient:
                return self._request(method, path, retry_auth=retry_auth,
                                     retry_transient=False, **kw)
            raise
        if r.status_code == 401 and retry_auth:
            # token basi -> login ulang sekali
            self._token = None
            self.login()
            return self._request(method, path, retry_auth=False, **kw)
        if r.status_code >= 400:
            raise SimbelmawaError(
                f"{method} {path} -> HTTP {r.status_code}: {r.text[:300]}"
            )
        if r.status_code == 204 or not r.content:
            return {"status": True}  # sukses tanpa body (mis. DELETE)
        return self._json(r)

    @staticmethod
    def _json(r: httpx.Response) -> dict[str, Any]:
        try:
            return r.json()
        except Exception:
            raise SimbelmawaError(f"Respons bukan JSON (HTTP {r.status_code}): {r.text[:200]}")

    @staticmethod
    def _multipart(fields: dict[str, Any], file_field: str | None,
                   files: Iterable[str | Path] | None):
        parts: list[tuple[str, Any]] = []
        for k, v in fields.items():
            if v is None:
                continue
            parts.append((k, (None, str(v))))
        if file_field and files:
            for f in files:
                parts.append((file_field, _guess_part(f)))
        return parts

    # --------------------------------------------------------------- logbooks
    def list_kegiatan(self) -> list[dict[str, Any]]:
        """Daftar logbook KEGIATAN (satu per usulan/proposal)."""
        return self._request("GET", "/mahasiswa/logbook-kegiatan").get("data", [])

    def list_keuangan(self) -> list[dict[str, Any]]:
        """Daftar logbook KEUANGAN."""
        return self._request("GET", "/mahasiswa/logbook-keuangan").get("data", [])

    def get_kegiatan_entries(self, id_usulan: str, page: int = 1) -> dict[str, Any]:
        return self._request(
            "GET", f"/mahasiswa/logbook-kegiatan/{id_usulan}/isi-logbook?page={page}"
        )

    def get_keuangan_entries(self, id_usulan: str, page: int = 1) -> dict[str, Any]:
        return self._request(
            "GET", f"/mahasiswa/logbook-keuangan/{id_usulan}/isi-logbook?page={page}"
        )

    def iter_kegiatan_entries(self, id_usulan: str) -> list[dict[str, Any]]:
        return self._iter_all(self.get_kegiatan_entries, id_usulan)

    def iter_keuangan_entries(self, id_usulan: str) -> list[dict[str, Any]]:
        return self._iter_all(self.get_keuangan_entries, id_usulan)

    @staticmethod
    def _iter_all(getter, id_usulan: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = getter(id_usulan, page=page)
            out.extend(resp.get("data", []))
            meta = resp.get("meta", {})
            if page >= int(meta.get("last_page", page) or page):
                break
            page += 1
        return out

    # ----------------------------------------------------------- create/update
    def create_kegiatan(
        self,
        id_usulan: str,
        *,
        kegiatan_yg_dilakukan: str,
        persentase_capaian: float | int | str,
        menit_pelaksanaan: int | str,
        tgl_pelaksanaan: str,  # format YYYY-MM-DD
        files: Iterable[str | Path] | None = None,
    ) -> dict[str, Any]:
        fields = {
            "kegiatan_yg_dilakukan": kegiatan_yg_dilakukan,
            "persentase_capaian": persentase_capaian,
            "menit_pelaksanaan": menit_pelaksanaan,
            "tgl_pelaksanaan": tgl_pelaksanaan,
        }
        parts = self._multipart(fields, "berkas_catatan_harian[]", files)
        return self._request(
            "POST", f"/mahasiswa/logbook-kegiatan/{id_usulan}/isi-logbook", files=parts
        )

    def update_kegiatan(self, id_usulan: str, entry_id: str, *, files=None, **fields):
        fields["_method"] = "PATCH"
        parts = self._multipart(fields, "berkas_catatan_harian[]", files)
        return self._request(
            "POST",
            f"/mahasiswa/logbook-kegiatan/{id_usulan}/isi-logbook/{entry_id}",
            files=parts,
        )

    def create_keuangan(
        self,
        id_usulan: str,
        *,
        keterangan: str,
        tgl_transaksi: str,  # YYYY-MM-DD
        satuan: str,
        harga_satuan: float | int | str,
        qty: float | int | str,
        total: float | int | str,
        files: Iterable[str | Path] | None = None,
    ) -> dict[str, Any]:
        fields = {
            "keterangan": keterangan,
            "tgl_transaksi": tgl_transaksi,
            "satuan": satuan,
            "harga_satuan": harga_satuan,
            "qty": qty,
            "total": total,
        }
        parts = self._multipart(fields, "berkas_catatan_keuangan[]", files)
        return self._request(
            "POST", f"/mahasiswa/logbook-keuangan/{id_usulan}/isi-logbook", files=parts
        )

    def update_keuangan(self, id_usulan: str, entry_id: str, *, files=None, **fields):
        fields["_method"] = "PATCH"
        parts = self._multipart(fields, "berkas_catatan_keuangan[]", files)
        return self._request(
            "POST",
            f"/mahasiswa/logbook-keuangan/{id_usulan}/isi-logbook/{entry_id}",
            files=parts,
        )

    # --------------------------------------------------------------- delete
    # Hapus pakai method-spoofing Laravel: POST + field _method=DELETE.
    def delete_kegiatan(self, id_usulan: str, entry_id: str) -> dict[str, Any]:
        parts = self._multipart({"_method": "DELETE"}, None, None)
        return self._request(
            "POST",
            f"/mahasiswa/logbook-kegiatan/{id_usulan}/isi-logbook/{entry_id}",
            files=parts,
        )

    def delete_keuangan(self, id_usulan: str, entry_id: str) -> dict[str, Any]:
        parts = self._multipart({"_method": "DELETE"}, None, None)
        return self._request(
            "POST",
            f"/mahasiswa/logbook-keuangan/{id_usulan}/isi-logbook/{entry_id}",
            files=parts,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "SimbelmawaClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
