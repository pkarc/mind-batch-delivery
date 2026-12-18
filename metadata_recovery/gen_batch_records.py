#!/usr/bin/env python3
"""Genera batch_records.json: los registros de calibración `batch` que son iguales para todos los
grupos. Importa `convert.py` (solo lectura) del repo format-ingest-trinet-mcap-singlecam, así que
se corre con el venv de ESE repo:

    <repo>/.venv/bin/python gen_batch_records.py --repo <repo> --out batch_records.json

No hace falta correrlo en la VM: batch_records.json se copia junto al script.
`device` y `calibration_selection.recording_device_id` dependen del grupo y no van aquí.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path(__file__).with_name("batch_records.json"))
    a = ap.parse_args()
    sys.path.insert(0, str(a.repo))
    import convert  # noqa: E402

    path = a.repo / "calibration" / convert.BATCH_CALIBRATION_NAME
    calib = convert.load_calibration(path)
    v = convert.check_distortion_validity(calib["intrinsics"])
    out = {
        "source": {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
        "records": {
            "calibration_json": {"content": json.dumps(calib, indent=2)},
            "intrinsics_validity": {
                "ok": str(v["ok"]).lower(),
                "valid_radius_px": f"{v['valid_radius_px']:.1f}",
                "required_radius_px": f"{v['required_radius_px']:.1f}",
                "distortion_refit": "false",
            },
        },
        "selection_file": path.name,
    }
    a.out.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{a.out}: sha256 {out['source']['sha256']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
