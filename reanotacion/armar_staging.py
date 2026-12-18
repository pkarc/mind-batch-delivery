#!/usr/bin/env python3
"""Arma un directorio de staging para que el watcher procese SOLO unas claves (las prioritarias).

    armar_staging.py --claves staging_claves.json --entrada ~/nurvai-mind/entrada --staging /var/tmp/nurvai-staging [--apply]
    armar_staging.py --staging /var/tmp/nurvai-staging --limpiar --apply        # deshacer: borra SOLO enlaces y carpetas vacías

Layout (validado con `organize`): directorios de grupo REALES y un symlink por cada .mcap
(`<staging>/<grupo>/<stem>.mcap -> <entrada>/<grupo>/<stem>.mcap`). `Path.rglob` no sigue symlinks a directorios, pero sí
a archivos. La clave del estado del watcher (ruta relativa a WATCH_DIR) queda idéntica a la de la carpeta plana.
El staging debe vivir FUERA del ANNOTATED_DIR, del work-dir del watcher y del montaje del bucket. Sin --apply no cambia nada.
"""
import argparse, json, os, sys
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--staging", type=Path, required=True)
ap.add_argument("--claves", type=Path)
ap.add_argument("--entrada", type=Path)
ap.add_argument("--limpiar", action="store_true")
ap.add_argument("--apply", action="store_true")
a = ap.parse_args()
st = a.staging.expanduser().resolve()
for bad in ("nurvai-mind", "nurvai-watcher", "annotated"):
    if bad in st.parts or st.name == bad:
        sys.exit(f"ABORTO: el staging no puede estar en/dentro de '{bad}': {st}")
if st in (Path("/"), Path("/var"), Path("/var/tmp"), Path.home()):
    sys.exit(f"ABORTO: ruta de staging demasiado general: {st}")

if a.limpiar:
    if not st.exists():
        sys.exit("no existe: nada que limpiar")
    items = [p for p in st.rglob("*") if p.is_symlink()]
    others = [p for p in st.rglob("*") if p.is_file() and not p.is_symlink()]
    if others:
        sys.exit(f"ABORTO: hay archivos que no son enlaces dentro del staging: {others[:3]}")
    print(f"enlaces a borrar: {len(items)}")
    if a.apply:
        for p in items:
            p.unlink()
        for d in sorted((p for p in st.rglob("*") if p.is_dir()), reverse=True):
            d.rmdir()
        st.rmdir()
        print("staging borrado")
    else:
        print("DRY-RUN: no se cambió nada")
    sys.exit(0)

if not (a.claves and a.entrada):
    sys.exit("--claves y --entrada son obligatorios (salvo con --limpiar)")
entrada = a.entrada.expanduser().resolve()
keys = json.loads(a.claves.read_text())["claves_staging"]
missing = [k for k in keys if not (entrada / k).is_file()]
if missing:
    sys.exit(f"ABORTO: {len(missing)} archivos no existen en {entrada} (¿montaje?): {missing[:3]}")
print(f"claves: {len(keys)} | grupos: {len({k.split('/')[0] for k in keys})} | staging: {st}")
if any("/" not in k or k.split('/')[0][2] == '-' for k in keys):
    sys.exit("ABORTO: solo se esperan claves planas <grupo>/<stem>.mcap")
new = 0
for k in keys:
    link = st / k
    target = entrada / k
    if link.is_symlink():
        if os.readlink(link) != str(target):
            sys.exit(f"ABORTO: {link} ya apunta a otro sitio: {os.readlink(link)}")
        continue
    new += 1
    if a.apply:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
print(f"enlaces nuevos: {new} (ya existían {len(keys) - new})")
if not a.apply:
    print("DRY-RUN: no se cambió nada"); sys.exit(0)
bad = [k for k in keys if not (st / k).exists() or (st / k).stat().st_size != (entrada / k).stat().st_size]
if bad:
    sys.exit(f"ERROR: enlaces rotos o de otro tamaño: {bad[:3]}")
n = len([p for p in st.rglob('*.mcap')])
print(f"OK: {n} .mcap visibles por rglob en el staging, todos resuelven y miden lo mismo que el original")
