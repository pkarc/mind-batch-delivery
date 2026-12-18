#!/usr/bin/env python3
"""Arma el JSON de metadata por clip del batch (`defaults` + `clips`) a partir del partner.

    build_batch_metadata.py --clips batch_2026-11-01_clips.json \\
        --csv mapeo_rutas_minio-a.csv --partners partners.json --out batch_metadata.json

El partner de un clip sale del CSV: la última parte de `ruta_minio_a` es el grupo (el nombre del
archivo sin el índice `_N`). `partners.json` guarda, por partner, lo que depende de él
(site_id, site_description, task_category, gloves) y `workers`: el worker_id por device, generado como
`<site_id>_W001`, `_W002`… por partner (orden por device_tag) la primera vez que aparece el device (los 8 primeros
hex del device_id, como `device_tag` del CSV). Si un partner del batch no está,
o tiene campos vacíos, o no está marcado `"confirmado": true`, el script añade su esqueleto a
partners.json, lista lo que falta y sale con código 1: se va llenando a medida que aparecen partners.
No escribe en GCS ni en MinIO.
"""
import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

CONSTANTS = {
    "device_model": "Panoculon Trinet", "mount": "head", "stabilization": "none",
    "native_resolution": [2304, 1296], "task_domain": "manufacturing", "setting": "in_situ", "flags": [],
}
PARTNER_FIELDS = ("site_id", "site_description", "task_category", "gloves")   # por partner
DEVICE_TAG_LEN = 8   # worker_id: partners.json -> <partner> -> workers -> {<8 hex del device_id>: worker_id}


def group_partners(csv_path: Path) -> dict:
    out = defaultdict(set)
    with open(csv_path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("ruta_minio_a"):
                out[r["ruta_minio_a"].rstrip("/").rsplit("/", 1)[-1]].add(r["partner"].strip())
    return out


def assign_workers(partners: dict, needed: dict) -> dict:
    """Asigna `<site_id>_W<NNN>` (consecutivo por partner) a los devices del batch que aún no tienen
    worker_id. Orden determinista (device_tag ascendente); los ya asignados no cambian. Devuelve
    {partner: {device_tag: worker_id}} con lo nuevo (y modifica `partners`)."""
    new = {}
    for p in sorted(needed):
        e = partners.get(p)
        if not e or not e.get("site_id"):
            continue
        workers = e.setdefault("workers", {})
        used = [int(m.group(1)) for v in workers.values() if v and (m := re.fullmatch(rf"{re.escape(e['site_id'])}_W(\d+)", v))]
        n = max(used, default=0)
        for tag in sorted(needed[p]):
            if not workers.get(tag):
                n += 1
                workers[tag] = f"{e['site_id']}_W{n:03d}"
                new.setdefault(p, {})[tag] = workers[tag]
    return new


def partner_problems(partners: dict, needed: dict) -> dict:
    """{partner: motivo} de los partners usados que no se pueden usar todavía.
    `needed` = {partner: {device_tag, ...}} (los devices con los que aparece en el batch)."""
    bad = {}
    for p in sorted(needed):
        e = partners.get(p)
        if e is None:
            bad[p] = "no está en partners.json"
        else:
            empty = [k for k in PARTNER_FIELDS if e.get(k) in (None, "")]
            no_worker = sorted(t for t in needed[p] if not (e.get("workers") or {}).get(t))
            if empty:
                bad[p] = f"campos vacíos: {empty}"
            elif no_worker:
                bad[p] = f"sin worker_id para los devices: {no_worker}"
            elif e.get("confirmado") is not True:
                bad[p] = 'sin confirmar (poner "confirmado": true cuando el valor sea el definitivo)'
    return bad


def build(clips: list, g2p: dict, partners: dict, devices: dict) -> tuple:
    """-> (metadata, problems). `devices` = {grupo: device_id}. `problems` = {clave: motivo};
    con problemas no hay metadata válida."""
    problems, per_clip, needed = {}, {}, defaultdict(set)
    for c in clips:
        stem, group = c["stem"], c["group"]
        ps = g2p.get(group, set())
        if len(ps) != 1:
            problems[stem] = "grupo sin partner en el CSV" if not ps else f"partner ambiguo: {sorted(ps)}"
            continue
        dev = (devices.get(group) or "")[:DEVICE_TAG_LEN]
        if not dev:
            problems[stem] = "grupo sin device_id (manifiesto)"
            continue
        p = next(iter(ps))
        needed[p].add(dev)
        per_clip[stem] = (p, dev)
    assign_workers(partners, needed)
    for p, why in partner_problems(partners, needed).items():
        problems[f"partner:{p}"] = why
    if problems:
        return None, problems
    meta = {"defaults": dict(CONSTANTS),
            "clips": {stem: {**{k: partners[p][k] for k in PARTNER_FIELDS}, "worker_id": partners[p]["workers"][dev]}
                      for stem, (p, dev) in per_clip.items()}}
    return meta, {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clips", type=Path, required=True)
    ap.add_argument("--csv", type=Path, required=True)
    ap.add_argument("--partners", type=Path, required=True)
    ap.add_argument("--manifest-dir", type=Path, required=True, help="manifiestos de build_manifest.py (device de cada grupo)")
    ap.add_argument("--extra-partner-map", type=Path, default=None,
                    help="JSON {grupo: partner} para grupos que NO están en el CSV (el CSV manda si el grupo está en los dos)")
    ap.add_argument("--extra-device-map", type=Path, default=None,
                    help="JSON {grupo: device_id} para grupos sin manifiesto en --manifest-dir (el manifiesto manda si existe)")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)

    clips = json.loads(a.clips.read_text(encoding="utf-8"))
    partners = json.loads(a.partners.read_text(encoding="utf-8")) if a.partners.exists() else {}
    g2p = group_partners(a.csv)
    if a.extra_partner_map:
        for grp, p in json.loads(a.extra_partner_map.read_text(encoding="utf-8")).items():
            if grp not in g2p:
                g2p[grp] = {p}
    devices = {}
    for g in {c["group"] for c in clips}:
        mp = a.manifest_dir / f"{g}.json"
        if mp.exists():
            devices[g] = json.loads(mp.read_text(encoding="utf-8"))["shared"]["device"]["device_id"]
    if a.extra_device_map:
        for grp, dev in json.loads(a.extra_device_map.read_text(encoding="utf-8")).items():
            devices.setdefault(grp, dev)
    before = json.dumps(partners, sort_keys=True)
    meta, problems = build(clips, g2p, partners, devices)
    if json.dumps(partners, sort_keys=True) != before:   # worker_id nuevos generados
        a.partners.write_text(json.dumps(partners, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"worker_id generados y guardados en {a.partners}", file=sys.stderr)
    if problems:
        # esqueleto para los partners que faltan, para que solo haya que llenarlos
        used = defaultdict(set)
        for c in clips:
            if len(g2p.get(c["group"], ())) == 1 and devices.get(c["group"]):
                used[next(iter(g2p[c["group"]]))].add(devices[c["group"]][:DEVICE_TAG_LEN])
        added = [p for p in sorted(used) if p not in partners]
        for p in added:
            partners[p] = {**{k: None for k in PARTNER_FIELDS}, "workers": {}, "confirmado": False}
        for p in used:   # esqueleto de worker por cada device nuevo
            for t in sorted(used[p]):
                partners[p].setdefault("workers", {}).setdefault(t, None)
        if added or any(partners[p].get("workers") != {} for p in used):
            a.partners.write_text(json.dumps(partners, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            if added:
                print(f"añadidos a {a.partners}: {added}", file=sys.stderr)
        for k, why in problems.items():
            print(f"  FALTA {k}: {why}", file=sys.stderr)
        return 1
    a.out.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{a.out}: {len(meta['clips'])} clips", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
