#!/usr/bin/env python3
"""Copia el recording.mcap de hand_track_mediapipe (MinIO) a B2 con otro nombre.

  minio-a/trinet/YYYY/MM/DD/<dev>/<g>/_pulsar_out/post/hand_track_mediapipe/recording.mcap
  -> b2/nurvai-mind/trinet/YYYY/MM/DD/<dev>/<g>/<g>.mcap

Solo usa `mc` (alias ya configurados). Los datos pasan por la máquina que lo corre
(streaming, sin disco). Dry-run por defecto; --apply escribe. No sobrescribe: si el
destino existe con el mismo tamaño lo salta, con otro tamaño lo marca conflicto.
Sin recording.mcap en el origen -> 'missing' (no es error). Reanudable.
"""
import argparse, json, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed

SRC_SUFFIX = "_pulsar_out/post/hand_track_mediapipe/recording.mcap"


def stat(path, intentos=4):
    """Con reintentos ante errores transitorios (B2 a veces da timeout en ?location=).

    Devuelve (size|None, error|None). None sin error = no existe.

    mc imprime el motivo en error.cause.message ("Object does not exist"), no en
    error.message, y a veces antes una línea más específica (p. ej. NoSuchBucket).
    """
    for i in range(intentos):
        r = _stat1(path)
        if r[1] is None or "does not exist" in r[1] or i == intentos - 1:
            return r
        time.sleep(2 ** i)


def _stat1(path):
    p = subprocess.run(["mc", "stat", "--json", path], capture_output=True, text=True)
    msgs, missing = [], False
    for line in p.stdout.splitlines():
        try:
            j = json.loads(line)
        except json.JSONDecodeError:
            continue
        if j.get("status") == "success":
            return int(j["size"]), None
        e = j.get("error") or {}
        cause = (e.get("cause") or {})
        if cause.get("message") == "Object does not exist":
            missing = True
        else:
            msgs.append((cause.get("message") or e.get("message") or "")[:200])
    msgs = [m for m in msgs if m and not m.startswith("Unable to stat")]
    if msgs:                      # bucket inexistente, credenciales, red...
        return None, "; ".join(msgs)
    if missing:
        return None, None
    return None, (p.stderr.strip()[:200] or f"mc stat rc={p.returncode}")


def paths(ruta, src_alias, dst_alias, dst_bucket):
    ruta = ruta.strip().strip("/")
    rel = ruta.split("/", 1)[1]                      # sin el alias: trinet/...
    g = rel.rsplit("/", 1)[-1]
    return f"{src_alias}/{rel}/{SRC_SUFFIX}", f"{dst_alias}/{dst_bucket}/{rel}/{g}.mcap"


def process(ruta, a):
    src, dst = paths(ruta, a.src_alias, a.dst_alias, a.dst_bucket)
    r = {"ruta": ruta, "src": src, "dst": dst}
    ssz, err = stat(src)
    if err:
        return {**r, "estado": "error", "detalle": "origen: " + err}
    if ssz is None:
        return {**r, "estado": "missing"}
    r["size"] = ssz
    dsz, err = stat(dst)
    if err:
        return {**r, "estado": "error", "detalle": "destino: " + err}
    if dsz is not None:
        return {**r, "estado": "exists" if dsz == ssz else "conflict", "dst_size": dsz}
    if not a.apply:
        return {**r, "estado": "would_copy"}
    p = subprocess.run(["mc", "cp", src, dst], capture_output=True, text=True)
    if p.returncode:
        return {**r, "estado": "error", "detalle": "cp: " + p.stderr.strip()[:300]}
    dsz, err = stat(dst)
    if err or dsz != ssz:
        return {**r, "estado": "error", "detalle": f"verificación: destino {dsz} != origen {ssz} {err or ''}"}
    return {**r, "estado": "copied"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("lista", help="archivo con una ruta de grupo por línea (minio-a/trinet/.../<g>)")
    ap.add_argument("--src-alias", default="minio-a")
    ap.add_argument("--dst-alias", default="b2")
    ap.add_argument("--dst-bucket", default="nurvai-mind")
    ap.add_argument("--only", help="solo la sesión con este nombre (prueba de 1)")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--report", default="b2_copy_report.jsonl")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    rutas = [l.strip() for l in open(a.lista) if l.strip()]
    if a.only:
        rutas = [r for r in rutas if r.rstrip("/").endswith(a.only)]
    if not rutas:
        sys.exit("lista vacía: nada que hacer")
    cnt, n, hecho = {}, len(rutas), 0
    t0 = time.time()

    def inicio(x):
        print(f"  -> {x.rstrip('/').rsplit('/', 1)[-1]} ...", file=sys.stderr, flush=True)
        return process(x, a)

    with open(a.report, "a") as rep, ThreadPoolExecutor(a.jobs) as ex:
        futs = [ex.submit(inicio, x) for x in rutas]
        for i, f in enumerate(as_completed(futs), 1):
            r = f.result()
            cnt[r["estado"]] = cnt.get(r["estado"], 0) + 1
            hecho += r.get("size", 0) if r["estado"] == "copied" else 0
            rep.write(json.dumps(r) + "\n"); rep.flush()
            seg = time.time() - t0
            print(f"[{i}/{n}] {r['estado']:<10} {r['ruta'].rsplit('/', 1)[-1]} "
                  f"{r.get('size', 0)/1e9:.2f} GB | copiado {hecho/1e9:.1f} GB "
                  f"({hecho/1e6/max(seg, 1):.0f} MB/s) | {seg:.0f}s {r.get('detalle', '')}",
                  file=sys.stderr, flush=True)
    gb = 0
    for l in open(a.report):
        j = json.loads(l)
        if j["estado"] in ("copied", "would_copy"):
            gb += j["size"]
    print("modo:", "APPLY" if a.apply else "dry-run", "| sesiones:", len(rutas), "|", cnt,
          f"| GB a copiar/copiados (acumulado del reporte): {gb/1e9:.1f}")
    sys.exit(1 if cnt.get("error") or cnt.get("conflict") else 0)


if __name__ == "__main__":
    main()
