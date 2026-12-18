#!/usr/bin/env python3
"""Aplica los manifiestos de build_manifest.py a las partes de `entrada/`: inyecta los registros
Metadata que falten (mcap_inject.py, sin recomprimir) y sube la copia a --out-prefix.

    apply_manifest.py --manifest-dir ../manifest --gcs-prefix gs://nurvai-mind/entrada \\
        --out-prefix gs://nurvai-mind/tmp/recovery/fixed-full --workdir /data/fixfull   # DRY-RUN
    apply_manifest.py ... --only GRUPO --apply                                        # un grupo
    apply_manifest.py ... --apply                                                     # el lote

NUNCA escribe dentro de --gcs-prefix (el watcher reacciona ahí): --out-prefix no puede estar dentro
ni contenerlo. Sin --apply solo imprime el plan: lee el final de cada parte (gcloud storage cat
--range) para saber qué registros ya trae, y no descarga ni sube nada.

Por parte, con --apply: descarga (o lee del montaje con --mount-root) → inyecta solo lo que falta →
verifica (mismos mensajes/canales; registros esperados) → sube con --no-clobber → compara tamaño.
Estados: restored, exists (el destino ya estaba), complete (ya traía todo), failed.
Reanudable: done.jsonl y report.jsonl en el workdir.
"""
import argparse
import json
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import manifest_logic as ml  # noqa: E402
import mcap_inject  # noqa: E402
import minio_tail  # noqa: E402
import restore_mcap_metadata as rmm  # noqa: E402

DISK_FACTOR = 2.2


class Storage(rmm.GcloudStorage):
    def tail(self, url: str, n: int) -> bytes:
        return subprocess.run(["gcloud", "storage", "cat", f"--range=-{n}", url],
                              check=True, capture_output=True).stdout

    def exists_prefix_urls(self, prefix: str) -> set:
        try:
            return {o.url for o in self.list_mcaps(prefix)}
        except subprocess.CalledProcessError as e:  # prefijo aún inexistente
            if "matched no objects" in (e.stderr or "") or "One or more URLs matched no objects" in (e.stderr or ""):
                return set()
            raise


def group_parts(objs: List[rmm.Obj], deliverables_groups: tuple = rmm.DEFAULT_DELIVERABLES_GROUPS):
    """Una parte por (grupo, índice). Para `deliverables_groups` (a ese grupo se le subió la carpeta
    de salida entera a entrada/) solo valen las de `<grupo>/deliverables/`; las normales se ignoran.
    En los demás grupos, una ruta `deliverables/` no es una parte y queda en `unmatched`. Nunca dos
    objetos para la misma (grupo, índice): compartirían destino y carpeta de trabajo."""
    parts, unmatched, seen = [], [], {}
    for o in sorted(objs, key=lambda o: o.url):
        path = o.url.removeprefix("gs://")
        normal, deliv = rmm.PART_RE.search(path), rmm.DELIVERABLES_RE.search(path)
        if normal and normal["group"] in deliverables_groups:
            unmatched.append(o)          # se toma solo de deliverables/
            continue
        if deliv and deliv["group"] not in deliverables_groups:
            unmatched.append(o)
            continue
        hit = normal or deliv
        if not hit:
            unmatched.append(o)
            continue
        key = (hit["group"], int(hit["idx"]))
        if key in seen:
            raise RuntimeError(f"dos objetos para la misma parte {key}: {seen[key]} y {o.url}")
        seen[key] = o.url
        parts.append(rmm.Part(hit["group"], int(hit["idx"]), o))
    return parts, unmatched


def load_manifests(d: Path) -> Dict[str, dict]:
    out = {}
    for p in sorted(d.glob("*.json")):
        if p.name.startswith("_"):
            continue
        m = json.loads(p.read_text(encoding="utf-8"))
        if m.get("schema") != "mcap-metadata-manifest/1":
            raise ValueError(f"{p.name}: esquema desconocido {m.get('schema')!r}")
        out[m["group"]] = m
    return out


def dest_url(out_prefix: str, part: rmm.Part) -> str:
    return f"{out_prefix.rstrip('/')}/{part.group}/{part.name}"


def in_manifest(manifest: dict, part) -> bool:
    """¿El manifiesto se armó cuando esta parte ya existía? Si llegó después, no se toca: le
    faltaría su split_info."""
    return str(part.idx) in manifest["report"]["categories"]


def missing_records(wanted: dict, have_names) -> list:
    return [(n, f) for n, f in wanted.items() if n not in have_names]


def fill_video_topic(records: list, src: Path) -> list:
    out = []
    for name, f in records:
        if name == "perception_describe_task" and f.get("video_topic", None) == "":
            topic = rmm.video_topic(src)
            if not topic:
                raise RuntimeError("no hay exactamente un canal foxglove.CompressedVideo: video_topic indeterminado")
            f = {**f, "video_topic": topic}
        out.append((name, f))
    return out


def verify_copy(src: Path, out: Path, expected: list) -> None:
    mcap_inject.verify(out, expected)
    a, b = rmm._summary(src), rmm._summary(out)
    if a is None or b is None:
        raise RuntimeError("alguno de los archivos no tiene summary")
    if a.statistics.message_count != b.statistics.message_count:
        raise RuntimeError(f"mensajes distintos: {a.statistics.message_count} -> {b.statistics.message_count}")
    if sorted(c.topic for c in a.channels.values()) != sorted(c.topic for c in b.channels.values()):
        raise RuntimeError("los canales no coinciden")
    if len(a.chunk_indexes) != len(b.chunk_indexes):
        raise RuntimeError("distinto número de chunks")
    from mcap.reader import make_reader
    with open(out, "rb") as f:
        got = {m.name: dict(m.metadata) for m in make_reader(f).iter_metadata()}
    for n, fields in expected:
        if got.get(n) != fields:
            raise RuntimeError(f"la librería mcap no lee bien el registro {n!r}")


def restore_part(storage, part, manifest, workdir: Path, out_prefix: str, mount_root: Optional[Path]) -> str:
    dest = dest_url(out_prefix, part)
    if storage.exists(dest):
        return "exists"
    if not in_manifest(manifest, part):
        return "stale_manifest"
    wanted = ml.records_for_part(manifest, part.idx)
    d = workdir / "work" / part.group / str(part.idx)
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"fixed_{part.name}"
    try:
        if mount_root:
            src = rmm.mount_path(mount_root, part.obj.url)
        else:
            free = shutil.disk_usage(workdir).free
            if free < part.obj.size * DISK_FACTOR:
                raise RuntimeError(f"sin espacio en {workdir}: libre {free / 1e9:.1f} GB, "
                                   f"hacen falta ~{part.obj.size * DISK_FACTOR / 1e9:.1f} GB")
            src = d / part.name
            storage.download(part.obj.url, src)
        summary = rmm._summary(src)
        if summary is None:
            raise RuntimeError("el archivo no tiene summary")
        if rmm._unindexed_metadata(summary):
            raise RuntimeError("tiene registros Metadata sin índice: una copia los perdería. Revisar a mano.")
        todo = fill_video_topic(missing_records(wanted, {mi.name for mi in summary.metadata_indexes}), src)
        if not todo:
            return "complete"
        try:
            mcap_inject.inject_metadata(src, out, todo)
        except mcap_inject.McapError as e:
            if "already has" in str(e):
                return "complete"
            raise
        verify_copy(src, out, todo)
        storage.upload(out, dest)
        after = storage.stat(dest)
        if after.size != out.stat().st_size:
            raise RuntimeError(f"tamaño remoto {after.size} != local {out.stat().st_size}")
        return "restored"
    finally:
        shutil.rmtree(d, ignore_errors=True)
        try:
            d.parent.rmdir()
        except OSError:
            pass


def plan_part(storage, part, manifest) -> dict:
    """Dry-run: qué le falta a la parte, leyendo solo su final. `unknown` si no se pudo leer."""
    if not in_manifest(manifest, part):
        return {"state": "stale_manifest", "add": []}
    wanted = ml.records_for_part(manifest, part.idx)
    try:
        have = minio_tail.read_metadata_from_tail(part.obj.url, part.obj.size, tail_fn=storage.tail,
                                                   names_only=True)
    except Exception as e:  # noqa: BLE001
        return {"state": "unknown", "why": f"{type(e).__name__}: {e}", "add": sorted(wanted)}
    add = [n for n in wanted if n not in have]
    return {"state": "complete" if not add else "fix", "add": add, "has": sorted(have)}


def _read_done(path: Path) -> set:
    if not path.is_file():
        return set()
    return {json.loads(l)["url"] for l in path.read_text().splitlines() if l.strip()}


def main(argv: Optional[List[str]] = None, storage=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest-dir", required=True)
    ap.add_argument("--gcs-prefix", required=True)
    ap.add_argument("--out-prefix", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--mount-root", default=None, help="Raíz del bucket montado (gcsfuse): lee de ahí sin descargar.")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--jobs", type=int, default=2)
    args = ap.parse_args(argv)

    a, b = args.gcs_prefix.rstrip("/") + "/", args.out_prefix.rstrip("/") + "/"
    if a.startswith(b) or b.startswith(a):
        ap.error("--out-prefix no puede estar dentro de --gcs-prefix (ni al revés): "
                 "no se escribe en entrada/.")

    storage = storage or Storage()
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    manifests = load_manifests(Path(args.manifest_dir))
    if not manifests:
        print(f"ERROR: sin manifiestos en {args.manifest_dir}", file=sys.stderr)
        return 2
    objs = storage.list_mcaps(args.gcs_prefix)
    if not objs:
        print("ERROR: lista vacía de entrada/ (¿sesión de gcloud caducada?)", file=sys.stderr)
        return 2
    parts, unmatched = group_parts(objs)
    no_manifest = sorted({p.group for p in parts if p.group not in manifests})
    parts = [p for p in parts if p.group in manifests]
    if args.only is not None:
        parts = [p for p in parts if p.group in set(args.only)]
    done = _read_done(workdir / "done.jsonl")
    todo = [p for p in parts if p.obj.url not in done]
    if args.limit is not None:
        todo = todo[: args.limit]

    print(f"manifiestos: {len(manifests)}   partes en entrada/: {len(objs)}   a procesar: {len(todo)} "
          f"({sum(p.obj.size for p in todo) / 1e9:.1f} GB)")
    print(f"grupos sin manifiesto (no se tocan): {len(no_manifest)}   sin patrón (no se tocan): {len(unmatched)}")
    for o in unmatched:
        print(f"  sin patrón {o.size / 1e9:6.2f} GB  {o.url}")
    print(f"destino: {args.out_prefix}")

    if not args.apply:
        existing = storage.exists_prefix_urls(args.out_prefix) if hasattr(storage, "exists_prefix_urls") else set()
        with ThreadPoolExecutor(max_workers=8) as ex:
            plans = list(ex.map(lambda p: plan_part(storage, p, manifests[p.group]), todo))
        c, adds, unk = Counter(), Counter(), []
        gb = 0.0
        for p, pl in zip(todo, plans):
            if dest_url(args.out_prefix, p) in existing:
                c["exists"] += 1
                continue
            c[pl["state"]] += 1
            if pl["state"] != "complete":
                gb += p.obj.size / 1e9
                adds.update(pl["add"])
            if pl["state"] == "unknown":
                unk.append((p.obj.url, pl["why"]))
        print(f"\nplan: {dict(c)}   a copiar: {gb:.1f} GB")
        print(f"registros que se añadirían: {dict(adds)}")
        for u, why in unk[:10]:
            print(f"  no se pudo leer el final: {u}: {why}")
        if len(unk) > 10:
            print(f"  … y {len(unk) - 10} más")
        print("\nDRY-RUN: no se cambió nada. Usa --apply para ejecutar.")
        return 0

    mount = Path(args.mount_root).expanduser() if args.mount_root else None
    lock = threading.Lock()
    counts: Dict[str, int] = {}
    failures = 0

    def _one(part):
        t = time.time()
        try:
            status = restore_part(storage, part, manifests[part.group], workdir, args.out_prefix, mount)
            err = None
        except Exception as e:  # noqa: BLE001
            status, err = "failed", f"{type(e).__name__}: {e}"
            if isinstance(e, subprocess.CalledProcessError):
                tail = ((e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else e.stderr) or "").strip()
                err += f" | stderr: {tail[-600:]}"
        row = {"url": part.obj.url, "status": status, "error": err, "s": round(time.time() - t, 1),
               "bytes": part.obj.size}
        with lock:
            counts[status] = counts.get(status, 0) + 1
            with open(workdir / "report.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            if status in ("restored", "exists", "complete"):
                with open(workdir / "done.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({"url": part.obj.url}) + "\n")
            print(f"[{sum(counts.values())}/{len(todo)}] {status:9s} {part.name}" + (f"  {err}" if err else ""), flush=True)
        return status

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        for fut in as_completed([ex.submit(_one, p) for p in todo]):
            if fut.result() == "failed":
                failures += 1
    print(f"\nresumen: {counts}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
