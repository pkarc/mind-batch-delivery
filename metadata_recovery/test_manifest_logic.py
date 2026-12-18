import json
from pathlib import Path

import manifest_logic as m

BATCH = json.loads((Path(__file__).parent / "batch_records.json").read_text())
TC = {"task_name": "a", "task_description": "b", "task_name_es": "c", "task_description_es": "d",
      "direction": "x", "generated_at": "2026-10-31T00:00:00+00:00", "duration_s": 1.5}


def full(device="aa", mode="batch", prov="false"):
    return {
        "calibration_json": {"content": BATCH["records"]["calibration_json"]["content"]},
        "calibration_selection": {"mode": mode, "file": BATCH["selection_file"], "recording_device_id": device, "provisional": prov},
        "device": {"device_id": device},
        "intrinsics_validity": {"ok": "true"},
        "perception_describe_task": {"task_name": "del", "video_topic": "/camera/image/compressed"},
        "split_info": {"id": "g_seg000", "segment_index": "0"},
    }


def test_full_deliverable_wins_and_split_info_per_part():
    d = {0: full(), 1: {**full(), "split_info": {"id": "g_seg001", "segment_index": "1"}}}
    r = m.resolve_group("g", [0, 1], d, TC, BATCH, "ff")
    assert r["shared"]["perception_describe_task"]["task_name"] == "del"
    assert r["shared"]["device"] == {"device_id": "aa"}
    assert r["shared"]["calibration_selection"]["provisional"] == "false"
    assert m.records_for_part(r, 1)["split_info"]["segment_index"] == "1"
    assert r["report"]["categories"] == {"0": "deliverable_full", "1": "deliverable_full"}
    assert r["report"]["flags"] == []


def test_deliverable_only_split_info_fills_the_rest():
    r = m.resolve_group("g", [0], {0: {"split_info": {"id": "x"}}}, TC, BATCH, "ff")
    s = r["shared"]
    assert s["perception_describe_task"]["metadata_restored"] == "true"
    assert s["perception_describe_task"]["video_topic"] == ""      # se rellena al aplicar
    assert s["calibration_selection"]["provisional"] == "true"
    assert s["device"]["device_id"] == "ff" and s["calibration_selection"]["recording_device_id"] == "ff"
    assert r["report"]["categories"]["0"] == "deliverable_partial"
    assert "split_info" in m.records_for_part(r, 0)


def test_no_deliverable_omits_split_info_and_flags_it():
    r = m.resolve_group("g", [0, 1], {0: None, 1: None}, TC, BATCH, None)
    assert all("split_info" not in m.records_for_part(r, i) for i in (0, 1))
    assert r["shared"]["device"] == {"device_id": ""}
    assert r["report"]["categories"] == {"0": "no_deliverable", "1": "no_deliverable"}
    assert "part_0_no_split_info" in r["report"]["flags"]


def test_empty_deliverable_and_no_task_context():
    r = m.resolve_group("g", [0], {0: {}}, None, BATCH, "ff")
    assert "perception_describe_task" not in r["shared"]
    assert "no_perception_describe_task" in r["report"]["flags"]
    assert r["report"]["categories"]["0"] == "deliverable_empty"


def test_deliverable_with_other_calibration_is_replaced_by_batch_and_marked_provisional():
    d = full(mode="device")
    d["calibration_json"] = {"content": "otra"}
    r = m.resolve_group("g", [0], {0: d}, TC, BATCH, None)
    assert r["shared"]["calibration_json"]["content"] == BATCH["records"]["calibration_json"]["content"]
    assert r["shared"]["calibration_selection"]["mode"] == "batch"
    assert r["shared"]["calibration_selection"]["provisional"] == "true"


def test_part_specific_difference_is_kept_and_flagged():
    other = full(); other["perception_describe_task"] = {"task_name": "otro"}
    r = m.resolve_group("g", [0, 1], {0: full(), 1: other}, TC, BATCH, None)
    assert m.records_for_part(r, 1)["perception_describe_task"]["task_name"] == "otro"
    assert m.records_for_part(r, 0)["perception_describe_task"]["task_name"] == "del"
    assert any("differs_from_group" in f for f in r["report"]["flags"])


def test_partial_deliverable_without_split_info_is_flagged_too():
    d = full(); del d["split_info"]
    r = m.resolve_group("g", [0], {0: d}, TC, BATCH, None)
    assert "part_0_no_split_info" in r["report"]["flags"]
