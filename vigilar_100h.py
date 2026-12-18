#!/usr/bin/env python3
"""Vigila la llegada de .mcap nuevos a gs://nurvai-mind/entrada/ (SOLO LECTURA) hasta completar las horas que faltan para 100 h.

    python vigilar_100h.py --objetivo-h 4.634 --cada-min 10 --max-min 115 [--umbral-sin-llegadas-min 0]

Cada ciclo: lista entrada/ y annotated/ (por carpeta de fecha), descarga los delivery_manifest.json de las sesiones nuevas,
y calcula: clips y sesiones NUEVOS (no entregados en ningún batch), cuántas horas están LISTAS (sesión completa en entrada con todos
sus clips anotados), cuántas esperan anotación y cuándo llegó el último .mcap. Termina (rc 0) al alcanzar --objetivo-h de horas
LISTAS, o (rc 3) al agotar --max-min. Escribe una línea por ciclo en stdout. No escribe en GCS/MinIO.
"""
import argparse, glob, json, os, subprocess, sys, time
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(REPO, ".vigilancia_100h")


def gs_json(url):
    p = subprocess.run(["gcloud", "storage", "ls", "-r", "--json", url], capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return [i for i in json.loads(p.stdout or "[]") if i.get("type") == "cloud_object"]


def folders():
    p = subprocess.run(["gcloud", "storage", "ls", "gs://nurvai-mind/entrada/"], capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return [l.rstrip("/").rsplit("/", 1)[-1] for l in p.stdout.splitlines() if l.rstrip().endswith("/") and l.rstrip("/").rsplit("/", 1)[-1] != "entrada"]


def delivered():
    s = set()
    for f in glob.glob(os.path.join(REPO, "batch_2026-12-*_clips.json")):
        s |= {c["stem"] for c in json.load(open(f))}
    return s


def manifest(d, g):
    path = os.path.join(CACHE, d, f"{g}.json")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        p = subprocess.run(["gcloud", "storage", "cp", f"gs://nurvai-mind/entrada/{d}/{g}/{g}/delivery_manifest.json", path], capture_output=True)
        if p.returncode != 0:
            return None
    return json.load(open(path))


def ciclo(dev):
    fs = folders()
    if fs is None:
        return {"error": "no se pudo listar entrada/"}
    mc = {}
    for d in fs:
        L = gs_json(f"gs://nurvai-mind/entrada/{d}/")
        if L is None:
            return {"error": f"no se pudo listar entrada/{d}"}
        for i in L:
            u = i["url"].split("#")[0]
            if u.endswith(".mcap"):
                mc[u.rsplit("/", 1)[1][:-5]] = (d, u.split(f"/{d}/")[1].split("/")[0], datetime.fromisoformat(i["metadata"]["timeCreated"].replace("Z", "+00:00")))
    new = {s: v for s, v in mc.items() if s not in dev}
    ann = {}
    for d in {v[0] for v in new.values()}:
        A = gs_json(f"gs://nurvai-mind/annotated/{d}/")
        if A is None:
            return {"error": f"no se pudo listar annotated/{d}"}
        for i in A:
            u = i["url"].split("#")[0]
            if u.endswith("_annotations.json") and int(i["metadata"]["size"]) > 0:
                ann[u.rsplit("/", 1)[1].removesuffix("_annotations.json")] = True
    groups = {}
    for s, (d, g, t) in new.items():
        groups.setdefault((d, g), set()).add(s)
    listo = esp = 0.0
    n_listo = n_esp = 0
    sin_manifest = []
    for (d, g), have in groups.items():
        dm = manifest(d, g)
        if dm is None:
            sin_manifest.append(g); continue
        segs = {x["id"]: int(x["duration_ns"]) / 1e9 for x in dm["segments"]}
        if set(segs) != have:
            esp += sum(segs.values()) / 3600; n_esp += 1; continue        # sesión aún incompleta en entrada
        if all(x in ann for x in segs):
            listo += sum(segs.values()) / 3600; n_listo += 1
        else:
            esp += sum(segs.values()) / 3600; n_esp += 1
    last = max((v[2] for v in new.values()), default=None)
    return {"carpetas": fs, "en_entrada": len(mc), "nuevos_clips": len(new), "sesiones_nuevas": len(groups), "listas_h": listo, "listas_ses": n_listo,
            "esperan_h": esp, "esperan_ses": n_esp, "ultimo": last, "sin_manifest": sin_manifest}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--objetivo-h", type=float, required=True)
    ap.add_argument("--cada-min", type=float, default=10)
    ap.add_argument("--max-min", type=float, default=115)
    a = ap.parse_args()
    dev = delivered()
    print(f"inicio {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} | clips ya entregados: {len(dev)} | objetivo: {a.objetivo_h} h LISTAS", flush=True)
    t0 = time.time(); n = 0
    while True:
        n += 1
        r = ciclo(dev); now = datetime.now(timezone.utc)
        if "error" in r:
            print(f"[{now:%H:%M}Z] ciclo {n}: {r['error']} (se reintenta)", flush=True)
        else:
            ult = r["ultimo"].strftime("%d %H:%M:%SZ") if r["ultimo"] else "-"
            print(f"[{now:%H:%M}Z] ciclo {n}: carpetas {r['carpetas']} | nuevos {r['nuevos_clips']} clips / {r['sesiones_nuevas']} sesiones | "
                  f"LISTAS {r['listas_h']:.3f} h ({r['listas_ses']} ses) | esperan {r['esperan_h']:.3f} h ({r['esperan_ses']} ses) | último .mcap {ult}"
                  f"{' | sin manifest: ' + str(r['sin_manifest']) if r['sin_manifest'] else ''}", flush=True)
            if r["listas_h"] >= a.objetivo_h:
                print(f"OBJETIVO ALCANZADO: {r['listas_h']:.3f} h listas >= {a.objetivo_h} h", flush=True); return 0
        if time.time() - t0 + a.cada_min * 60 > a.max_min * 60:
            print(f"TIEMPO AGOTADO ({a.max_min} min). Último estado arriba.", flush=True); return 3
        time.sleep(a.cada_min * 60)


if __name__ == "__main__":
    sys.exit(main())
