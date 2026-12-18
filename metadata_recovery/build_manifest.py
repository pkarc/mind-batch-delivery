#!/usr/bin/env python3
"""Arma un manifiesto de Metadata por grupo. SOLO LEE (GCS, MinIO); escribe en una carpeta local.

    build_manifest.py --json-dir ./task_contexts --out-dir ./manifest [--only GRUPO ...]

Por cada parte de gs://nurvai-mind/entrada/** busca su entregable en MinIO
(`trinet/AAAA/MM/DD/<hex8>/<grupo>/_pulsar_out/deliverables/<grupo>_N.mcap`), lee sus registros por
la cola (mc cat --tail) y aplica las reglas de manifest_logic. Escribe `<out-dir>/<grupo>.json` y
`<out-dir>/_report.json` (cuántas partes caen en cada caso). Reglas en manifest_logic.py.
"""
import argparse
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import manifest_logic as ml  # noqa: E402
import minio_tail  # noqa: E402
import restore_mcap_metadata as rmm  # noqa: E402

GROUP_DATE = re.compile(r"^(\d{4})(\d{2})(\d{2})_\d{6}_[0-9a-f]{8}$")
IMU_V3_FMT, IMU_V2_FMT = "<8sIIHHQQI24s", "<8sIIHHQQ28s"


def mc_ls_day(mc_root: str, y: str, m: str, d: str) -> list:
    out = subprocess.run(["mc", "ls", "-r", "--json", f"{mc_root}/{y}/{m}/{d}"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        if "does not exist" in out.stderr or "Object does not exist" in out.stdout:
            return []
        raise RuntimeError(f"mc ls {y}/{m}/{d} falló: {out.stderr.strip() or out.stdout[:200]}")
    return [json.loads(l) for l in out.stdout.splitlines() if l.strip()]


def index_day(entries: list, day_prefix: str) -> tuple:
    """-> ({grupo: {idx: (key, size)}}, {grupo: key del .imu})"""
    deliv, imu = defaultdict(dict), {}
    pat = re.compile(r"^[0-9a-f]{8}/(?P<g>[^/]+)/_pulsar_out/deliverables/(?P=g)_(?P<i>\d+)\.mcap$")
    ipat = re.compile(r"^[0-9a-f]{8}/(?P<g>[^/]+)/(?P=g)\.imu$")
    for e in entries:
        key = e.get("key", "")
        if m := pat.match(key):
            deliv[m["g"]][int(m["i"])] = (f"{day_prefix}/{key}", int(e["size"]))
        elif m := ipat.match(key):
            imu[m["g"]] = f"{day_prefix}/{key}"
    return deliv, imu


def imu_device_id(path: str) -> str:
    """device_id (hex) de la cabecera del .imu: lee solo 64 bytes. "" si es todo ceros."""
    import struct
    p = subprocess.Popen(["mc", "cat", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        head = p.stdout.read(64)
    finally:
        p.kill()
        p.wait()
    if len(head) < 64:
        raise ValueError(f"cabecera .imu corta ({len(head)} bytes)")
    version = struct.unpack_from("<I", head, 8)[0]
    f = struct.unpack(IMU_V3_FMT if version >= 3 else IMU_V2_FMT, head)
    if f[0].rstrip(b"\0") != b"TRIMU001":
        raise ValueError("no es un .imu de Trinet")
    rid = f[8][:16]
    return rid.hex() if any(rid) else ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json-dir", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--gcs-prefix", default="gs://nurvai-mind/entrada")
    ap.add_argument("--mc-root", default="minio-a/trinet")
    ap.add_argument("--batch-records", type=Path, default=Path(__file__).with_name("batch_records.json"))
    ap.add_argument("--only", nargs="*", default=None, help="solo estos grupos")
    ap.add_argument("--jobs", type=int, default=8)
    a = ap.parse_args(argv)

    batch = json.loads(a.batch_records.read_text())
    results, bad = rmm.load_results(a.json_dir)
    if not results:
        print(f"ERROR: ningún task_context.json válido en {a.json_dir}", file=sys.stderr)
        return 2

    objs = rmm.GcloudStorage().list_mcaps(a.gcs_prefix)
    if not objs:
        print("ERROR: la lista de entrada/ salió vacía (¿sesión de gcloud caducada?)", file=sys.stderr)
        return 2
    groups, unmatched = defaultdict(set), []
    for o in objs:
        path = o.url.removeprefix("gs://")
        hit = rmm.PART_RE.search(path) or rmm.DELIVERABLES_RE.search(path)
        if hit and GROUP_DATE.match(hit["group"]):
            groups[hit["group"]].add(int(hit["idx"]))
        else:
            unmatched.append(o.url)
    if a.only is not None:
        groups = {g: p for g, p in groups.items() if g in set(a.only)}
    print(f"entrada/: {len(objs)} .mcap, {len(groups)} grupos, {len(unmatched)} sin patrón", file=sys.stderr)

    days = sorted({GROUP_DATE.match(g).groups() for g in groups})
    def load_day(d):
        y, m, dd = d
        return d, index_day(mc_ls_day(a.mc_root, y, m, dd), f"{a.mc_root}/{y}/{m}/{dd}")
    with ThreadPoolExecutor(min(a.jobs, 4)) as ex:
        day_idx = dict(ex.map(load_day, days))

    def read_tail(job):
        g, i, path, size = job
        try:
            return (g, i), minio_tail.read_metadata_from_tail(path, size)
        except Exception as e:  # un entregable ilegible no se confunde con "sin metadata"
            return (g, i), e
    jobs, no_deliv = [], []
    for g, parts in groups.items():
        deliv, _ = day_idx[GROUP_DATE.match(g).groups()]
        for i in parts:
            if i in deliv.get(g, {}):
                jobs.append((g, i, *deliv[g][i]))
            else:
                no_deliv.append((g, i))
    with ThreadPoolExecutor(a.jobs) as ex:
        tails = dict(ex.map(read_tail, jobs))

    a.out_dir.mkdir(parents=True, exist_ok=True)
    totals, errors, flags_all = Counter(), {}, Counter()
    for g, parts in sorted(groups.items()):
        deliv_idx, imu = day_idx[GROUP_DATE.match(g).groups()]
        deliverable = {}
        for i in parts:
            t = tails.get((g, i))
            if t is None:
                deliverable[i] = None
            elif isinstance(t, Exception):
                errors[f"{g}_{i}"] = f"{type(t).__name__}: {t}"
                deliverable[i] = None
            else:
                deliverable[i] = t
        need_imu = not any(r and ("device" in r or "calibration_selection" in r) for r in deliverable.values())
        dev = None
        if need_imu and g in imu:
            try:
                dev = imu_device_id(imu[g])
            except Exception as e:
                errors[f"{g}.imu"] = f"{type(e).__name__}: {e}"
        man = ml.resolve_group(g, sorted(parts), deliverable, results.get(g), batch, dev)
        for i in parts:
            totals[man["report"]["categories"][str(i)]] += 1
        for f in man["report"]["flags"]:
            flags_all[re.sub(r"part_\d+_", "part_N_", f)] += 1
        if errors.keys() & {f"{g}_{i}" for i in parts}:
            man["report"]["flags"].append("tail_read_error")
        (a.out_dir / f"{g}.json").write_text(json.dumps(man, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    report = {"groups": len(groups), "parts": sum(len(p) for p in groups.values()),
              "parts_by_category": dict(totals), "flags": dict(flags_all),
              "groups_without_task_context": sorted(g for g in groups if g not in results),
              "bad_task_contexts": bad, "read_errors": errors, "unmatched_in_entrada": unmatched}
    (a.out_dir / "_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "unmatched_in_entrada"}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
