#!/usr/bin/env python3
"""Arma el batch de entrega en el bucket: copia cada .mcap (server-side) y escribe sus archivos.

    export_clips.py --clips batch_2026-11-01_clips.json --metadata batch_metadata.json \\
        --dest gs://nurvai-mind/entrega/batch-2026-11-01 --workdir ./wd                  # DRY-RUN
    export_clips.py ... --only STEM1 STEM2 --apply                                       # unos clips
    export_clips.py ... --apply                                                          # el lote

Derivado de annotai/export_batch_remote.py (copia de solo lectura de `organize`), con estos cambios:
  - la lista de clips trae la URL exacta de cada .mcap (fixed-full/) y de dónde sale su anotación;
  - device_id y calibración salen de los registros Metadata del PROPIO .mcap (`device`, `calibration_json`),
    no de un archivo aparte; sin dummies: si falta algo, ese clip falla;
  - session_id = nombre del clip sin el `_N` / `-idN` (fecha_hora_id); el `device_id` del sidecar y del nombre del
    archivo de calibración son los 8 primeros hex (como en batch-2026-10-28-tb);
  - calibración POR CLIP según su registro `calibration_selection.mode`: `batch` -> intrinsics_scope="batch",
    camera_imu_time_offset_status="provisional" y flag `batch_calibration` en el manifest; `device` ->
    "device" y "measured" (si `sync.timeshift_match` == "device"; si no, "provisional"), sin flag;
  - sha256 en el manifest (se lee el .mcap entero) y MD5 origen == destino tras copiar;
  - nunca sobrescribe; errores por clip no tumban el lote; reanudable (`results.jsonl` en el workdir);
  - sin `mcap-protobuf-support`: el timestamp del video se lee del protobuf a mano.
Por clip lee por rangos (unos MB) el summary, los Metadata y el primer/último frame de video.
Sin --apply no escribe nada en GCS (ni calcula sha256).
"""
import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from mcap.reader import make_reader

VIDEO_TOPIC = "/camera/image/compressed"
BLOCK = 4 << 20
CLIP_NAME_RE = re.compile(r"^(?P<date>\d{8})_(?P<time>\d{6})_(?P<session>[0-9A-Za-z]+)(?:_|-id)(?P<segment>\d+)$")
REQUIRED = ("device_model", "mount", "stabilization", "worker_id", "site_id", "setting", "site_description",
            "gloves", "task_domain", "task_category")
DEFAULT_FLAG = "batch_calibration"


class ClipError(Exception):
    pass


# --------------------------------------------------------------------------- almacenamiento
class Gcloud:
    def _run(self, *args, binary=False, check=True):
        p = subprocess.run(["gcloud", "storage", *args], capture_output=True)
        if check and p.returncode != 0:
            raise ClipError(f"gcloud storage {' '.join(args[:2])}: {p.stderr.decode(errors='replace').strip()[-300:]}")
        return p if check is None else (p.stdout if binary else p.stdout.decode())

    def size(self, url): return int(self._run("objects", "describe", url, "--format=value(size)").strip())
    def md5(self, url): return self._run("objects", "describe", url, "--format=value(md5_hash)").strip()
    def cat(self, url): return self._run("cat", url)
    def read_range(self, url, start, end): return self._run("cat", "-r", f"{start}-{end}", url, binary=True)

    def exists(self, url):
        return subprocess.run(["gcloud", "storage", "ls", url], capture_output=True).returncode == 0

    def cp(self, src, dst):  # nunca pisa
        self._run("cp", "--no-clobber", src, dst)

    def cp_overwrite(self, src, dst):  # solo para el manifest del propio batch
        self._run("cp", src, dst)

    def stream(self, url) -> Iterator[bytes]:
        p = subprocess.Popen(["gcloud", "storage", "cat", url], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while chunk := p.stdout.read(8 << 20):
            yield chunk
        if p.wait() != 0:
            raise ClipError(f"gcloud storage cat {url}: {p.stderr.read().decode(errors='replace')[-300:]}")


class RangeFile(io.RawIOBase):
    """Solo lectura sobre un objeto remoto, con cache de bloques de 4 MB."""

    def __init__(self, store, url):
        self.store, self.url, self.size, self.pos, self.cache = store, url, store.size(url), 0, {}

    def close(self): pass          # mcap cierra el stream tras leer el footer; se reusa
    @property
    def closed(self): return False
    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        self.pos = {io.SEEK_SET: offset, io.SEEK_CUR: self.pos + offset, io.SEEK_END: self.size + offset}[whence]
        return self.pos

    def read(self, size=-1):
        end = self.size if size is None or size < 0 else min(self.pos + size, self.size)
        out = []
        while self.pos < end:
            i, off = divmod(self.pos, BLOCK)
            if i not in self.cache:
                s = i * BLOCK
                self.cache[i] = self.store.read_range(self.url, s, min(s + BLOCK, self.size) - 1)
            chunk = self.cache[i][off:off + (end - self.pos)]
            if not chunk:
                break
            out.append(chunk)
            self.pos += len(chunk)
        return b"".join(out)

    def readinto(self, b):
        d = self.read(len(b)); b[:len(d)] = d
        return len(d)


# --------------------------------------------------------------------------- protobuf mínimo
def _varint(b: bytes, i: int):
    n = shift = 0
    while True:
        c = b[i]; i += 1
        n |= (c & 0x7F) << shift
        if not c & 0x80:
            return n, i
        shift += 7


def _fields(b: bytes) -> Dict[int, list]:
    out, i = {}, 0
    while i < len(b):
        key, i = _varint(b, i)
        num, wt = key >> 3, key & 7
        if wt == 0: v, i = _varint(b, i)
        elif wt == 2:
            n, i = _varint(b, i); v = b[i:i + n]; i += n
        elif wt == 1: v = b[i:i + 8]; i += 8
        elif wt == 5: v = b[i:i + 4]; i += 4
        else: raise ClipError(f"protobuf: wire type {wt} no soportado")
        out.setdefault(num, []).append(v)
    return out


def parse_compressed_video(data: bytes) -> dict:
    """foxglove.CompressedVideo: timestamp=1 {seconds=1, nanos=2}, frame_id=2, data=3, format=4."""
    f = _fields(data)
    ts = _fields(f[1][0]) if 1 in f else {}
    return {"ts": ts.get(1, [0])[0] + ts.get(2, [0])[0] / 1e9,
            "data": f.get(3, [b""])[0], "format": f.get(4, [b""])[0].decode() or "h264"}


def frame_resolution(frame: dict) -> List[int]:
    with tempfile.NamedTemporaryFile(suffix=f".{frame['format']}") as tmp:
        tmp.write(frame["data"]); tmp.flush()
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height", "-of", "json", tmp.name], capture_output=True, text=True)
    try:
        st = json.loads(out.stdout)["streams"][0]
        return [int(st["width"]), int(st["height"])]
    except (KeyError, IndexError, ValueError):
        raise ClipError(f"ffprobe no leyó la resolución: {out.stderr.strip()[:200]}")


# --------------------------------------------------------------------------- piezas
def parse_clip_name(stem: str) -> dict:
    m = CLIP_NAME_RE.match(stem)
    if not m:
        raise ClipError(f"el nombre {stem!r} no cumple YYYYMMDD_HHMMSS_<id>_<N> o -id<N>")
    d = m["date"]
    from datetime import date
    try:
        date(int(d[:4]), int(d[4:6]), int(d[6:8]))
    except ValueError:
        raise ClipError(f"fecha inválida en el nombre {stem!r}")
    return {"capture_date": f"{d[:4]}-{d[4:6]}-{d[6:8]}", "session_id": stem[:m.start("segment")].removesuffix("-id").removesuffix("_")}


def resolve_metadata(stem: str, meta: dict) -> dict:
    m = {**meta.get("defaults", {}), **meta.get("clips", {}).get(stem, {})}
    missing = [k for k in REQUIRED if m.get(k) is None]
    if missing:
        raise ClipError(f"faltan en el metadata del batch: {missing}")
    if m["setting"] not in ("in_situ", "staged"):
        raise ClipError(f"setting inválido: {m['setting']!r}")
    if not isinstance(m["gloves"], bool):
        raise ClipError(f"gloves debe ser true/false: {m['gloves']!r}")
    m.setdefault("flags", [])
    return m


def calibration_mode(rec: dict, cal: dict) -> dict:
    """scope/status/flag de la calibración de UN clip, según lo que trae su propio .mcap."""
    mode = (rec.get("calibration_selection") or {}).get("mode") or ("batch" if cal.get("calibration_type") == "batch" else "")
    if mode == "batch":
        return {"scope": "batch", "status": "provisional", "batch": True}
    if mode == "device":
        measured = (rec.get("sync") or {}).get("timeshift_match") == "device"
        return {"scope": "device", "status": "measured" if measured else "provisional", "batch": False}
    raise ClipError(f"calibration_selection.mode desconocido o ausente: {mode!r}")


def calibration_json(cal: dict) -> dict:
    """Mismo esquema que build_schema_validation_deliverable._calibration_json (distortionModel fijo)."""
    i = cal["intrinsics"]
    fx, fy, cx, cy = i["fx"], i["fy"], i["cx"], i["cy"]
    return {"timestamp": "1970-01-01T02:44:21.306335041Z", "width": i["image_size"][0], "height": i["image_size"][1],
            "distortionModel": "kannala_brandt", "D": i["distortion"],
            "K": [fx, 0.0, cx, 0.0, fy, cy, 0.0, 0.0, 1.0], "R": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
            "P": [fx, 0.0, cx, 0.0, 0.0, fy, cy, 0.0, 0.0, 0.0, 1.0, 0.0], "frameId": "cam0"}


def probe(store, url: str) -> dict:
    f = RangeFile(store, url)
    reader = make_reader(f)
    summary = reader.get_summary()
    if summary is None or summary.statistics is None:
        raise ClipError("el .mcap no tiene summary/statistics")
    topics = sorted({c.topic for c in summary.channels.values()})
    vids = [i for i, c in summary.channels.items() if c.topic == VIDEO_TOPIC]
    if not vids:
        raise ClipError(f"sin tópico de video {VIDEO_TOPIC}")
    n_frames = summary.statistics.channel_message_counts[vids[0]]
    records = {m.name: dict(m.metadata) for m in reader.iter_metadata()}
    first = parse_compressed_video(next(reader.iter_messages(topics=[VIDEO_TOPIC]))[2].data)
    last = None
    for _s, _c, m in reader.iter_messages(topics=[VIDEO_TOPIC], starting_at=summary.statistics.message_end_time - 3_000_000_000):
        last = parse_compressed_video(m.data)
    if last is None:
        raise ClipError("no se pudo leer el último frame")
    span = last["ts"] - first["ts"]
    fps = (n_frames - 1) / span if span > 0 else 0.0
    return {"records": records, "topics": topics, "fps": round(fps, 3),
            "duration": round(span + (1.0 / fps if fps else 0.0), 2), "resolution": frame_resolution(first)}


def sha256_of(store, url: str, mount_root: Optional[Path]) -> str:
    h = hashlib.sha256()
    if mount_root:
        with open(mount_root / url.removeprefix("gs://").split("/", 1)[1], "rb") as f:
            while chunk := f.read(8 << 20):
                h.update(chunk)
    else:
        for chunk in store.stream(url):
            h.update(chunk)
    return h.hexdigest()


def annotation_url(c: dict, annotated: str) -> str:
    """annotated/<subcarpeta de entrada/>/<stem>_annotations.json (como el watcher)."""
    sub = c["entrada_url"].split("/entrada/", 1)[1].rsplit("/", 1)[0]
    return f"{annotated.rstrip('/')}/{sub}/{c['stem']}_annotations.json"


def process_clip(store, c: dict, meta: dict, args, work: Path, apply: bool) -> dict:
    stem, url = c["stem"], c["url"]
    name = parse_clip_name(stem)
    m = resolve_metadata(stem, meta)
    ann = json.loads(store.cat(annotation_url(c, args.annotated)))
    p = probe(store, url)
    rec = p["records"]
    cal_rec = rec.get("calibration_json")
    if not cal_rec or "content" not in cal_rec:
        raise ClipError("el .mcap no trae el registro calibration_json")
    cal = json.loads(cal_rec["content"])
    device_full = (rec.get("device") or {}).get("device_id") or (rec.get("calibration_selection") or {}).get("recording_device_id")
    if not device_full:
        raise ClipError("el .mcap no trae device_id (registro device / calibration_selection)")
    device_id = device_full[:8]
    cm = calibration_mode(rec, cal)
    for rname in ("split_info", "handtrack_segment"):   # el de los .mcap nuevos es handtrack_segment
        sid = (rec.get(rname) or {}).get("session_id")
        if sid and sid != name["session_id"]:
            raise ClipError(f"{rname}.session_id {sid!r} != {name['session_id']!r} (nombre sin el sufijo de parte)")
    cal_name = f"{device_id}_cal_{name['capture_date']}.json"
    sidecar = {
        "clip_id": stem, "device_model": m["device_model"], "device_id": device_id, "resolution": p["resolution"],
        **({"native_resolution": m["native_resolution"]} if m.get("native_resolution") else {}),
        "mount": m["mount"], "stabilization": m["stabilization"],
        "sensors": ["rgb"] + (["imu"] if any(t.startswith("/imu/") for t in p["topics"]) else []),
        "worker_id": m["worker_id"], "site_id": m["site_id"], "capture_date": name["capture_date"],
        "setting": m["setting"], "site_description": m["site_description"], "gloves": m["gloves"],
        "session_id": name["session_id"], "fps": p["fps"], "intrinsics_ref": cal_name, "intrinsics_scope": cm["scope"],
        "camera_imu_time_offset_s": cal["extrinsics"]["timeshift_cam_imu_sec"],
        "camera_imu_time_offset_status": cm["status"],
    }
    ann.setdefault("metadata", {})["clip_id"] = stem
    files = {f"{stem}_metadata.json": sidecar, f"{stem}_annotations.json": ann,
             cal_name: calibration_json(cal), f"{stem}_calibration_full.json": cal}
    row = {"clip_id": stem, "filename": f"{stem}.mcap", "duration_sec": p["duration"], "sha256": None,
           "task_domain": m["task_domain"], "task_category": m["task_category"], "worker_id": m["worker_id"],
           "site_id": m["site_id"], "capture_date": name["capture_date"], "setting": m["setting"],
           "session_id": name["session_id"], "flags": list(m["flags"]) + ([args.flag] if cm["batch"] else [])}
    if not apply:
        return row
    d = work / "files" / stem
    d.mkdir(parents=True, exist_ok=True)
    for fn, doc in files.items():
        (d / fn).write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    dest = f"{args.dest.rstrip('/')}/{stem}"
    store.cp(url, f"{dest}/{stem}.mcap")
    if store.md5(url) != store.md5(f"{dest}/{stem}.mcap"):
        raise ClipError("MD5 del destino != MD5 del origen")
    for fn in files:
        store.cp(str(d / fn), f"{dest}/{fn}")
    row["sha256"] = sha256_of(store, url, args.mount_root)
    return row


def summarize(rows: Dict[str, dict], clips: List[dict], dest: str) -> dict:
    """Totales del batch PARA USO INTERNO (no se sube al destino): horas de video, tamaño, desgloses."""
    from collections import defaultdict
    size = {c["stem"]: c["size"] for c in clips}
    by = {k: defaultdict(lambda: {"clips": 0, "horas": 0.0}) for k in ("worker_id", "capture_date", "site_id")}
    for r in rows.values():
        for k, d in by.items():
            d[r[k]]["clips"] += 1
            d[r[k]]["horas"] += r["duration_sec"] / 3600
    total = sum(r["duration_sec"] for r in rows.values())
    return {"dest": dest, "generado_utc": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(timespec="seconds"),
            "clips": len(rows), "grupos": len({r["session_id"] for r in rows.values()}),
            "total_duration_sec": round(total, 2), "total_horas": round(total / 3600, 3),
            "total_gb": round(sum(size.get(k, 0) for k in rows) / 1e9, 1),
            "con_sha256": sum(1 for r in rows.values() if r["sha256"]),
            "duracion_clip_sec": {"min": min((r["duration_sec"] for r in rows.values()), default=0),
                                  "max": max((r["duration_sec"] for r in rows.values()), default=0)},
            "nota": "duración = último - primer timestamp del video + 1 frame (misma fórmula que el manifest)",
            **{f"por_{k}": {a: {"clips": v["clips"], "horas": round(v["horas"], 3)} for a, v in sorted(d.items())}
               for k, d in by.items()}}


def read_results(path: Path) -> Dict[str, dict]:
    out = {}
    if path.is_file():
        for l in path.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l); out[r["clip_id"]] = r
    return out


def main(argv=None, store=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clips", type=Path, required=True)
    ap.add_argument("--metadata", type=Path, required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument("--workdir", type=Path, required=True)
    ap.add_argument("--annotated", default="gs://nurvai-mind/annotated")
    ap.add_argument("--flag", default=DEFAULT_FLAG)
    ap.add_argument("--only", nargs="*", default=None, help="stems")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--mount-root", type=Path, default=None, help="bucket montado (gcsfuse): sha256 leyendo de ahí")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    store = store or Gcloud()
    args.workdir.mkdir(parents=True, exist_ok=True)

    clips = json.loads(args.clips.read_text(encoding="utf-8"))
    meta = json.loads(args.metadata.read_text(encoding="utf-8"))
    stems = [c["stem"] for c in clips]
    if len(stems) != len(set(stems)):
        print("ERROR: stems repetidos en la lista de clips (se pisarían en el manifest)", file=sys.stderr)
        return 2
    if args.only is not None:
        clips = [c for c in clips if c["stem"] in set(args.only)]
    results_path = args.workdir / "results.jsonl"
    done = read_results(results_path)
    if args.apply and not done and store.exists(args.dest.rstrip("/") + "/"):
        print(f"ERROR: {args.dest} ya existe y no hay results.jsonl en {args.workdir}: no se escribe sobre un batch "
              "existente (borra el destino de prueba o usa el workdir de la corrida original)", file=sys.stderr)
        return 2
    todo = [c for c in clips if c["stem"] not in done]
    print(f"clips: {len(clips)}  ya hechos: {len(clips) - len(todo)}  a procesar: {len(todo)} "
          f"({sum(c['size'] for c in todo) / 1e9:.1f} GB)   destino: {args.dest}")

    lock, failures, rows = threading.Lock(), {}, dict(done)

    def one(c):
        try:
            row = process_clip(store, c, meta, args, args.workdir, args.apply)
            err = None
        except Exception as e:  # noqa: BLE001
            row, err = None, f"{type(e).__name__}: {e}"
        with lock:
            if err:
                failures[c["stem"]] = err
                print(f"[{c['stem']}] FALLÓ: {err}", flush=True)
            else:
                rows[c["stem"]] = row
                if args.apply:
                    with open(results_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
                print(f"[{len(rows) - len(done)}/{len(todo)}] {'ok' if args.apply else 'verificado'} {c['stem']}  "
                      f"{row['duration_sec']}s", flush=True)

    with ThreadPoolExecutor(max(1, args.jobs)) as ex:
        list(as_completed([ex.submit(one, c) for c in todo]))

    if args.apply and rows:
        manifest = args.workdir / "manifest.jsonl"
        manifest.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for _, r in sorted(rows.items())), encoding="utf-8")
        # el manifest es de nuestro batch: se regenera completo en cada corrida (puede ya existir)
        store.cp_overwrite(str(manifest), f"{args.dest.rstrip('/')}/manifest.jsonl")
    summary = summarize(rows, clips, args.dest)
    if args.apply and rows:
        (args.workdir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    ok_now = len(rows) - len(done)
    print(f"\n{ok_now}/{len(todo)} clips {'escritos' if args.apply else 'verificados (DRY-RUN: no se escribió nada)'} en esta corrida"
          f" (acumulado del batch: {len(rows)}/{len(stems)})"
          f" | acumulado: {summary['total_horas']} h de video ({summary['total_duration_sec']} s), {summary['total_gb']} GB"
          + (f" | resumen interno: {args.workdir / 'summary.json'}" if args.apply and rows else ""))
    for s, why in sorted(failures.items()):
        print(f"  - {s}: {why}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
