"""
PKM Manager — backend-proxy + UI web (HTMX/Jinja, tanpa npm/build).

Logbook & arsip tim PKM: anggota men-"drop" berkas, maintainer menariknya ke
tabel logbook (dengan bantuan AI), lalu menyinkronkan ke Simbelmawa.

Jalankan:
    uvicorn app.main:app --reload
Lalu buka http://127.0.0.1:8000

Kredensial Simbelmawa dibaca dari .env (SIMBELMAWA_USERNAME / SIMBELMAWA_PASSWORD)
atau lewat form login di UI. Tanpa login pun UI tetap jalan dengan proyek "DEMO"
(antrian lokal) — hanya sinkron/tarik server yang butuh login.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app import ai, dosen as dosenmod, pdfview
from app.auth import AuthManager, color_for, initials, load_secret_key
from simbelmawa import (
    AuthError,
    OTPRequired,
    SimbelmawaClient,
    SimbelmawaError,
    Store,
    Synchronizer,
)
from simbelmawa.store import fmt_num

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

SECRET_KEY = load_secret_key(DATA_DIR, os.getenv("SECRET_KEY"))
PUBLIC_PATHS = ("/login", "/static", "/healthz")

# Batas unggah berkas (sesuai klaim UI "maks 10 MB") + jenis yang diizinkan.
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024
ALLOWED_EXTS = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".docx"}
# Maks berkas per entri logbook — sama seperti Simbelmawa asli (10).
MAX_FILES_PER_ENTRY = int(os.getenv("MAX_FILES_PER_ENTRY", "10"))
# Ekstensi yang bisa dipratinjau zoomable (gambar; PDF bila PyMuPDF tersedia).
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

DEMO_PROJECT = {
    "id_usulan": "DEMO",
    "judul": os.getenv("DEMO_TITLE", "Pemantau Kualitas Udara IoT untuk Kawasan Industri"),
    "skema": "PKM-KC",
    "tahun": "2026",
    "roster": [],
}

app = FastAPI(title="PKM Manager — Simbelmawa Logbook")
app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))

store = Store(DATA_DIR / "simbelmawa.db")
store.seed_members()
auth = AuthManager(store, SECRET_KEY)
review = dosenmod.DosenReview()

# Layar yang boleh dibuka akun dosen. Dosen tak punya akses endpoint /mahasiswa
# (Simbelmawa balas 401), jadi layar pengisian logbook memang bukan untuk dia.
DOSEN_PATHS = ("/dosen", "/logout", "/theme", "/use-project", "/healthz")


@app.middleware("http")
async def _gate(request: Request, call_next):
    """Login Simbelmawa adalah gerbangnya: tanpa akun aktif -> /login."""
    if request.url.path.startswith(PUBLIC_PATHS):
        return await call_next(request)
    username = request.session.get("username")
    if username and get_client(request) is None:
        # sesi basi: server restart tanpa "Ingat saya", atau password berubah
        request.session.pop("username", None)
        username = None
    if not username:
        if request.method == "GET":
            return RedirectResponse("/login")
        return Response("Perlu login Simbelmawa", status_code=401)
    if auth.is_dosen(username) and not request.url.path.startswith(DOSEN_PATHS):
        # Akun dosen mendarat langsung di layar validasinya.
        if request.method == "GET":
            return RedirectResponse("/dosen")
        return Response("Layar ini untuk akun mahasiswa.", status_code=403)
    return await call_next(request)


app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, max_age=14 * 24 * 3600)


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ----------------------------------------------------- klien Simbelmawa (multi-akun)
def get_client(request: Request) -> SimbelmawaClient | None:
    return auth.client_for(request.session.get("username"))


@app.on_event("startup")
def _warm():
    """Pra-login akun yang diingat supaya sesi mereka pulih setelah restart."""
    auth.warm_remembered()


def _projects(request: Request, force: bool = False) -> list[dict]:
    """Daftar proyek (beserta roster) milik akun yang sedang login. [] bila tak login."""
    return auth.projects(request.session.get("username"), force=force)


def _active_project(request: Request) -> dict:
    projects = _projects(request) or [DEMO_PROJECT]
    chosen = request.session.get("project")
    for p in projects:
        if p["id_usulan"] == chosen:
            return p
    return projects[0]


# --------------------------------------------------------------------- shell
def _me(request: Request) -> dict:
    """Identitas pengguna yang login — nama & peran diambil dari Simbelmawa."""
    username = request.session.get("username")
    acc = store.get_account(username) if username else None
    if acc:
        nama = acc["nama"] or acc["username"]
        return {"id": acc["username"], "name": nama, "role": acc["peran"] or "",
                "initials": initials(nama), "color": acc["color"],
                "maintainer": acc["maintainer"], "nomor": acc["nomor"] or "",
                "is_dosen": auth.is_dosen(acc["username"])}
    return {"id": "", "name": "—", "role": "", "initials": "?",
            "color": "#3B5BDB", "maintainer": 0, "nomor": "", "is_dosen": False}


def _roster_rows(request: Request) -> list[dict]:
    """Roster tim proyek aktif: orang dari Simbelmawa + anggota manual (cadangan)."""
    proj = _active_project(request)
    idu = proj["id_usulan"]
    me = _me(request)
    rows: list[dict] = []
    seen = set()
    for person in proj.get("roster", []):
        name = person["name"]
        acc = store.account_for_nomor(person["nomor"])
        rows.append({
            "id": person["nomor"], "name": name, "role": person["role"],
            "initials": initials(name),
            "color": acc["color"] if acc else color_for(person["nomor"] or name),
            "maintainer": 1 if (person["ketua"] or (acc and acc["maintainer"])) else 0,
            "prodi": person["prodi"], "contrib": len(store.list_arsip(idu, oleh=name)),
            "is_me": bool(me.get("nomor")) and person["nomor"] == me["nomor"],
            "active": acc is not None, "source": "simbelmawa", "ketua": person["ketua"],
        })
        seen.add(name)
    for m in store.list_members():            # anggota manual (override/cadangan)
        if m["name"] in seen:
            continue
        rows.append({
            "id": m["id"], "name": m["name"], "role": m["role"], "initials": m["initials"],
            "color": m["color"], "maintainer": m["maintainer"], "prodi": "",
            "contrib": len(store.list_arsip(idu, oleh=m["name"])),
            "is_me": False, "active": False, "source": "manual", "ketua": False,
        })
    return rows


def _is_maintainer(request: Request) -> bool:
    """Peran maintainer diambil dari akun Simbelmawa (ketua = maintainer otomatis)."""
    return bool(_me(request).get("maintainer"))


def _block_non_maintainer(request: Request, back: str) -> RedirectResponse | None:
    """Gerbang aksi khusus maintainer (tarik arsip, sinkron, tarik server)."""
    if not _is_maintainer(request):
        _set_flash(request, "Hanya maintainer (ketua tim) yang bisa melakukan ini.")
        return RedirectResponse(back, status_code=303)
    return None


def _set_flash(request: Request, msg: str) -> None:
    request.session["flash"] = msg


def _shell(request: Request, screen: str, **extra) -> dict:
    proj = _active_project(request)
    idu = proj["id_usulan"]
    kc = store.counts("kegiatan", idu)
    uc = store.counts("keuangan", idu)
    me = _me(request)
    roster = _roster_rows(request)
    base = {
        "request": request,
        "screen": screen,
        "logged_in": get_client(request) is not None,
        "theme": request.session.get("theme", "light"),
        "members": roster,
        "member_rows": roster,
        "member_count": len(roster),
        "me": me,
        "user_first": me["name"].split(" ")[0] if me.get("name") and me["name"] != "—" else "",
        "project": proj,
        "projects": _projects(request) or [DEMO_PROJECT],
        "keg_pending": kc["pending"], "keu_pending": uc["pending"],
        "total_pending": kc["pending"] + uc["pending"],
        "arsip_pending": len(store.list_arsip(idu, processed=False)),
        "ai_label": ai.provider_label(), "ai_live": ai.is_live(),
        "is_dosen": bool(me.get("is_dosen")),
        "flash": request.session.pop("flash", None),
    }
    base.update(extra)
    return base


def _back(request: Request, default: str = "/") -> str:
    return request.headers.get("referer") or default


# ------------------------------------------------------ login Simbelmawa (multi-akun)
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if request.session.get("username") and get_client(request) is not None:
        return RedirectResponse("/")
    return templates.TemplateResponse("login.html", {
        "request": request,
        "error": request.session.pop("login_err", None),
        "username": request.session.get("last_username", os.getenv("SIMBELMAWA_USERNAME", "")),
        "theme": request.session.get("theme", "light"),
    })


@app.post("/login")
def login_submit(request: Request, username: str = Form(...),
                 password: str = Form(...), remember: str = Form("")):
    request.session["last_username"] = username.strip()
    try:
        acc = auth.login(username, password, bool(remember))
    except OTPRequired as e:
        request.session["login_err"] = str(e)
        return RedirectResponse("/login", status_code=303)
    except AuthError as e:
        request.session["login_err"] = str(e)
        return RedirectResponse("/login", status_code=303)
    except SimbelmawaError as e:
        request.session["login_err"] = f"Gagal terhubung ke Simbelmawa: {e}"
        return RedirectResponse("/login", status_code=303)
    except Exception as e:  # noqa: BLE001
        request.session["login_err"] = f"Gagal login: {e}"
        return RedirectResponse("/login", status_code=303)
    request.session["username"] = acc["username"]
    request.session.pop("project", None)  # mulai dari proyek default akun ini
    _set_flash(request, f"Halo {acc['nama'] or acc['username']} 👋 — masuk sebagai {acc['peran'] or 'anggota'}")
    # Dosen mendarat di papan validasinya, mahasiswa di dashboard tim.
    return RedirectResponse("/dosen" if auth.is_dosen(acc["username"]) else "/",
                            status_code=303)


@app.post("/logout")
def logout(request: Request):
    auth.logout(request.session.get("username"))
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ----------------------------------------------------- preferensi sesi (UI)
@app.post("/theme")
def toggle_theme(request: Request):
    cur = request.session.get("theme", "light")
    request.session["theme"] = "dark" if cur == "light" else "light"
    return RedirectResponse(_back(request), status_code=303)


@app.post("/use-project")
def use_project(request: Request, id_usulan: str = Form(...)):
    request.session["project"] = id_usulan
    return RedirectResponse("/dosen" if _is_dosen(request) else "/", status_code=303)


# ============================================================== MODE DOSEN
# Layar validasi logbook untuk dosen pendamping. Menggantikan tabel resmi yang
# tombol "Setujui/Tolak Semua"-nya mati dan yang melempar balik ke halaman 1
# setiap kali satu baris divalidasi (lihat app/dosen.py).
JENIS_DOSEN = ("kegiatan", "keuangan")


def _is_dosen(request: Request) -> bool:
    return auth.is_dosen(request.session.get("username"))


def _dosen_view(request: Request, jenis: str, force: bool = False) -> dict:
    """Data satu tab (kegiatan/keuangan) untuk proyek bimbingan yang aktif."""
    username = request.session.get("username")
    client = get_client(request)
    proj = _active_project(request)
    idu = proj["id_usulan"]
    kosong = {"rows": [], "counts": {"pending": 0, "ok": 0, "no": 0}, "total": 0,
              "pending_ids": [], "jadwal_pesan": "", "aktif": False, "error": None}
    if not client or idu == "DEMO":
        return {**kosong, "jenis": jenis, "id_usulan": idu}
    try:
        data = review.view(client, username, jenis, idu, force=force)
    except SimbelmawaError as e:
        return {**kosong, "jenis": jenis, "id_usulan": idu, "error": str(e)}
    return {**data, "jenis": jenis, "id_usulan": idu, "error": None}


def _dosen_ctx(request: Request, jenis: str, force: bool = False) -> dict:
    # `view` sudah membawa 'jenis' & 'id_usulan'; jangan kirim ulang.
    return _shell(request, "dosen", **_dosen_view(request, jenis, force=force))


@app.get("/dosen", response_class=HTMLResponse)
def dosen_page(request: Request, jenis: str = "kegiatan", refresh: int = 0):
    if not _is_dosen(request):
        return RedirectResponse("/")
    if jenis not in JENIS_DOSEN:
        jenis = "kegiatan"
    return templates.TemplateResponse(
        "dosen.html", _dosen_ctx(request, jenis, force=bool(refresh)))


@app.get("/dosen/tabel", response_class=HTMLResponse)
def dosen_table(request: Request, jenis: str = "kegiatan", refresh: int = 0):
    """Fragmen tabel (ganti tab / tarik ulang) tanpa memuat ulang halaman."""
    if not _is_dosen(request):
        return Response("Bukan akun dosen", status_code=403)
    if jenis not in JENIS_DOSEN:
        jenis = "kegiatan"
    return templates.TemplateResponse(
        "_dosen_table.html", _dosen_ctx(request, jenis, force=bool(refresh)))


@app.post("/dosen/{jenis}/{entry_id}/validasi", response_class=HTMLResponse)
def dosen_validasi(request: Request, jenis: str, entry_id: str,
                   setuju: str = Form(...)):
    """Setujui/tolak SATU entri; balasannya cuma baris itu (tak pindah halaman)."""
    if not _is_dosen(request):
        return Response("Bukan akun dosen", status_code=403)
    if jenis not in JENIS_DOSEN:
        return Response("Jenis logbook tak dikenal", status_code=400)
    client = get_client(request)
    if not client:
        return Response("Sesi Simbelmawa berakhir", status_code=401)
    username = request.session.get("username")
    idu = _active_project(request)["id_usulan"]
    ya = setuju == "1"
    try:
        review.validasi(client, username, jenis, idu, entry_id, ya)
    except SimbelmawaError as e:
        return Response(f"Gagal: {e}", status_code=502)
    view = _dosen_view(request, jenis)
    row = next((r for r in view["rows"] if r["id"] == entry_id), None)
    if row is None:      # entri hilang dari server -> minta klien tarik ulang
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    # Hanya baris itu yang ditukar — posisi gulir & filter dosen tetap utuh.
    # Papan skor disegarkan lewat event kecil di HX-Trigger, bukan reload tabel.
    ctx = {"request": request, "r": row, "jenis": jenis, "id_usulan": idu}
    trigger = json.dumps({
        "dosen-tally": {**view["counts"], "total": view["total"]},
        "show-toast": {"msg": f"Entri {'disetujui' if ya else 'ditolak'}."},
    })
    return templates.TemplateResponse("_dosen_row.html", ctx,
                                      headers={"HX-Trigger": trigger})


@app.post("/dosen/{jenis}/bulk", response_class=HTMLResponse)
async def dosen_bulk(request: Request, jenis: str):
    """Setujui/tolak banyak entri sekaligus — versi yang benar-benar berfungsi.

    `scope=pending` memproses semua entri yang belum diproses (lintas "halaman",
    karena di sini tak ada halaman); selain itu yang dipakai adalah id tercentang.
    """
    if not _is_dosen(request):
        return Response("Bukan akun dosen", status_code=403)
    if jenis not in JENIS_DOSEN:
        return Response("Jenis logbook tak dikenal", status_code=400)
    client = get_client(request)
    if not client:
        return Response("Sesi Simbelmawa berakhir", status_code=401)
    form = await request.form()
    ya = form.get("setuju") == "1"
    username = request.session.get("username")
    idu = _active_project(request)["id_usulan"]
    sebelum = _dosen_view(request, jenis)
    if form.get("scope") == "pending":
        ids = list(sebelum["pending_ids"])
    else:
        sah = {r["id"] for r in sebelum["rows"] if r["pending"]}
        ids = [i for i in form.getlist("ids") if i in sah]
    if not ids:
        ctx = _dosen_ctx(request, jenis)
        return templates.TemplateResponse(
            "_dosen_table.html", ctx,
            headers={"HX-Trigger": json.dumps(
                {"show-toast": {"msg": "Tidak ada entri yang dipilih."}})})
    res = review.validasi_banyak(client, username, jenis, idu, ids, ya)
    ctx = _dosen_ctx(request, jenis)
    return templates.TemplateResponse(
        "_dosen_table.html", ctx,
        headers={"HX-Trigger": json.dumps({"show-toast": {"msg": res.pesan()}})})


# --------------------------------------------------------------- DASHBOARD
def _activity(idu: str) -> list[dict]:
    """Aktivitas terakhir: drop arsip + entri yang baru diubah/sinkron."""
    items: list[tuple[float, dict]] = []
    for a in store.list_arsip(idu)[:8]:
        items.append((a["created_at"], {
            "who": a["oleh"], "text": f"drop {a['filename']} ke arsip",
            "ts": a["created_at"], "color": "var(--warn)"}))
    for jenis, verb in (("kegiatan", "kegiatan"), ("keuangan", "keuangan")):
        for r in store.list(jenis, id_usulan=idu)[:8]:
            if r.get("ai_draft"):
                who, text, color = "AI " + ai.provider_label().split(" ")[0], \
                    f"membuat draft {verb} (perlu review)", "var(--ai)"
            elif r["status"] == "synced":
                who, text, color = r.get("oleh") or "Tim", \
                    f"menyinkron entri {verb} ke Simbelmawa", "var(--ok)"
            else:
                continue
            items.append((r["updated_at"], {"who": who, "text": text,
                                            "ts": r["updated_at"], "color": color}))
    items.sort(key=lambda x: x[0], reverse=True)
    return [{**d, "time": _ago(d["ts"])} for _, d in items[:6]]


def _ago(ts: float) -> str:
    diff = max(0, time.time() - ts)
    if diff < 90:
        return "baru saja"
    if diff < 3600:
        return f"{int(diff // 60)} menit lalu"
    if diff < 86400:
        return f"{int(diff // 3600)} jam lalu"
    if diff < 172800:
        return "kemarin"
    return f"{int(diff // 86400)} hari lalu"


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    proj = _active_project(request)
    idu = proj["id_usulan"]
    kc = store.counts("kegiatan", idu)
    uc = store.counts("keuangan", idu)
    all_synced = kc["synced"] + uc["synced"]
    all_pending = kc["pending"] + uc["pending"]
    all_ai = kc["ai"] + uc["ai"]
    all_total = max(1, kc["total"] + uc["total"])
    ctx = _shell(
        request, "dashboard",
        kc=kc, uc=uc,
        total_spent=_rp(store.sum_total(idu)),
        ai_review=all_ai,
        all_synced=all_synced,
        bar_synced=round(all_synced / all_total * 100, 1),
        bar_pending=round(all_pending / all_total * 100, 1),
        bar_ai=round(all_ai / all_total * 100, 1),
        activity=_activity(idu),
        fetch_error=request.query_params.get("e"),
    )
    return templates.TemplateResponse("dashboard.html", ctx)


# ------------------------------------------------------------------- TEAM
@app.get("/team", response_class=HTMLResponse)
def team_page(request: Request):
    return templates.TemplateResponse("team.html", _shell(request, "team"))


@app.post("/team/add")
def team_add(request: Request, name: str = Form(...), role: str = Form("Anggota"),
             maintainer: str = Form("")):
    if name.strip():
        store.add_member(name.strip(), role.strip(), maintainer=bool(maintainer))
        _set_flash(request, f"Anggota {name.strip()} ditambahkan")
    return RedirectResponse("/team", status_code=303)


@app.post("/team/{member_id}/delete")
def team_delete(request: Request, member_id: int):
    store.delete_member(member_id)
    return RedirectResponse("/team", status_code=303)


@app.post("/team/{member_id}/edit")
def team_edit(request: Request, member_id: int,
              name: str = Form(...), role: str = Form("Anggota"),
              maintainer: str = Form("")):
    if name.strip():
        store.update_member(member_id, name.strip(), role.strip(), bool(maintainer))
    return RedirectResponse("/team", status_code=303)


# ------------------------------------------------------------- DROP ARSIP
@app.get("/drop", response_class=HTMLResponse)
def drop_page(request: Request):
    idu = _active_project(request)["id_usulan"]
    me = _me(request)
    my_arsip = [_aug_arsip(a) for a in store.list_arsip(idu, oleh=me["name"])]
    return templates.TemplateResponse(
        "drop.html",
        _shell(request, "drop", my_arsip=my_arsip, today=date.today().isoformat()),
    )


@app.post("/drop/submit")
async def drop_submit(
    request: Request,
    tgl: str = Form(""),
    note: str = Form(""),
    berkas: list[UploadFile] = File(default=[]),
):
    idu = _active_project(request)["id_usulan"]
    me = _me(request)
    files = [f for f in (berkas or []) if f and f.filename]
    if not files:
        _set_flash(request, "Pilih file dulu ya")
        return RedirectResponse("/drop", status_code=303)
    saved, rejected = 0, []
    for f in files:
        path, fname, err = _save_upload(f)
        if err:
            rejected.append(f"{fname} ({err})")
            continue
        store.add_arsip(idu, "keg", fname, me["name"],
                        note=note if saved == 0 else "", tgl=tgl, berkas_path=path)
        saved += 1
    if saved and rejected:
        _set_flash(request, f"{saved} terkirim · {len(rejected)} ditolak: {', '.join(rejected)}")
    elif rejected:
        _set_flash(request, f"Tak ada yang terkirim — {', '.join(rejected)}")
    else:
        _set_flash(request, f"Terkirim ke maintainer · terima kasih {me['name'].split(' ')[0]}!")
    return RedirectResponse("/drop", status_code=303)


@app.post("/arsip/{arsip_id}/delete")
def arsip_delete(request: Request, arsip_id: int):
    a = store.get_arsip(arsip_id)
    if a and not a["processed"]:
        store.delete_arsip(arsip_id)
        _set_flash(request, "Arsip dihapus")
    return RedirectResponse("/drop", status_code=303)


# ------------------------------------------------------------ helpers berkas
def _safe_name(filename: str) -> str:
    """Buang komponen path & karakter berbahaya; batasi panjang."""
    base = Path(filename).name                       # buang ../ dan path apa pun
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "berkas"
    return base[:120]


def _save_upload(file: UploadFile | None) -> tuple[str | None, str, str | None]:
    """Simpan berkas yang valid. Kembalikan (path, nama_tampil, error|None)."""
    if not file or not file.filename:
        return None, "", None
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTS:
        return None, file.filename, f"Tipe {ext or '?'} tak didukung"
    raw = file.file.read(MAX_UPLOAD_BYTES + 1)        # baca paling banyak batas+1
    if len(raw) > MAX_UPLOAD_BYTES:
        return None, file.filename, f"Lebih dari {MAX_UPLOAD_BYTES // (1024*1024)} MB"
    if not raw:
        return None, file.filename, "Berkas kosong"
    safe = _safe_name(file.filename)
    dest = UPLOAD_DIR / f"{int(time.time()*1000)}-{safe}"
    dest.write_bytes(raw)
    return str(dest), file.filename, None


def _serve_berkas(row: dict | None, page: int = 0, raw: bool = False) -> Response:
    """Sajikan berkas unggahan dengan aman (hanya dari dalam UPLOAD_DIR).

    Untuk PDF (dan bila PyMuPDF tersedia & raw=False): render halaman -> PNG
    agar bisa ditampilkan sebagai <img> yang zoomable. Selain itu kirim apa adanya.
    """
    if not row or not row.get("berkas_path"):
        return Response("Tak ada berkas", status_code=404)
    path = Path(row["berkas_path"]).resolve()
    try:
        path.relative_to(UPLOAD_DIR.resolve())
    except ValueError:
        return Response("Akses ditolak", status_code=403)
    if not path.is_file():
        return Response("Berkas hilang", status_code=404)
    if not raw and path.suffix.lower() == ".pdf" and pdfview.available():
        png = pdfview.render_png(path, page=page)
        if png is not None:
            return Response(png, media_type="image/png",
                            headers={"Cache-Control": "private, max-age=600"})
    return FileResponse(path)


# ------------------------------------------------------- augmentasi tampilan
def _basename(path: str | None) -> str:
    if not path:
        return ""
    return Path(path).name.split("-", 1)[-1] if "-" in Path(path).name else Path(path).name


def _rp(value) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value or "")
    return f"Rp {int(round(v)):,}".replace(",", ".") if v else ""


def _chip(r: dict) -> dict | None:
    if r.get("ai_draft"):
        return {"label": "AI · review", "cls": "chip-ai"}
    m = {"pending": ("Pending", "chip-pending"), "synced": ("Tersinkron", "chip-synced"),
         "error": ("Error", "chip-error")}
    x = m.get(r["status"])
    return {"label": x[0], "cls": x[1]} if x else None


def _row_cls(r: dict) -> str:
    if r.get("ai_draft"):
        return "row-ai"
    if r["status"] == "synced":
        return "row-synced"
    if r["status"] == "error":
        return "row-error"
    return ""


def _berkas_view(jenis: str, row_id: int) -> list[dict]:
    """Daftar berkas suatu entri (untuk chip + tombol hapus per-file)."""
    return [{"id": b["id"], "filename": b["filename"]}
            for b in store.list_berkas(jenis, row_id)]


def _aug_keg(r: dict) -> dict:
    chip = _chip(r)
    berkas = _berkas_view("kegiatan", r["id"])
    return {**r, "chip": chip, "row_cls": _row_cls(r), "berkas_name": _basename(r["berkas_path"]),
            "berkas_list": berkas, "can_add_file": len(berkas) < MAX_FILES_PER_ENTRY,
            "show_ai": bool(r["berkas_path"]) and r["status"] != "synced" and not r.get("ai_draft"),
            "editable": r["status"] != "synced"}


def _aug_keu(r: dict) -> dict:
    chip = _chip(r)
    berkas = _berkas_view("keuangan", r["id"])
    return {**r, "chip": chip, "row_cls": _row_cls(r), "berkas_name": _basename(r["berkas_path"]),
            "berkas_list": berkas, "can_add_file": len(berkas) < MAX_FILES_PER_ENTRY,
            "total_disp": _rp(r["total"]),
            "show_ai": r["status"] != "synced" and not r.get("ai_draft"),
            "editable": r["status"] != "synced"}


def _preview_kind(filename: str | None) -> dict:
    """Apakah berkas bisa dipratinjau zoomable: gambar, atau PDF (bila PyMuPDF ada)."""
    ext = Path(filename or "").suffix.lower()
    is_image = ext in IMAGE_EXTS
    is_pdf = ext == ".pdf"
    pdf_as_img = is_pdf and pdfview.available()
    return {"is_image": is_image, "is_pdf": is_pdf, "pdf_as_img": pdf_as_img,
            "previewable": is_image or pdf_as_img}


def _aug_arsip(a: dict) -> dict:
    ext = Path(a["filename"] or "").suffix.lower()
    icon = "📄" if ext in {".pdf", ".docx"} else "🖼️"
    kind = _preview_kind(a["filename"])
    return {**a, "icon": icon, "jenis_label": "Kegiatan" if a["jenis"] == "keg" else "Keuangan",
            "by": a["oleh"], "date": _ago(a["created_at"]), **kind}


# ------------------------------------------------- render tabel (fragment/page)
def _keg_ctx(request: Request, idu: str) -> dict:
    rows = [_aug_keg(r) for r in reversed(store.list("kegiatan", id_usulan=idu))]
    arsip = [{**_aug_arsip(a)} for a in store.list_arsip(idu, processed=False)]
    return {"request": request, "jenis": "kegiatan", "id_usulan": idu,
            "rows": rows, "counts": store.counts("kegiatan", idu),
            "arsip": arsip, "ai_label": ai.provider_label(),
            "max_files": MAX_FILES_PER_ENTRY}


def _keu_ctx(request: Request, idu: str) -> dict:
    rows = [_aug_keu(r) for r in reversed(store.list("keuangan", id_usulan=idu))]
    arsip = [{**_aug_arsip(a)} for a in store.list_arsip(idu, processed=False)]
    return {"request": request, "jenis": "keuangan", "id_usulan": idu,
            "rows": rows, "counts": store.counts("keuangan", idu),
            "arsip": arsip, "max_files": MAX_FILES_PER_ENTRY,
            "total_spent": _rp(store.sum_total(idu)), "ai_label": ai.provider_label()}


def _fragment(request: Request, jenis: str, idu: str, toast: str | None = None) -> Response:
    name = "_keg_table.html" if jenis == "kegiatan" else "_keu_table.html"
    ctx = _keg_ctx(request, idu) if jenis == "kegiatan" else _keu_ctx(request, idu)
    resp = templates.TemplateResponse(name, ctx)
    if toast:
        resp.headers["HX-Trigger"] = json.dumps({"show-toast": {"msg": toast}})
    return resp


# -------------------------------------------------- timeline / gantt (kegiatan)
_PLAN_PALETTE = {
    "indigo": "#4f46e5", "teal": "#0d9488", "amber": "#d97706", "rose": "#e11d48",
    "violet": "#7c3aed", "cyan": "#0891b2", "lime": "#65a30d", "slate": "#475569",
}
_MONTHS_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
              "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _pdate(val: str | None) -> date | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val)[:10]).date()
    except (ValueError, TypeError):
        return None


def _fmt_short(d: date) -> str:
    return f"{d.day} {_MONTHS_ID[d.month - 1]}"


def _next_month(d: date) -> date:
    return date(d.year + (1 if d.month == 12 else 0), 1 if d.month == 12 else d.month + 1, 1)


def _timeline_data(idu: str) -> dict:
    """Susun data Gantt: blok rencana + penanda realisasi kegiatan & keuangan."""
    rencana = store.list_rencana(idu)
    kegs = store.list("kegiatan", id_usulan=idu)
    keus = store.list("keuangan", id_usulan=idu)

    blocks_raw, dates = [], []
    for r in rencana:
        m, s = _pdate(r["tgl_mulai"]), _pdate(r["tgl_selesai"])
        if not m:
            continue
        if not s or s < m:
            s = m
        blocks_raw.append((r, m, s)); dates += [m, s]
    keg_raw = [(r, _pdate(r["tgl_pelaksanaan"])) for r in kegs]
    keg_raw = [(r, d) for r, d in keg_raw if d]
    keu_raw = [(r, _pdate(r["tgl_transaksi"])) for r in keus]
    keu_raw = [(r, d) for r, d in keu_raw if d]
    dates += [d for _, d in keg_raw] + [d for _, d in keu_raw]

    today = date.today()
    if dates:
        start, end = min(dates) - timedelta(days=3), max(dates) + timedelta(days=3)
    else:
        start, end = today - timedelta(days=3), today + timedelta(days=53)
    if (end - start).days < 28:
        end = start + timedelta(days=28)
    span = max(1, (end - start).days)

    def pct(d: date) -> float:
        return round(max(0.0, min(100.0, (d - start).days / span * 100)), 3)

    months = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        if cur >= start:
            months.append({"label": f"{_MONTHS_ID[cur.month - 1]} {str(cur.year)[2:]}",
                           "left": pct(cur)})
        cur = _next_month(cur)

    blocks = []
    for r, m, s in blocks_raw:
        left = pct(m)
        width = max(3.0, pct(s + timedelta(days=1)) - left)
        blocks.append({
            "id": r["id"], "judul": r["judul"], "catatan": r["catatan"] or "",
            "sumber": r["sumber"], "promoted": r["promoted"],
            "left": left, "width": width,
            "color": _PLAN_PALETTE.get(r["warna"], "#4f46e5"),
            "range": f"{_fmt_short(m)} – {_fmt_short(s)}",
        })
    keg_markers = [{"left": pct(d), "label": r["kegiatan_yg_dilakukan"] or "Kegiatan",
                    "date": _fmt_short(d), "synced": r["status"] == "synced",
                    "ai": bool(r.get("ai_draft"))} for r, d in keg_raw]
    keu_markers = [{"left": pct(d), "label": r["keterangan"] or "Pengeluaran",
                    "date": _fmt_short(d), "total": _rp(r["total"])} for r, d in keu_raw]

    return {
        "blocks": blocks, "months": months,
        "keg_markers": keg_markers, "keu_markers": keu_markers,
        "today_left": pct(today) if start <= today <= end else None,
        "range_label": f"{_fmt_short(start)} – {_fmt_short(end)} {end.year}",
        "has_blocks": bool(blocks),
        "has_any": bool(blocks or keg_markers or keu_markers),
        "ai_live": ai.is_live(),
    }


def _timeline_ctx(request: Request, idu: str) -> dict:
    return {"request": request, "id_usulan": idu, "timeline": _timeline_data(idu)}


def _timeline_fragment(request: Request, idu: str, toast: str | None = None) -> Response:
    resp = templates.TemplateResponse("_timeline.html", _timeline_ctx(request, idu))
    if toast:
        resp.headers["HX-Trigger"] = json.dumps({"show-toast": {"msg": toast}})
    return resp


@app.get("/kegiatan/{id_usulan}", response_class=HTMLResponse)
def kegiatan_page(request: Request, id_usulan: str):
    request.session["project"] = id_usulan
    table = _keg_ctx(request, id_usulan)
    table.pop("request", None)
    ctx = _shell(request, "kegiatan", **table,
                 timeline=_timeline_data(id_usulan),
                 remote_rows=_remote_view("kegiatan", id_usulan))
    return templates.TemplateResponse("kegiatan.html", ctx)


@app.get("/keuangan/{id_usulan}", response_class=HTMLResponse)
def keuangan_page(request: Request, id_usulan: str):
    request.session["project"] = id_usulan
    table = _keu_ctx(request, id_usulan)
    table.pop("request", None)
    ctx = _shell(request, "keuangan", **table,
                 remote_rows=_remote_view("keuangan", id_usulan))
    return templates.TemplateResponse("keuangan.html", ctx)


# -------------------------------------------------- tambah / edit baris (HTMX)
@app.post("/kegiatan/{id_usulan}/row/new")
def keg_new(request: Request, id_usulan: str,
            kegiatan_yg_dilakukan: str = Form(...), tgl_pelaksanaan: str = Form(""),
            persentase_capaian: str = Form(""), menit_pelaksanaan: str = Form("")):
    if kegiatan_yg_dilakukan.strip():
        store.add("kegiatan", id_usulan, {
            "kegiatan_yg_dilakukan": kegiatan_yg_dilakukan,
            "persentase_capaian": persentase_capaian or "0",
            "menit_pelaksanaan": menit_pelaksanaan or "0",
            "tgl_pelaksanaan": tgl_pelaksanaan or date.today().isoformat(),
        }, oleh=_me(request)["name"])
    return _fragment(request, "kegiatan", id_usulan, "Baris kegiatan ditambah")


@app.post("/keuangan/{id_usulan}/row/new")
def keu_new(request: Request, id_usulan: str, keterangan: str = Form(...),
            tgl_transaksi: str = Form(""), satuan: str = Form(""),
            harga_satuan: str = Form(""), qty: str = Form("")):
    if keterangan.strip():
        try:
            total = fmt_num(float(harga_satuan or 0) * float(qty or 0))
        except ValueError:
            total = "0"
        store.add("keuangan", id_usulan, {
            "keterangan": keterangan, "tgl_transaksi": tgl_transaksi or date.today().isoformat(),
            "satuan": satuan or "pcs", "harga_satuan": harga_satuan or "0",
            "qty": qty or "1", "total": total,
        }, oleh=_me(request)["name"])
    return _fragment(request, "keuangan", id_usulan, "Baris keuangan ditambah")


@app.post("/{jenis}/{id_usulan}/row/{row_id}/edit")
async def row_edit(request: Request, jenis: str, id_usulan: str, row_id: int):
    form = await request.form()
    data = {k: v for k, v in form.items() if k not in ("jenis", "id_usulan", "row_id")}
    store.update_fields(jenis, row_id, data)
    # User menyentuh/meninjau baris -> lepas tanda draft AI (pengganti tombol "terima").
    store.clear_ai_draft(jenis, row_id)
    return _fragment(request, jenis, id_usulan)


@app.post("/{jenis}/{id_usulan}/row/{row_id}/delete")
def row_delete(request: Request, jenis: str, id_usulan: str, row_id: int):
    store.delete(jenis, row_id)
    return _fragment(request, jenis, id_usulan, "Baris dihapus")


# --------------------------------------------- berkas per baris logbook (maks 10)
@app.post("/{jenis}/{id_usulan}/row/{row_id}/files")
async def row_add_files(request: Request, jenis: str, id_usulan: str, row_id: int,
                        berkas: list[UploadFile] = File(default=[])):
    row = store.get(jenis, row_id)
    if not row or row["status"] == "synced":
        return _fragment(request, jenis, id_usulan, "Baris terkunci (sudah tersinkron)")
    files = [f for f in (berkas or []) if f and f.filename]
    slots = MAX_FILES_PER_ENTRY - store.count_berkas(jenis, row_id)
    added, rejected = 0, []
    for f in files:
        if slots <= 0:
            rejected.append(f"{f.filename} (maks {MAX_FILES_PER_ENTRY})")
            continue
        path, fname, err = _save_upload(f)
        if err:
            rejected.append(f"{fname} ({err})")
            continue
        store.add_berkas(jenis, row_id, path, fname)
        added += 1
        slots -= 1
    if added and rejected:
        toast = f"{added} file ditambah · {len(rejected)} ditolak: {', '.join(rejected)}"
    elif rejected:
        toast = "Tak ada yang ditambah — " + ", ".join(rejected)
    else:
        toast = f"{added} file ditambah ke baris"
    return _fragment(request, jenis, id_usulan, toast)


@app.post("/{jenis}/{id_usulan}/row/{row_id}/file/{berkas_id}/delete")
def row_delete_file(request: Request, jenis: str, id_usulan: str,
                    row_id: int, berkas_id: int):
    store.delete_berkas(jenis, row_id, berkas_id)
    return _fragment(request, jenis, id_usulan, "File dihapus dari baris")


@app.get("/{jenis}/{id_usulan}/row/{row_id}/file/{berkas_id}")
def row_get_file(request: Request, jenis: str, id_usulan: str, row_id: int,
                 berkas_id: int, page: int = 0, raw: int = 0):
    """Sajikan satu berkas entri (pratinjau zoomable)."""
    b = store.get_berkas(berkas_id)
    if not b or b["jenis"] != jenis or b["row_id"] != row_id:
        return Response("Tak ada berkas", status_code=404)
    return _serve_berkas({"berkas_path": b["path"]}, page=page, raw=bool(raw))


@app.get("/{jenis}/{id_usulan}/row/{row_id}/file/{berkas_id}/preview",
         response_class=HTMLResponse)
def row_file_preview(request: Request, jenis: str, id_usulan: str,
                     row_id: int, berkas_id: int):
    """Drawer pratinjau zoomable untuk satu berkas entri logbook."""
    b = store.get_berkas(berkas_id)
    if not b or b["jenis"] != jenis or b["row_id"] != row_id:
        return Response("", status_code=404)
    kind = _preview_kind(b["filename"])
    pdf_pages = pdfview.page_count(b["path"]) if kind["pdf_as_img"] else 0
    return templates.TemplateResponse("_file_preview.html", {
        "request": request, "filename": b["filename"], "pdf_pages": pdf_pages,
        "file_url": f"/{jenis}/{id_usulan}/row/{row_id}/file/{berkas_id}", **kind})


# ----------------------------------------------------------------- AI (HTMX)
def _keg_context(request: Request, idu: str, limit: int = 8) -> str:
    """Ringkasan proyek + kegiatan terbaru, agar draft AI nyambung linear."""
    proj = _active_project(request)
    lines = [f"Proyek: {proj.get('judul', '')} (skema {proj.get('skema', '')}, "
             f"tahun {proj.get('tahun', '')})."]
    kegs = store.list("kegiatan", id_usulan=idu)
    done = [k for k in kegs if (k.get("kegiatan_yg_dilakukan") or "").strip()][:limit]
    if done:
        lines.append("Kegiatan tercatat (terbaru dulu):")
        for k in done:
            lines.append(f"- {k.get('tgl_pelaksanaan', '')}: {k['kegiatan_yg_dilakukan']}")
    plans = store.list_rencana(idu)
    if plans:
        lines.append("Rencana kasar: " + "; ".join(p["judul"] for p in plans[:limit]))
    return "\n".join(lines)


@app.post("/kegiatan/{id_usulan}/row/{row_id}/ai")
def keg_ai(request: Request, id_usulan: str, row_id: int):
    row = store.get("kegiatan", row_id)
    if row:
        draft = ai.autofill_kegiatan(note=row["kegiatan_yg_dilakukan"],
                                     filename=_basename(row["berkas_path"]),
                                     context=_keg_context(request, id_usulan))
        # AI hanya menulis deskripsi + tanggal. Capaian/menit TAK dikarang:
        # dikosongkan agar diisi manual, tapi jangan timpa angka yang sudah diisi user.
        fields = {
            "kegiatan_yg_dilakukan": draft["kegiatan"],
            "tgl_pelaksanaan": draft["tgl"] or row["tgl_pelaksanaan"] or date.today().isoformat(),
        }
        if (row.get("persentase_capaian") or "0") in ("", "0"):
            fields["persentase_capaian"] = ""
        if (row.get("menit_pelaksanaan") or "0") in ("", "0"):
            fields["menit_pelaksanaan"] = ""
        store.mark_ai_draft("kegiatan", row_id, fields)
    return _fragment(request, "kegiatan", id_usulan,
                     "Draft AI: deskripsi terisi · isi % capaian & menit manual")


# ------------------------------------------ rencana / draf kasar (timeline, HTMX)
_VALID_WARNA = set(_PLAN_PALETTE.keys())


@app.post("/kegiatan/{id_usulan}/rencana/new")
def rencana_new(request: Request, id_usulan: str,
                judul: str = Form(...), tgl_mulai: str = Form(""),
                tgl_selesai: str = Form(""), warna: str = Form("indigo"),
                catatan: str = Form("")):
    if judul.strip():
        m = _pdate(tgl_mulai) or date.today()
        s = _pdate(tgl_selesai) or (m + timedelta(days=7))
        if s < m:
            s = m + timedelta(days=7)
        store.add_rencana(id_usulan, judul.strip(), m.isoformat(), s.isoformat(),
                          warna if warna in _VALID_WARNA else "indigo",
                          catatan.strip(), sumber="user")
    return _timeline_fragment(request, id_usulan, "Blok rencana ditambah")


@app.get("/kegiatan/{id_usulan}/rencana/{rid}", response_class=HTMLResponse)
def rencana_edit_open(request: Request, id_usulan: str, rid: int):
    r = store.get_rencana(rid)
    if not r:
        return Response("", status_code=404)
    return templates.TemplateResponse("_rencana_edit.html", {
        "request": request, "id_usulan": id_usulan, "r": r,
        "warna_list": list(_PLAN_PALETTE.items()),
    })


@app.post("/kegiatan/{id_usulan}/rencana/{rid}/edit")
def rencana_edit(request: Request, id_usulan: str, rid: int,
                 judul: str = Form(...), tgl_mulai: str = Form(""),
                 tgl_selesai: str = Form(""), warna: str = Form("indigo"),
                 catatan: str = Form("")):
    if judul.strip():
        m = _pdate(tgl_mulai) or date.today()
        s = _pdate(tgl_selesai) or m
        if s < m:
            s = m
        store.update_rencana(rid, {
            "judul": judul.strip(), "tgl_mulai": m.isoformat(),
            "tgl_selesai": s.isoformat(),
            "warna": warna if warna in _VALID_WARNA else "indigo",
            "catatan": catatan.strip(),
        })
    return _timeline_fragment(request, id_usulan, "Blok rencana disimpan")


@app.post("/kegiatan/{id_usulan}/rencana/{rid}/delete")
def rencana_delete(request: Request, id_usulan: str, rid: int):
    store.delete_rencana(rid)
    return _timeline_fragment(request, id_usulan, "Blok rencana dihapus")


@app.post("/kegiatan/{id_usulan}/rencana/{rid}/promote")
def rencana_promote(request: Request, id_usulan: str, rid: int):
    """Jadikan blok rencana sebagai entri kegiatan resmi (yang nanti disinkron)."""
    r = store.get_rencana(rid)
    if r:
        store.add("kegiatan", id_usulan, {
            "kegiatan_yg_dilakukan": r["judul"], "persentase_capaian": "0",
            "menit_pelaksanaan": "0", "tgl_pelaksanaan": r["tgl_mulai"],
        }, oleh=_me(request)["name"])
        store.update_rencana(rid, {"promoted": 1})
    return _timeline_fragment(
        request, id_usulan, "Dipromosikan ke logbook · isi capaian & menit di tab Tabel")


@app.post("/kegiatan/{id_usulan}/rencana/ai")
def rencana_ai(request: Request, id_usulan: str):
    """Generate draf kasar rencana (blok jadwal linear) dengan AI/heuristik.

    Rencana murni perencanaan lokal (tak pernah ke server), jadi terbuka untuk
    semua anggota — gerbang maintainer hanya untuk aksi yang menyentuh Simbelmawa.
    """
    proj = _active_project(request)
    existing = [p["judul"] for p in store.list_rencana(id_usulan)]
    plan = ai.plan_kegiatan(judul=proj.get("judul", ""), skema=proj.get("skema", ""),
                            tahun=str(proj.get("tahun", "")), existing=existing)
    for b in plan["blocks"]:
        store.add_rencana(id_usulan, b["judul"], b["tgl_mulai"], b["tgl_selesai"],
                          b.get("warna", "indigo"), b.get("catatan", ""), sumber="ai")
    label = "Gemini" if plan["live"] else "heuristik"
    return _timeline_fragment(
        request, id_usulan, f"{len(plan['blocks'])} blok rencana dibuat ({label}) — sunting tanggalnya")


# ----------------------------------------------- nota drawer (keuangan, HTMX)
@app.get("/keuangan/{id_usulan}/row/{row_id}/nota", response_class=HTMLResponse)
def nota_open(request: Request, id_usulan: str, row_id: int):
    row = store.get("keuangan", row_id) or {}
    result = ai.read_nota(row.get("berkas_path"), note=row.get("keterangan", ""))
    bpath = row.get("berkas_path") or ""
    ext = Path(bpath).suffix.lower()
    is_pdf = ext == ".pdf"
    # PDF dirender jadi gambar bila PyMuPDF ada -> ditampilkan zoomable seperti foto.
    pdf_as_img = is_pdf and pdfview.available() and bool(bpath)
    pdf_pages = pdfview.page_count(bpath) if pdf_as_img else 0
    base_url = f"/keuangan/{id_usulan}/row/{row_id}/file" if bpath else ""
    return templates.TemplateResponse("_nota.html", {
        "request": request, "id_usulan": id_usulan, "row_id": row_id,
        "nota": result, "file": _basename(bpath) or "struk",
        "file_url": base_url,
        # gambar zoomable bila: berkas memang gambar, ATAU PDF yang bisa dirender
        "is_image": ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"},
        "is_pdf": is_pdf,
        "pdf_as_img": pdf_as_img,
        "pdf_pages": pdf_pages,
        "ai_label": ai.provider_label(),
    })


@app.get("/keuangan/{id_usulan}/row/{row_id}/file")
def keu_row_file(request: Request, id_usulan: str, row_id: int,
                 page: int = 0, raw: int = 0):
    """Sajikan berkas asli nota untuk verifikasi mata (bukan tiruan AI)."""
    return _serve_berkas(store.get("keuangan", row_id), page=page, raw=bool(raw))


@app.post("/keuangan/{id_usulan}/row/{row_id}/nota/apply")
async def nota_apply(request: Request, id_usulan: str, row_id: int):
    # Satu nota bisa berisi banyak item. Item pertama mengisi baris ini; item
    # berikutnya jadi baris baru yang berbagi berkas nota yang sama. Nilai sudah
    # ditinjau user di drawer -> simpan sebagai entri biasa (bukan draft).
    form = await request.form()
    kets = form.getlist("keterangan")
    satuans = form.getlist("satuan")
    hargas = form.getlist("harga")
    qtys = form.getlist("qty")
    totals = form.getlist("total")
    tgl = form.get("tgl", "")

    base = store.get("keuangan", row_id)
    berkas = base.get("berkas_path") if base else None
    oleh = base.get("oleh") if base else None

    def at(lst: list, i: int) -> str:
        return (lst[i] if i < len(lst) else "").strip()

    n = max(len(kets), len(satuans), len(hargas), len(qtys), len(totals), 0)
    created, first_done = 0, False
    for i in range(n):
        ket, harga, qty = at(kets, i), at(hargas, i), at(qtys, i)
        total, satuan = at(totals, i), at(satuans, i)
        if not (ket or harga or total):
            continue  # baris kosong di drawer -> lewati
        if not total and harga and qty:
            try:
                total = fmt_num(float(harga) * float(qty))
            except ValueError:
                pass
        data = {"keterangan": ket, "tgl_transaksi": tgl, "satuan": satuan or "pcs",
                "harga_satuan": harga or "0", "qty": qty or "1", "total": total or "0"}
        if not first_done and base:
            store.update_fields("keuangan", row_id, data)
            store.clear_ai_draft("keuangan", row_id)
            first_done = True
        else:
            store.add("keuangan", id_usulan, data, berkas_path=berkas, oleh=oleh)
        created += 1

    if created == 0:
        return _fragment(request, "keuangan", id_usulan, "Tak ada item terisi")
    msg = "Data nota disimpan ke baris ✓" if created == 1 \
        else f"{created} item nota disimpan ke {created} baris ✓"
    return _fragment(request, "keuangan", id_usulan, msg)


# --------------------------------------------- tarik arsip ke tabel (maintainer)
@app.post("/arsip/{arsip_id}/process")
def arsip_process(request: Request, arsip_id: int, jenis_dest: str = Form("keg")):
    if (blocked := _block_non_maintainer(request, _back(request))):
        return blocked
    a = store.get_arsip(arsip_id)
    if not a:
        return RedirectResponse(_back(request), status_code=303)
    idu = a["id_usulan"]
    tgl = a["tgl"] or date.today().isoformat()
    if jenis_dest == "keu":
        store.add("keuangan", idu, {
            "keterangan": a["note"] or "", "tgl_transaksi": tgl, "satuan": "pcs",
            "harga_satuan": "0", "qty": "1", "total": "0",
        }, berkas_path=a["berkas_path"], oleh=a["oleh"], arsip_id=arsip_id)
        dest = f"/keuangan/{idu}"
    else:
        store.add("kegiatan", idu, {
            "kegiatan_yg_dilakukan": a["note"] or "", "persentase_capaian": "0",
            "menit_pelaksanaan": "0", "tgl_pelaksanaan": tgl,
        }, berkas_path=a["berkas_path"], oleh=a["oleh"], arsip_id=arsip_id)
        dest = f"/kegiatan/{idu}"
    store.mark_arsip_processed(arsip_id)
    _set_flash(request, "Arsip ditarik ke tabel · jalankan AI untuk isi")
    return RedirectResponse(dest, status_code=303)


@app.post("/arsip/{arsip_id}/attach")
def arsip_attach(request: Request, arsip_id: int,
                 jenis_dest: str = Form(...), row_id: int = Form(...)):
    """Lampirkan berkas arsip ke baris logbook yang SUDAH ada (bukan baris baru)."""
    if (blocked := _block_non_maintainer(request, _back(request))):
        return blocked
    a = store.get_arsip(arsip_id)
    jenis = "keuangan" if jenis_dest == "keu" else "kegiatan"
    row = store.get(jenis, row_id)
    if not a or not row:
        _set_flash(request, "Arsip atau baris tak ditemukan")
        return RedirectResponse(_back(request), status_code=303)
    dest = f"/{jenis}/{a['id_usulan']}"
    if row["status"] == "synced":
        _set_flash(request, "Baris sudah tersinkron — tak bisa tambah file")
    elif store.count_berkas(jenis, row_id) >= MAX_FILES_PER_ENTRY:
        _set_flash(request, f"Baris sudah {MAX_FILES_PER_ENTRY} file (maksimum)")
    else:
        if a.get("berkas_path"):
            store.add_berkas(jenis, row_id, a["berkas_path"], a["filename"])
        store.mark_arsip_processed(arsip_id)
        _set_flash(request, "Berkas arsip ditambahkan ke baris ✓")
    return RedirectResponse(dest, status_code=303)


@app.get("/arsip/{arsip_id}/file")
def arsip_file(request: Request, arsip_id: int, page: int = 0, raw: int = 0):
    """Sajikan berkas arsip untuk pratinjau (zoomable, render PDF->PNG)."""
    return _serve_berkas(store.get_arsip(arsip_id), page=page, raw=bool(raw))


@app.get("/arsip/{arsip_id}/preview", response_class=HTMLResponse)
def arsip_preview(request: Request, arsip_id: int, actions: int = 1):
    """Drawer pratinjau berkas arsip + aksi tarik/lampirkan ke baris."""
    a = store.get_arsip(arsip_id)
    if not a:
        return Response("", status_code=404)
    aug = _aug_arsip(a)
    bpath = a.get("berkas_path") or ""
    pdf_pages = pdfview.page_count(bpath) if aug["pdf_as_img"] else 0
    jenis = "keuangan" if a["jenis"] == "keu" else "kegiatan"
    idu = a["id_usulan"]
    rows = []
    if actions:
        aug_fn = _aug_keu if jenis == "keuangan" else _aug_keg
        rows = [aug_fn(r) for r in reversed(store.list(jenis, id_usulan=idu))]
        rows = [r for r in rows if r["editable"]]
    return templates.TemplateResponse("_arsip_preview.html", {
        "request": request, "a": aug, "file_url": f"/arsip/{arsip_id}/file",
        "pdf_pages": pdf_pages, "actions": bool(actions) and _is_maintainer(request),
        "jenis": jenis, "jenis_dest": a["jenis"], "id_usulan": idu, "rows": rows,
    })


# ------------------------------------------------- sinkron / tarik (Simbelmawa)
def _fmt_tgl(val: str) -> str:
    if not val:
        return ""
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        return dt.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return str(val)[:10]


def _remote_view(jenis: str, id_usulan: str):
    cached = store.get_remote(jenis, id_usulan)
    if not cached:
        return None
    out = []
    for e in json.loads(cached["payload"]):
        eid = Synchronizer.entry_id(e)
        if jenis == "kegiatan":
            label = f"{_fmt_tgl(e.get('tgl_pelaksanaan',''))} — {e.get('kegiatan_yg_dilakukan','')}"
        else:
            label = (f"{_fmt_tgl(e.get('tgl_transaksi',''))} — {e.get('keterangan','')} "
                     f"({e.get('total','')})")
        out.append({"id": eid, "label": label})
    return out


@app.post("/sync-all")
def sync_all_both(request: Request):
    if (blocked := _block_non_maintainer(request, _back(request))):
        return blocked
    idu = _active_project(request)["id_usulan"]
    c = get_client(request)
    if not c:
        _set_flash(request, "Belum login Simbelmawa — tak bisa sinkron")
        return RedirectResponse(_back(request), status_code=303)
    s = Synchronizer(c, store)
    ok = s.push("kegiatan", id_usulan=idu).ok + s.push("keuangan", id_usulan=idu).ok
    _set_flash(request, f"{ok} entri tersinkron ke Simbelmawa ✓")
    return RedirectResponse(_back(request), status_code=303)


@app.post("/{jenis}/{id_usulan}/sync")
def sync_jenis(request: Request, jenis: str, id_usulan: str):
    if (blocked := _block_non_maintainer(request, f"/{jenis}/{id_usulan}")):
        return blocked
    c = get_client(request)
    if c:
        res = Synchronizer(c, store).push(jenis, id_usulan=id_usulan)
        _set_flash(request, f"Sinkron selesai: {res.ok} sukses, {res.failed} gagal")
    else:
        _set_flash(request, "Belum login Simbelmawa")
    return RedirectResponse(f"/{jenis}/{id_usulan}", status_code=303)


@app.post("/{jenis}/{id_usulan}/row/{row_id}/sync")
def sync_one(request: Request, jenis: str, id_usulan: str, row_id: int):
    if (blocked := _block_non_maintainer(request, f"/{jenis}/{id_usulan}")):
        return blocked
    c = get_client(request)
    if c:
        Synchronizer(c, store).push_one(jenis, row_id)
    return RedirectResponse(f"/{jenis}/{id_usulan}", status_code=303)


@app.post("/{jenis}/{id_usulan}/pull")
def pull(request: Request, jenis: str, id_usulan: str):
    if (blocked := _block_non_maintainer(request, f"/{jenis}/{id_usulan}")):
        return blocked
    c = get_client(request)
    if c:
        try:
            Synchronizer(c, store).pull(jenis, id_usulan)
            _set_flash(request, "Data server ditarik ✓")
        except SimbelmawaError as e:
            _set_flash(request, f"Gagal tarik: {e}")
    return RedirectResponse(f"/{jenis}/{id_usulan}", status_code=303)


@app.post("/{jenis}/{id_usulan}/remote/{entry_id}/delete")
def remote_delete(request: Request, jenis: str, id_usulan: str, entry_id: str):
    if (blocked := _block_non_maintainer(request, f"/{jenis}/{id_usulan}")):
        return blocked
    c = get_client(request)
    if c:
        s = Synchronizer(c, store)
        try:
            s.delete_remote(jenis, id_usulan, entry_id)
            s.pull(jenis, id_usulan)
        except SimbelmawaError:
            pass
    return RedirectResponse(f"/{jenis}/{id_usulan}", status_code=303)
