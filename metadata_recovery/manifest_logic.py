"""Qué registros Metadata lleva cada parte. Lógica pura (sin red); la entrada la arma build_manifest.py.

Reglas (acordadas con el usuario):
- calibration_json / intrinsics_validity: SIEMPRE los de la calibración `batch` (batch_records.json),
  aunque el entregable traiga otra.
- calibration_selection: mode=batch; `provisional` = "false" solo si el entregable ya decía
  mode=batch con el mismo archivo; en cualquier otro caso "true" (la calibración es una suposición).
- device: el del entregable; si no, recording_device_id de su calibration_selection; si no, el del
  .imu; si no, "".
- perception_describe_task: el del entregable gana; si no hay, el del task_context.json (con
  video_topic vacío: se rellena al aplicar, con el canal de video del propio archivo).
- split_info: SOLO si el entregable lo trae (no se reconstruye: faltan offsets y archivo origen).
- Un registro que el entregable traiga y no esté arriba se copia tal cual.
"""
from typing import Dict, List, Optional

SELECTION = "calibration_selection"
KNOWN = ("calibration_json", SELECTION, "device", "intrinsics_validity",
         "perception_describe_task", "split_info")
Records = Dict[str, Dict[str, str]]


def describe_task_fields(r: dict) -> Dict[str, str]:
    """Campos de perception_describe_task desde un task_context.json (video_topic se rellena al aplicar)."""
    import json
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
        "video_topic": "",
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


def classify(rec: Optional[Records]) -> str:
    if rec is None:
        return "no_deliverable"
    have = [k for k in KNOWN if k in rec]
    if not have:
        return "deliverable_empty"
    return "deliverable_full" if len(have) == len(KNOWN) else "deliverable_partial"


def resolve_group(
    group: str,
    parts: List[int],
    deliverable: Dict[int, Optional[Records]],
    task_context: Optional[dict],
    batch: dict,
    imu_device_id: Optional[str],
) -> dict:
    """`deliverable[idx]` = registros leídos del entregable de MinIO ({} si no trae ninguno,
    None si no hay entregable para esa parte)."""
    parts = sorted(parts)
    have = {i: deliverable.get(i) for i in parts}
    found = [i for i in parts if have[i]]          # partes con algún registro en el entregable
    flags: List[str] = []

    def first(name: str):
        for i in found:
            if name in have[i]:
                return have[i][name]
        return None

    shared: Records = {}
    shared["calibration_json"] = {"content": batch["records"]["calibration_json"]["content"]}
    shared["intrinsics_validity"] = dict(batch["records"]["intrinsics_validity"])

    sel = first(SELECTION)
    was_batch = bool(sel) and sel.get("mode") == "batch" and sel.get("file") == batch["selection_file"]
    dev = first("device")
    device_id = (dev or {}).get("device_id")
    if device_id is None:
        device_id = (sel or {}).get("recording_device_id")
    if device_id is None:
        device_id = imu_device_id or ""
    shared["device"] = {"device_id": device_id}
    shared[SELECTION] = {"mode": "batch", "file": batch["selection_file"],
                         "recording_device_id": device_id,
                         "provisional": "false" if was_batch else "true"}
    if first("calibration_json") and first("calibration_json") != shared["calibration_json"] and was_batch:
        flags.append("deliverable_batch_calibration_differs_from_batch_file")

    pdt = first("perception_describe_task")
    if pdt is not None:
        shared["perception_describe_task"] = dict(pdt)
    elif task_context is not None:
        shared["perception_describe_task"] = describe_task_fields(task_context)
    else:
        flags.append("no_perception_describe_task")

    per_part: Dict[str, Records] = {}
    cats: Dict[str, str] = {}
    for i in parts:
        rec = have[i]
        cats[str(i)] = classify(rec)
        extra: Records = {}
        if rec:
            if "split_info" in rec:
                extra["split_info"] = dict(rec["split_info"])
            # distinto al valor compartido → se conserva el de esa parte
            for name in ("perception_describe_task", "device"):
                if name in rec and name in shared and rec[name] != shared[name]:
                    extra[name] = dict(rec[name])
                    flags.append(f"part_{i}_{name}_differs_from_group")
            for name, f in rec.items():
                if name not in KNOWN:
                    extra[name] = dict(f)
                    flags.append(f"part_{i}_unknown_record_{name}")
        if "split_info" not in extra:
            flags.append(f"part_{i}_no_split_info")
        if extra:
            per_part[str(i)] = extra
    return {"schema": "mcap-metadata-manifest/1", "group": group, "shared": shared,
            "per_part": per_part,
            "report": {"categories": cats, "flags": flags,
                       "perception_describe_task_from":
                           "deliverable" if pdt is not None else ("task_context" if task_context else None),
                       "device_id_from": "deliverable" if (dev or sel) else ("imu" if imu_device_id else "none")}}


def records_for_part(manifest: dict, idx: int) -> Records:
    """Registros completos de una parte: compartidos + los propios (los propios mandan)."""
    out = {k: dict(v) for k, v in manifest["shared"].items()}
    out.update({k: dict(v) for k, v in manifest["per_part"].get(str(idx), {}).items()})
    return out
