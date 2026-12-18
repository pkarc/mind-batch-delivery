#!/usr/bin/env python3
"""Sondeo SOLO LECTURA de los .mcap de un sitio nuevo: device, calibración, duración y descripción de la tarea. No escribe en GCS.

    python probe_sitio.py --clips pech_octubre_clips.json --mount-root ~/nurvai-mind --out probe_sitio.json
"""
import argparse, collections, json, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import export_clips as E


class MountStore:
    def __init__(self, root: Path): self.root = root
    def p(self, url): return self.root / url.removeprefix("gs://").split("/", 1)[1]
    def size(self, url): return self.p(url).stat().st_size
    def read_range(self, url, s, e):
        with open(self.p(url), "rb") as f:
            f.seek(s); return f.read(e - s + 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", type=Path, required=True)
    ap.add_argument("--mount-root", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("probe_sitio.json"))
    a = ap.parse_args()
    clips = json.loads(a.clips.read_text()); st = MountStore(a.mount_root.expanduser())

    def one(c):
        try:
            p = E.probe(st, c["url"]); rec = p["records"]
            cal = json.loads(rec["calibration_json"]["content"]); cm = E.calibration_mode(rec, cal)
            sel = rec.get("calibration_selection", {}); d = rec.get("perception_describe_task") or {}
            return dict(stem=c["stem"], group=c["group"], device=(rec.get("device") or {}).get("device_id", ""), mode=sel.get("mode"),
                        calfile=sel.get("file"), scope=cm["scope"], status=cm["status"], dur=p["duration"], fps=p["fps"], res=p["resolution"],
                        task_name=d.get("task_name"), task_description=d.get("task_description"), desc_status=d.get("status"),
                        handtrack_sid=(rec.get("handtrack_segment") or {}).get("session_id"), records=sorted(rec), err=None)
        except Exception as e:
            return dict(stem=c["stem"], group=c["group"], err=f"{type(e).__name__}: {e}"[:200])

    with ThreadPoolExecutor(4) as ex:
        R = list(ex.map(one, clips))
    a.out.write_text(json.dumps(R, indent=1, ensure_ascii=False))
    ok = [r for r in R if not r["err"]]; C = collections.Counter
    print("sondeados", len(R), "ok", len(ok), "errores", len(R) - len(ok))
    for r in [r for r in R if r["err"]][:10]: print(" ERR", r["stem"], r["err"])
    print("device (8 hex):", C(r["device"][:8] for r in ok)); print("modo/archivo:", C((r["mode"], r["calfile"]) for r in ok))
    print("scope/status:", C((r["scope"], r["status"]) for r in ok)); print("task_name:", C(r["task_name"] for r in ok).most_common(8))
    print("horas de video: %.3f" % (sum(r["dur"] for r in ok) / 3600), "| fps", min(r["fps"] for r in ok), max(r["fps"] for r in ok), "| res", C(tuple(r["res"]) for r in ok))


if __name__ == "__main__":
    main()
