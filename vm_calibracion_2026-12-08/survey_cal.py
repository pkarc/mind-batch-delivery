#!/usr/bin/env python3
"""Sondeo SOLO LECTURA de los .mcap de un batch: calibración, device, fps, duración, session_id. No escribe en GCS.

    python survey_cal.py --clips batch_2026-12-08_clips.json --mount-root ~/nurvai-mind --out survey_cal.json
Sin --mount-root lee por rangos con `gcloud storage cat -r` (no se necesita en la VM si el bucket está montado).
Necesita `mcap` y `ffprobe` (los dos están en la VM).
"""
import argparse, collections, json, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import export_clips as E


class MountStore:
    """Lee por rangos desde el bucket montado (gcsfuse). Solo size/read_range."""
    def __init__(self, root: Path): self.root = root
    def p(self, url): return self.root / url.removeprefix("gs://").split("/", 1)[1]
    def size(self, url): return self.p(url).stat().st_size
    def read_range(self, url, s, e):
        with open(self.p(url), "rb") as f:
            f.seek(s); return f.read(e - s + 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", type=Path, required=True)
    ap.add_argument("--mount-root", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=Path("survey_cal.json"))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0, help="solo los primeros N (prueba)")
    a = ap.parse_args()
    clips = json.loads(a.clips.read_text())
    if a.limit: clips = clips[:a.limit]
    st = MountStore(a.mount_root.expanduser()) if a.mount_root else E.Gcloud()

    def one(c):
        try:
            p = E.probe(st, c["url"]); rec = p["records"]
            cal = json.loads(rec["calibration_json"]["content"])
            cm = E.calibration_mode(rec, cal); name = E.parse_clip_name(c["stem"])
            sel = rec.get("calibration_selection", {}); dev = (rec.get("device") or {}).get("device_id", "")
            hs = rec.get("handtrack_segment", {})
            return dict(stem=c["stem"], group=c["group"], mode=sel.get("mode"), prov=sel.get("provisional"), scope=cm["scope"],
                        status=cm["status"], file=sel.get("file"), match=(rec.get("sync") or {}).get("timeshift_match"),
                        dev8=dev[:8], fps=p["fps"], dur=p["duration"], res=p["resolution"],
                        sid_ok=hs.get("session_id") == name["session_id"], seg=hs.get("segment_index"), split="split_info" in rec,
                        desc=(rec.get("perception_describe_task") or {}).get("status"), records=sorted(rec), err=None)
        except Exception as e:
            return dict(stem=c["stem"], group=c.get("group"), err=f"{type(e).__name__}: {e}"[:200])

    with ThreadPoolExecutor(a.jobs) as ex:
        R = list(ex.map(one, clips))
    a.out.write_text(json.dumps(R, indent=1))
    ok = [r for r in R if not r["err"]]
    C = collections.Counter
    print("sondeados", len(R), "ok", len(ok), "errores", len(R) - len(ok))
    for r in [r for r in R if r["err"]][:10]: print(" ERR", r["stem"], r["err"])
    print("mode/prov:", C((r["mode"], r["prov"]) for r in ok)); print("scope/status:", C((r["scope"], r["status"]) for r in ok))
    print("archivo calibración:", C(r["file"] for r in ok)); print("timeshift_match:", C(r["match"] for r in ok))
    print("device:", C(r["dev8"] for r in ok)); print("resolución:", C(tuple(r["res"]) for r in ok))
    if ok: print("fps min/max:", min(r["fps"] for r in ok), max(r["fps"] for r in ok))
    print("session_id==handtrack:", C(r["sid_ok"] for r in ok), "| con split_info:", C(r["split"] for r in ok),
          "| describe status:", C(r["desc"] for r in ok))
    print("horas de video: %.2f" % (sum(r["dur"] for r in ok) / 3600))


if __name__ == "__main__":
    main()
