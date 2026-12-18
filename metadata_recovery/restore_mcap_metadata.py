#!/usr/bin/env python3
"""Repone el metadata `perception_describe_task` en los .mcap de GCS que lo perdieron.

Un proceso posterior descartó el registro Metadata que escribe el worker. Cada `task_context.json`
sigue en MinIO (`<grupo>/_pulsar_out/post/perception_describe_task/`), y aquí se vuelve a escribir
en las partes del split (`entrada/<grupo>/<grupo>_N.mcap`). Todas las partes de un grupo reciben el
mismo metadata. No llama a Vertex: solo reescribe los archivos.

    recovery/fetch_task_contexts.sh minio-a/trinet ./task_contexts      # <grupo>.json por grupo
    recovery/restore_mcap_metadata.py --json-dir ./task_contexts \\
        --gcs-prefix gs://nurvai-mind/entrada --workdir /data/restore            # DRY-RUN: solo el plan
    recovery/restore_mcap_metadata.py ... --apply

NO reemplaza los originales: las copias con metadata se escriben en `--out-prefix` (por defecto
gs://nurvai-mind/tmp/recovery/fixed/<grupo>/<grupo>_N.mcap), que no puede estar dentro de
`--gcs-prefix`. Sustituir lo de `entrada/` es un paso aparte y manual.

Por defecto no cambia nada: imprime qué haría. Con `--apply`, por cada parte: baja el original a
disco local, escribe una copia con el registro, verifica (mismos mensajes y canales, registro
presente), la sube sin pisar nada (`--no-clobber`) y comprueba el tamaño remoto. Una parte cuyo
destino ya existe se omite, y un original que YA trae el registro `perception_describe_task` se deja
sin tocar y sin copia (con `--mount-root` ni siquiera se descarga: se mira su final por gcsfuse). Es reanudable: `done.jsonl` en el workdir recuerda lo ya hecho.

Autónomo a propósito: solo necesita este archivo, `mcap_source.py` (junto a él o en el directorio
superior) y `pip install "mcap>=1.2,<2"`. No importa el resto del repo, así que en la VM basta con
copiar esos dos archivos, sin clonar nada.

"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# mcap_source.py: junto a este archivo (paquete copiado a la VM) o en la raíz del repo.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mcap_source  # noqa: E402

COMPRESSED_VIDEO_SCHEMA = "foxglove.CompressedVideo"
REQUIRED_KEYS = ("task_name", "task_description", "task_name_es", "task_description_es",
                 "direction", "generated_at")

# entrada/<grupo>/<grupo>_<N>.mcap
PART_RE = re.compile(r"(?:^|/)(?P<group>[^/]+)/(?P=group)_(?P<idx>\d+)\.mcap$")
# entrada/<grupo>/deliverables/<grupo>_<N>.mcap: carpeta _pulsar_out subida entera por error.
DELIVERABLES_RE = re.compile(
    r"(?:^|/)(?P<group>[^/]+)/deliverables/(?P=group)_(?P<idx>\d+)\.mcap$"
)
# Grupos cuyas partes se toman SOLO de `deliverables/` (se ignoran las del formato normal).
# Caso puntual: a este grupo se le subió la carpeta de salida completa a entrada/.
DEFAULT_DELIVERABLES_GROUPS = ("20260717_210431_fe0088a7",)

# Espacio libre mínimo, como múltiplo del tamaño del archivo: original + copia + holgura.
DISK_FACTOR = 2.2


@dataclass(frozen=True)
class Obj:
    url: str          # gs://bucket/ruta (sin #generation)
    size: int
    generation: str


@dataclass
class Part:
    group: str
    idx: int
    obj: Obj

    @property
    def name(self) -> str:
        return Path(self.obj.url).name


@dataclass
class Plan:
    parts: List[Part] = field(default_factory=list)          # partes con JSON: se reparan
    groups_without_json: List[str] = field(default_factory=list)
    json_without_parts: List[str] = field(default_factory=list)
    ignored: List[tuple] = field(default_factory=list)       # (Obj, motivo): no se usa a propósito
    unmatched: List[Obj] = field(default_factory=list)       # no encaja en ningún patrón


class GcloudStorage:
    """Acceso a GCS por `gcloud storage`. Cada método lanza CalledProcessError si falla."""

    def _run(self, *args: str) -> str:
        done = subprocess.run(
            ["gcloud", "storage", *args], check=True, capture_output=True, text=True
        )
        return done.stdout

    @staticmethod
    def _to_obj(entry: dict) -> Obj:
        meta = entry["metadata"]
        return Obj(
            url=entry["url"].split("#", 1)[0],
            size=int(meta["size"]),
            generation=str(meta["generation"]),
        )

    def list_mcaps(self, prefix: str) -> List[Obj]:
        out = self._run("ls", "--json", f"{prefix.rstrip('/')}/**")
        if not out.strip():
            return []
        return [
            self._to_obj(e) for e in json.loads(out)
            if e.get("type") == "cloud_object" and e["url"].split("#", 1)[0].endswith(".mcap")
        ]

    def stat(self, url: str) -> Obj:
        return self._to_obj(json.loads(self._run("ls", "--json", url))[0])

    def download(self, url: str, dest: Path) -> None:
        self._run("cp", url, str(dest))

    def exists(self, url: str) -> bool:
        try:
            self._run("ls", url)
            return True
        except subprocess.CalledProcessError:
            return False

    def upload(self, src: Path, url: str) -> None:
        # --no-clobber: nunca pisa un objeto existente.
        self._run("cp", "--no-clobber", str(src), url)


def metadata_fields(r: dict, topic: str) -> Dict[str, str]:
    """Campos del registro Metadata. Copia de `pulsar_worker._mcap_metadata` más
    `metadata_restored`: el worker no se toca (esto es un trabajo aparte y temporal), y un test
    de esta carpeta comprueba que ambos coinciden. `r` es el task_context.json ya leído."""
    review = r.get("review") or {}
    return {
        "task_name": r["task_name"],
        "task_description": r["task_description"],
        "task_name_es": r["task_name_es"],
        "task_description_es": r["task_description_es"],
        "direction": r["direction"],
        "direction_evidence": r.get("direction_evidence", ""),
        "review_verdict": review.get("verdict", "ok"),
        "review_flags": json.dumps(review.get("flags", []), ensure_ascii=False),
        "video_topic": topic,
        "duration_s": str(r.get("duration_s")),
        "num_frames_sent": str(r.get("num_frames_sent")),
        "model_name": r.get("model_name", ""),
        "prompt_version": r.get("prompt_version") or "",
        "prompt_sha256": r.get("prompt_sha256") or "",
        "context_source": r.get("context_source") or "",
        "context_sha256": r.get("context_sha256") or "",
        "generated_at": r["generated_at"],
        "status": "draft",
        "metadata_restored": "true",
    }


def video_topic(path: Path) -> str:
    """El topic foxglove.CompressedVideo del archivo, o "" si no hay exactamente uno.

    Solo usa el paquete `mcap` (mcap_source.resolve_topic pediría además av y protobuf)."""
    summary = _summary(path)
    if summary is None:
        return ""
    topics = [
        ch.topic for ch in summary.channels.values()
        if (sc := summary.schemas.get(ch.schema_id)) is not None
        and sc.name == COMPRESSED_VIDEO_SCHEMA
    ]
    return topics[0] if len(topics) == 1 else ""


def build_plan(
    objs: List[Obj], results: Dict[str, dict],
    deliverables_groups: tuple = DEFAULT_DELIVERABLES_GROUPS,
) -> Plan:
    """Empareja las partes de GCS con los task_context por nombre de grupo. Función pura.

    Una parte normal es `<grupo>/<grupo>_N.mcap`. Para los grupos de `deliverables_groups` se
    toman solo las de `<grupo>/deliverables/<grupo>_N.mcap` y se ignoran las normales. Lo que no
    encaje en ningún caso (un intermedio en `post/`, un archivo sin `_N`...) queda en `unmatched`:
    nunca se descarta en silencio."""
    plan = Plan()
    seen_groups = set()
    skipped = set()
    for obj in sorted(objs, key=lambda o: o.url):
        path = obj.url.removeprefix("gs://")
        m = PART_RE.search(path)
        d = DELIVERABLES_RE.search(path)
        if m and m.group("group") in deliverables_groups:
            plan.ignored.append((obj, "el grupo se toma solo de deliverables/"))
            continue
        if d and d.group("group") not in deliverables_groups:
            plan.unmatched.append(obj)
            continue
        hit = m or d
        if not hit:
            plan.unmatched.append(obj)
            continue
        group = hit.group("group")
        seen_groups.add(group)
        if group in results:
            plan.parts.append(Part(group, int(hit.group("idx")), obj))
        else:
            skipped.add(group)
    plan.groups_without_json = sorted(skipped)
    plan.json_without_parts = sorted(set(results) - seen_groups)
    return plan


def load_results(json_dir: Path) -> tuple[Dict[str, dict], Dict[str, str]]:
    ok: Dict[str, dict] = {}
    bad: Dict[str, str] = {}
    for p in sorted(json_dir.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            missing = [k for k in REQUIRED_KEYS if not isinstance(d.get(k), str) or not d[k]]
            if missing:
                raise ValueError(f"faltan campos: {missing}")
            ok[p.stem] = d
        except (OSError, ValueError) as err:
            bad[p.stem] = f"{type(err).__name__}: {err}"
    return ok, bad


def _summary(path: Path):
    from mcap.reader import make_reader
    with open(path, "rb") as f:
        return make_reader(f).get_summary()


def _metadata_record(path: Path) -> Optional[Dict[str, str]]:
    from mcap.reader import make_reader
    with open(path, "rb") as f:
        for md in make_reader(f).iter_metadata():
            if md.name == mcap_source.METADATA_NAME:
                return dict(md.metadata)
    return None


def has_record_fast(path: Path) -> Optional[bool]:
    """¿Trae el archivo el registro `perception_describe_task`? Lee solo el final (summary),
    así que por el montaje de gcsfuse no recorre los GB del archivo. Devuelve None si no se
    puede saber sin recorrerlo (sin summary, o no se pudo abrir): quien llama lo trata como
    "no sé" y sigue el camino normal."""
    from mcap.reader import make_reader
    try:
        with open(path, "rb") as f:
            summary = make_reader(f).get_summary()
    except Exception:  # noqa: BLE001
        return None
    if summary is None:
        return None
    if _unindexed_metadata(summary):
        return None  # hay registros Metadata que el índice no ve: no se puede saber sin recorrerlo
    return any(mi.name == mcap_source.METADATA_NAME for mi in summary.metadata_indexes)


def _unindexed_metadata(summary) -> bool:
    """¿Declara el archivo más registros Metadata de los que tiene indexados? La lectura por
    índice no los vería, y una copia con `mcap` los perdería sin avisar."""
    st = summary.statistics
    return st is not None and st.metadata_count > len(summary.metadata_indexes)


def mount_path(mount_root: Path, url: str) -> Path:
    """gs://bucket/a/b.mcap -> <mount_root>/a/b.mcap (el montaje es la raíz del bucket)."""
    return mount_root / url.removeprefix("gs://").split("/", 1)[1]


def verify(original: Path, fixed: Path, fields: Dict[str, str]) -> None:
    """La copia debe tener los mismos mensajes/canales que el original y el registro esperado."""
    a, b = _summary(original), _summary(fixed)
    if a is None or b is None:
        raise RuntimeError("alguno de los archivos no tiene summary")
    if a.statistics.message_count != b.statistics.message_count:
        raise RuntimeError(
            f"mensajes distintos: {a.statistics.message_count} -> {b.statistics.message_count}"
        )
    if sorted(c.topic for c in a.channels.values()) != sorted(c.topic for c in b.channels.values()):
        raise RuntimeError("los canales no coinciden")
    if _metadata_record(fixed) != fields:
        raise RuntimeError("el registro de metadata de la copia no es el esperado")


def dest_url(out_prefix: str, part: Part) -> str:
    return f"{out_prefix.rstrip('/')}/{part.group}/{part.name}"


def restore_part(
    storage, part: Part, result: dict, workdir: Path, out_prefix: str,
) -> str:
    """Repara UNA parte hacia `out_prefix`. Devuelve 'restored', 'exists' (el destino ya estaba)
    o 'has_record' (el original ya traía el registro); lanza ante cualquier problema."""
    dest = dest_url(out_prefix, part)
    if storage.exists(dest):
        return "exists"
    free = shutil.disk_usage(workdir).free
    if free < part.obj.size * DISK_FACTOR:
        raise RuntimeError(
            f"sin espacio en {workdir}: libre {free / 1e9:.1f} GB, "
            f"hacen falta ~{part.obj.size * DISK_FACTOR / 1e9:.1f} GB"
        )
    # Una carpeta por PARTE: las partes de un grupo corren en paralelo y la limpieza de una
    # no debe borrar los archivos de otra.
    d = workdir / "work" / part.group / str(part.idx)
    d.mkdir(parents=True, exist_ok=True)
    src, out = d / part.name, d / f"fixed_{part.name}"
    try:
        storage.download(part.obj.url, src)

        topic = video_topic(src)  # "" si no hay exactamente un canal de video
        fields = metadata_fields(result, topic)
        if _unindexed_metadata(_summary(src)):
            raise RuntimeError(
                "el archivo tiene registros Metadata sin índice: una copia los perdería. "
                "Revisar a mano."
            )
        # Cualquier registro existente se respeta: puede ser de una corrida posterior y mejor
        # que el JSON de aquí. El original no se toca y no se hace copia.
        if _metadata_record(src) is not None:
            return "has_record"

        mcap_source.write_with_metadata_isolated(src, out, fields)
        verify(src, out, fields)
        storage.upload(out, dest)
        after = storage.stat(dest)
        if after.size != out.stat().st_size:
            raise RuntimeError(f"tamaño remoto {after.size} != local {out.stat().st_size}")
        return "restored"
    finally:
        shutil.rmtree(d, ignore_errors=True)
        try:
            d.parent.rmdir()  # la carpeta del grupo, si ya no quedan partes en curso
        except OSError:
            pass


def _read_done(path: Path) -> set:
    if not path.is_file():
        return set()
    return {json.loads(l)["url"] for l in path.read_text().splitlines() if l.strip()}


def main(argv: Optional[List[str]] = None, storage=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json-dir", required=True, help="Carpeta con <grupo>.json (task_context).")
    ap.add_argument("--gcs-prefix", required=True, help="p. ej. gs://nurvai-mind/entrada")
    ap.add_argument("--workdir", required=True, help="Disco local para descargas y reporte.")
    ap.add_argument("--out-prefix", default="gs://nurvai-mind/tmp/recovery/fixed",
                    help="Dónde escribir las copias reparadas (default: %(default)s).")
    ap.add_argument("--deliverables-groups", nargs="*", default=list(DEFAULT_DELIVERABLES_GROUPS),
                    help="Grupos que se toman solo de <grupo>/deliverables/ (default: %(default)s).")
    ap.add_argument("--mount-root", default=None,
                    help="Raíz del bucket montado con gcsfuse (p. ej. ~/nurvai-mind). Con él se mira "
                         "primero el final de cada original y los que ya traen el registro se omiten "
                         "SIN descargarlos.")
    ap.add_argument("--apply", action="store_true", help="Ejecutar. Sin esto solo imprime el plan.")
    ap.add_argument("--only", nargs="*", default=None, help="Limitar a estos grupos.")
    ap.add_argument("--limit", type=int, default=None, help="Procesar como mucho N partes.")
    ap.add_argument("--jobs", type=int, default=2, help="Partes en paralelo (default 2).")
    args = ap.parse_args(argv)

    a, b = args.gcs_prefix.rstrip("/") + "/", args.out_prefix.rstrip("/") + "/"
    if a.startswith(b) or b.startswith(a):
        ap.error("--out-prefix no puede estar dentro de --gcs-prefix (ni al revés): "
                 "los originales no se reemplazan.")

    storage = storage or GcloudStorage()
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    results, bad = load_results(Path(args.json_dir))
    objs = storage.list_mcaps(args.gcs_prefix)
    plan = build_plan(objs, results, tuple(args.deliverables_groups))
    parts = plan.parts
    if args.only is not None:
        parts = [p for p in parts if p.group in set(args.only)]
    done = _read_done(workdir / "done.jsonl")
    todo = [p for p in parts if p.obj.url not in done]
    if args.limit is not None:
        todo = todo[: args.limit]

    # Prefiltro por el montaje: los que ya traen el registro no se descargan ni se cuentan.
    has_record: List[Part] = []
    if args.mount_root:
        root = Path(args.mount_root).expanduser()
        with ThreadPoolExecutor(max_workers=8) as ex:
            flags = list(ex.map(lambda p: has_record_fast(mount_path(root, p.obj.url)), todo))
        has_record = [p for p, f in zip(todo, flags) if f is True]
        todo = [p for p, f in zip(todo, flags) if f is not True]
    gb = sum(p.obj.size for p in todo) / 1e9
    print(f"JSON válidos: {len(results)} (ilegibles: {len(bad)})")
    print(f"partes .mcap listadas: {len(objs)}")
    if args.mount_root:
        print(f"ya traen el registro (se dejan sin tocar): {len(has_record)} partes, "
              f"{sum(p.obj.size for p in has_record) / 1e9:.1f} GB")
    print(f"destino de las copias: {args.out_prefix}")
    print(f"a reparar: {len(todo)} partes, {gb:.1f} GB "
          f"(ya hechas antes: {len(parts) - len([p for p in parts if p.obj.url not in done])})")
    print(f"grupos en GCS sin JSON (no se pueden reparar): {len(plan.groups_without_json)}")
    print(f"JSON sin ninguna parte en GCS: {len(plan.json_without_parts)}")
    print(f"ignoradas a propósito: {len(plan.ignored)}   sin patrón (no se tocan): {len(plan.unmatched)}")
    for o, why in plan.ignored:
        print(f"  ignorada  {o.size / 1e9:6.2f} GB  {o.url}  ({why})")
    for o in plan.unmatched:
        print(f"  sin patrón {o.size / 1e9:6.2f} GB  {o.url}")
    for g, why in bad.items():
        print(f"  JSON ilegible {g}: {why}", file=sys.stderr)
    if not args.apply:
        print("\nDRY-RUN: no se cambió nada. Usa --apply para ejecutar.")
        return 0

    for p in has_record:
        with open(workdir / "report.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"url": p.obj.url, "status": "has_record", "error": None,
                                "s": 0, "bytes": p.obj.size}) + "\n")
    lock = threading.Lock()
    failures = 0
    counts: Dict[str, int] = {}

    def _one(part: Part):
        t = time.time()
        try:
            status = restore_part(storage, part, results[part.group], workdir, args.out_prefix)
            err = None
        except Exception as e:  # noqa: BLE001
            status, err = "failed", f"{type(e).__name__}: {e}"
        row = {"url": part.obj.url, "status": status, "error": err,
               "s": round(time.time() - t, 1), "bytes": part.obj.size}
        with lock:
            counts[status] = counts.get(status, 0) + 1
            with open(workdir / "report.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            if status in ("restored", "has_record", "exists"):
                with open(workdir / "done.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({"url": part.obj.url}) + "\n")
            print(f"[{sum(counts.values())}/{len(todo)}] {status:11s} {part.name}"
                  + (f"  {err}" if err else ""), flush=True)
        return status

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        for fut in as_completed([ex.submit(_one, p) for p in todo]):
            if fut.result() == "failed":
                failures += 1
    if has_record:
        counts["has_record_prefiltro"] = len(has_record)
    print(f"\nresumen: {counts}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
