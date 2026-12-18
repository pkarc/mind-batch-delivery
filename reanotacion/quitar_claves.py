#!/usr/bin/env python3
"""Quita claves del estado del watcher (.watcher_state.json) para que las reprocese.

    quitar_claves.py --state RUTA/.watcher_state.json --claves claves.json --grupo 3|28|32|pendientes [--apply]
    quitar_claves.py --state RUTA/.watcher_state.json --grupo explicitas --keys CLAVE1 CLAVE2 ... [--apply]

Solo hacer con el servicio PARADO. Sin --apply solo muestra qué haría. Con --apply: copia el estado a
un .bak-<UTC> en el directorio ACTUAL y lo reescribe (mismo formato). Verifica que todas las claves existan y estén 'failed'
(si alguna está 'done' o no existe, se niega) y que el resultado tenga exactamente N claves menos.
"""
import argparse, json, sys, shutil, datetime as dt
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--state", type=Path, required=True)
ap.add_argument("--claves", type=Path, required=False, default=None)
ap.add_argument("--grupo", required=True, help="3 (prueba), 28 (prioritarias), 32 (todas) o 'todas_failed_de_la_lista'")
ap.add_argument("--keys", nargs="*", default=None, help="con --grupo explicitas: claves exactas (ruta relativa a entrada/)")
ap.add_argument("--apply", action="store_true")
a = ap.parse_args()

claves = json.loads(a.claves.read_text()) if a.claves else {}
if a.grupo == "explicitas":
    if not a.keys:
        sys.exit("--grupo explicitas requiere --keys")
    keys = list(a.keys)
elif a.grupo == "3":
    keys = sorted(claves["32_todas"])[:3]
elif a.grupo == "28":
    keys = claves["28_prioritarias"]
elif a.grupo == "32":
    keys = claves["32_todas"]
elif a.grupo == "pendientes":
    # todas las de la lista (32 originales + 6 nuevas de 03-11) que SIGAN 'failed'; las que ya están done/ausentes se saltan
    cand = claves["32_todas"] + claves.get("6_nuevas_03-11", [])
    _st = json.loads(a.state.read_text())
    keys = [k for k in cand if _st.get(k, {}).get("status") == "failed"]
    print(f"pendientes: {len(keys)} de {len(cand)} siguen 'failed' (las demás ya se reprocesaron)")
else:
    sys.exit("--grupo debe ser 3, 28, 32, pendientes o explicitas")

raw = a.state.read_text()
state = json.loads(raw)
bad = [k for k in keys if k not in state or state[k].get("status") != "failed"]
if bad:
    sys.exit(f"ABORTO: {len(bad)} claves no existen o no están 'failed' (¿el estado cambió?): {bad[:3]}")
new = {k: v for k, v in state.items() if k not in set(keys)}
assert len(new) == len(state) - len(keys)
print(f"estado: {len(state)} claves -> {len(new)} (quita {len(keys)}); failed restantes: "
      f"{sum(1 for v in new.values() if v.get('status') == 'failed')}")
for k in keys[:5]:
    print("  quita:", k)
if not a.apply:
    print("DRY-RUN: no se cambió nada"); sys.exit(0)
bak = Path.cwd() / (a.state.name.lstrip(".") + ".bak-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
shutil.copyfile(a.state, bak)             # el respaldo va al directorio actual, NO dentro de annotated/
indent = 2 if raw.startswith('{\n  ') else None
a.state.write_text(json.dumps(new, indent=indent, ensure_ascii=False), encoding="utf-8")   # servicio parado
back = json.loads(a.state.read_text())    # que se lea de vuelta
assert back == new, "el archivo escrito no coincide"
print("ESCRITO. Respaldo local en", bak)
