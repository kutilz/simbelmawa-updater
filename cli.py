"""
CLI Simbelmawa Logbook — buat dipakai tanpa UI / dari script / cron.

Contoh:
    python cli.py login                       # tes kredensial (.env)
    python cli.py projects                    # daftar usulan + id_usulan
    python cli.py pull kegiatan <id_usulan>   # lihat entri di server
    python cli.py import-keuangan <id_usulan> data.csv   # bulk dari CSV
    python cli.py sync keuangan <id_usulan>   # push antrian pending lokal

Format CSV keuangan (header wajib):
    keterangan,tgl_transaksi,satuan,harga_satuan,qty,total,berkas
Format CSV kegiatan:
    kegiatan_yg_dilakukan,tgl_pelaksanaan,persentase_capaian,menit_pelaksanaan,berkas
(kolom berkas opsional = path file lokal; tanggal = YYYY-MM-DD)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys

from dotenv import load_dotenv

from simbelmawa import AuthError, OTPRequired, SimbelmawaClient, Store, Synchronizer
from simbelmawa.store import FIELDS, fmt_num

load_dotenv()


def make_client() -> SimbelmawaClient:
    u, p = os.getenv("SIMBELMAWA_USERNAME"), os.getenv("SIMBELMAWA_PASSWORD")
    if not (u and p):
        sys.exit("Set SIMBELMAWA_USERNAME & SIMBELMAWA_PASSWORD di .env dulu.")
    c = SimbelmawaClient(u, p)
    try:
        c.login()
    except OTPRequired as e:
        sys.exit(str(e))
    except AuthError as e:
        sys.exit(str(e))
    return c


def cmd_login(_):
    make_client()
    print("OK - login berhasil, token didapat.")


def cmd_projects(_):
    c = make_client()
    seen = {}
    for p in c.list_kegiatan() + c.list_keuangan():
        seen[p["id_usulan_kegiatan"]] = p
    for idu, p in seen.items():
        print(f"{idu}  [{p.get('nama_skema','')} {p.get('tahun','')}]  {p.get('judul','')[:70]}")


def cmd_pull(args):
    c = make_client()
    sync = Synchronizer(c, Store())
    entries = sync.pull(args.jenis, args.id_usulan)
    print(json.dumps(entries, indent=2, ensure_ascii=False))
    print(f"\n{len(entries)} entri di server.", file=sys.stderr)


def _import_csv(jenis: str, id_usulan: str, path: str):
    store = Store()
    required = set(FIELDS[jenis])
    n = 0
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            berkas = (row.pop("berkas", "") or "").strip() or None
            data = {k: row[k] for k in FIELDS[jenis] if k in row}
            missing = required - set(data)
            if missing:
                sys.exit(f"Kolom CSV kurang: {missing}")
            if jenis == "keuangan" and not data.get("total"):
                try:
                    data["total"] = fmt_num(float(data["harga_satuan"]) * float(data["qty"]))
                except ValueError:
                    data["total"] = "0"
            store.add(jenis, id_usulan, data, berkas_path=berkas)
            n += 1
    print(f"{n} baris '{jenis}' masuk antrian lokal (status pending).")


def cmd_import_kegiatan(args):
    _import_csv("kegiatan", args.id_usulan, args.csv)


def cmd_import_keuangan(args):
    _import_csv("keuangan", args.id_usulan, args.csv)


def cmd_sync(args):
    c = make_client()
    res = Synchronizer(c, Store()).push(args.jenis, id_usulan=args.id_usulan)
    print(f"Push selesai: {res.ok} sukses, {res.failed} gagal.")
    for e in res.errors:
        print("  -", e)


def cmd_delete(args):
    c = make_client()
    Synchronizer(c, Store()).delete_remote(args.jenis, args.id_usulan, args.entry_id)
    print(f"Entri {args.entry_id} dihapus dari server.")


def main():
    ap = argparse.ArgumentParser(description="Simbelmawa Logbook CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login").set_defaults(func=cmd_login)
    sub.add_parser("projects").set_defaults(func=cmd_projects)

    p = sub.add_parser("pull"); p.add_argument("jenis", choices=["kegiatan", "keuangan"])
    p.add_argument("id_usulan"); p.set_defaults(func=cmd_pull)

    p = sub.add_parser("import-kegiatan"); p.add_argument("id_usulan")
    p.add_argument("csv"); p.set_defaults(func=cmd_import_kegiatan)

    p = sub.add_parser("import-keuangan"); p.add_argument("id_usulan")
    p.add_argument("csv"); p.set_defaults(func=cmd_import_keuangan)

    p = sub.add_parser("sync"); p.add_argument("jenis", choices=["kegiatan", "keuangan"])
    p.add_argument("id_usulan"); p.set_defaults(func=cmd_sync)

    p = sub.add_parser("delete"); p.add_argument("jenis", choices=["kegiatan", "keuangan"])
    p.add_argument("id_usulan"); p.add_argument("entry_id"); p.set_defaults(func=cmd_delete)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
