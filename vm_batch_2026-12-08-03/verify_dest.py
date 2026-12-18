#!/usr/bin/env python3
"""Verifica clips ya escritos en el destino, LEYENDO DESDE GCS (no desde el reporte del exportador). Solo lectura.

    python verify_dest.py --dest gs://nurvai-mind/entrega/batch-2026-12-08 --stems S1 S2 ...   (o --sample N)
Comprueba: sha256 del manifest == sha256 recalculado leyendo el .mcap del destino; MD5 y tamaño origen == destino;
`calibration_full.json` == registro `calibration_json` del .mcap del destino; registros Metadata presentes (con índice).
"""
import argparse, hashlib, json, random, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import export_clips as E


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", required=True)
    ap.add_argument("--clips", type=Path, default=Path("batch_2026-12-08-03_clips.json"))
    ap.add_argument("--stems", nargs="*", default=None)
    ap.add_argument("--sample", type=int, default=0)
    a = ap.parse_args()
    dest = a.dest.rstrip("/")
    st = E.Gcloud()
    src = {c["stem"]: c for c in json.loads(a.clips.read_text())}
    rows = {r["clip_id"]: r for r in map(json.loads, st.cat(f"{dest}/manifest.jsonl").splitlines())}
    stems = a.stems or sorted(rows)
    if a.sample: stems = random.Random(1).sample(sorted(rows), min(a.sample, len(rows)))
    bad = 0
    for s in stems:
        d = f"{dest}/{s}/{s}.mcap"; errs = []
        h = hashlib.sha256()
        for chunk in st.stream(d): h.update(chunk)
        if s not in rows: errs.append("no está en el manifest")
        elif h.hexdigest() != rows[s]["sha256"]: errs.append("sha256 distinto")
        if st.md5(d) != st.md5(src[s]["url"]): errs.append("md5 distinto al origen")
        if st.size(d) != st.size(src[s]["url"]): errs.append("tamaño distinto al origen")
        p = E.probe(st, d); rec = p["records"]
        cal = json.loads(rec["calibration_json"]["content"])
        full = json.loads(st.cat(f"{dest}/{s}/{s}_calibration_full.json"))
        if cal != full: errs.append("calibration_full != calibration_json del .mcap")
        need = {"calibration_json", "calibration_selection", "device", "handtrack_segment"}
        if need - set(rec): errs.append(f"faltan registros {sorted(need - set(rec))}")
        print(("OK   " if not errs else "FALLA"), s, "sha256", h.hexdigest()[:12], errs or "")
        bad += bool(errs)
    print(f"\nverificados {len(stems)} | con fallas {bad}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
