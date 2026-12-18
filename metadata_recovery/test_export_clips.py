"""Tests de export_clips.py: sin red (GCS simulado con una carpeta local; ffprobe sustituido)."""
import hashlib
import json
import shutil
import struct
from pathlib import Path

import pytest
from mcap.reader import make_reader
from mcap.writer import Writer

import export_clips as E

G = "20260716_015905_9c95e8d1"
DEV = "4c41d14bb70f4e9d311fd31e33c308e9"
CAL = {"intrinsics": {"fx": 500.0, "fy": 501.0, "cx": 960.0, "cy": 540.0, "image_size": [1920, 1080],
                      "distortion": [0.1, 0.0, 0.0, 0.0]},
       "extrinsics": {"timeshift_cam_imu_sec": -0.0063}}


def _vint(n):
    out = b""
    while True:
        b = n & 0x7F; n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def frame(sec, nanos):
    ts = b"\x08" + _vint(sec) + b"\x10" + _vint(nanos)
    return b"\x0a" + _vint(len(ts)) + ts + b"\x1a" + _vint(3) + b"abc" + b"\x22" + _vint(4) + b"h264"


def make_mcap(path, n=31, records=True, split=True, mode="batch", match="approximate"):
    with open(path, "wb") as f:
        w = Writer(f); w.start()
        sid = w.register_schema("foxglove.CompressedVideo", "protobuf", b"")
        cv = w.register_channel(E.VIDEO_TOPIC, "protobuf", sid)
        ci = w.register_channel("/imu/accel", "protobuf", sid)
        if records:
            w.add_metadata("device", {"device_id": DEV})
            w.add_metadata("calibration_selection", {"mode": mode, "recording_device_id": DEV})
            w.add_metadata("sync", {"timeshift_match": match})
            w.add_metadata("calibration_json", {"content": json.dumps(CAL)})
            if split:
                w.add_metadata("split_info", {"session_id": G, "segment_index": "0"})
        for i in range(n):  # 30 fps: 31 frames = 1 s de span
            t = 1_000_000_000 + i * 33_333_333
            w.add_message(cv, t, frame(100 + i // 30, (i % 30) * 33_333_333 % 1_000_000_000), t)
            w.add_message(ci, t, b"x", t)
        w.finish()


class FakeStore:
    def __init__(self, root: Path):
        self.root, self.corrupt_copy = root, False

    def p(self, url): return self.root / url.removeprefix("gs://")
    def put(self, url, src):
        d = self.p(url); d.parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(src, d)
    def size(self, url): return self.p(url).stat().st_size
    def md5(self, url): return hashlib.md5(self.p(url).read_bytes()).hexdigest()
    def cat(self, url):
        if not self.p(url).exists(): raise E.ClipError(f"no existe {url}")
        return self.p(url).read_text()
    def read_range(self, url, s, e): return self.p(url).read_bytes()[s:e + 1]
    def exists(self, url): return self.p(url).exists()
    def cp(self, src, dst):
        if not self.p(dst).exists():
            self.put(dst, src if not str(src).startswith("gs://") else self.p(src))
            if self.corrupt_copy and dst.endswith(".mcap"):
                self.p(dst).write_bytes(self.p(dst).read_bytes() + b"x")
    def cp_overwrite(self, src, dst): self.put(dst, src)
    def stream(self, url): yield self.p(url).read_bytes()


@pytest.fixture(autouse=True)
def no_ffprobe(monkeypatch):
    monkeypatch.setattr(E, "frame_resolution", lambda f: [1920, 1080])


@pytest.fixture
def env(tmp_path):
    st = FakeStore(tmp_path / "gcs")
    clips = []
    for i in (0, 1):
        stem = f"{G}_{i}"
        make_mcap(tmp_path / "m.mcap")
        st.put(f"gs://b/fixed/{G}/{stem}.mcap", tmp_path / "m.mcap")
        (tmp_path / "a.json").write_text(json.dumps({"metadata": {"x": 1}, "segments": []}))
        st.put(f"gs://b/annotated/01-11-2026/{G}/{stem}_annotations.json", tmp_path / "a.json")
        clips.append({"group": G, "idx": i, "stem": stem, "url": f"gs://b/fixed/{G}/{stem}.mcap", "size": 100,
                      "entrada_url": f"gs://b/entrada/01-11-2026/{G}/{stem}.mcap"})
    (tmp_path / "clips.json").write_text(json.dumps(clips))
    (tmp_path / "meta.json").write_text(json.dumps({
        "defaults": {"device_model": "M", "mount": "head", "stabilization": "none", "task_domain": "manufacturing",
                     "setting": "in_situ", "native_resolution": [2304, 1296], "flags": []},
        "clips": {c["stem"]: {"worker_id": "PACKSOL_W002", "site_id": "PACKSOL", "site_description": "d",
                              "gloves": False, "task_category": "Labeling"} for c in clips}}))
    return st, tmp_path


def run(env, *extra, dest="gs://b/entrega/batch-t"):
    st, t = env
    return E.main(["--clips", str(t / "clips.json"), "--metadata", str(t / "meta.json"), "--dest", dest,
                   "--workdir", str(t / "wd"), "--annotated", "gs://b/annotated", *extra], store=st)


def test_protobuf_parser_reads_timestamp_data_and_format():
    p = E.parse_compressed_video(frame(1700000000, 250_000_000))
    assert p == {"ts": 1700000000.25, "data": b"abc", "format": "h264"}


def test_dry_run_verifies_and_writes_nothing(env):
    assert run(env) == 0
    assert not (env[1] / "gcs" / "b" / "entrega").exists() and not (env[1] / "wd" / "results.jsonl").exists()


def test_apply_writes_files_manifest_with_sha256_and_agreed_values(env):
    assert run(env, "--apply") == 0
    st, t = env
    base = t / "gcs" / "b" / "entrega" / "batch-t" / f"{G}_0"
    side = json.loads((base / f"{G}_0_metadata.json").read_text())
    assert side["intrinsics_scope"] == "batch" and side["camera_imu_time_offset_status"] == "provisional"
    assert side["device_id"] == "4c41d14b" and side["session_id"] == G and side["intrinsics_ref"] == "4c41d14b_cal_2026-07-16.json"
    assert side["worker_id"] == "PACKSOL_W002" and side["sensors"] == ["rgb", "imu"] and side["resolution"] == [1920, 1080]
    assert side["fps"] == pytest.approx(30.0, rel=0.01)
    assert (base / f"{G}_0_calibration_full.json").exists() and (base / "4c41d14b_cal_2026-07-16.json").exists()
    assert json.loads((base / f"{G}_0_annotations.json").read_text())["metadata"]["clip_id"] == f"{G}_0"
    rows = [json.loads(l) for l in (t / "gcs/b/entrega/batch-t/manifest.jsonl").read_text().splitlines()]
    assert [r["clip_id"] for r in rows] == [f"{G}_0", f"{G}_1"]
    want = hashlib.sha256((t / "gcs/b/fixed" / G / f"{G}_0.mcap").read_bytes()).hexdigest()
    assert rows[0]["sha256"] == want and rows[0]["flags"] == ["batch_calibration"] and rows[0]["session_id"] == G


def test_one_failing_clip_does_not_stop_the_batch_and_resume_skips_done(env):
    st, t = env
    st.p(f"gs://b/annotated/01-11-2026/{G}/{G}_1_annotations.json").unlink()
    assert run(env, "--apply") == 1
    rows = [json.loads(l) for l in (t / "gcs/b/entrega/batch-t/manifest.jsonl").read_text().splitlines()]
    assert [r["clip_id"] for r in rows] == [f"{G}_0"]
    shutil.copyfile(t / "a.json", st.p(f"gs://b/annotated/01-11-2026/{G}/{G}_1_annotations.json"))
    assert run(env, "--apply") == 0                              # reanuda: solo el que faltaba
    rows = [json.loads(l) for l in (t / "gcs/b/entrega/batch-t/manifest.jsonl").read_text().splitlines()]
    assert len(rows) == 2


def test_md5_mismatch_after_copy_fails_the_clip(env, capsys):
    env[0].corrupt_copy = True
    assert run(env, "--apply") == 1
    assert "MD5 del destino" in capsys.readouterr().out
    assert not (env[1] / "wd" / "results.jsonl").exists()          # nada se da por hecho


def test_refuses_existing_destination_without_results_and_duplicate_stems(env):
    st, t = env
    st.put("gs://b/entrega/batch-t/otro.txt", t / "a.json")
    assert run(env, "--apply") == 2
    clips = json.loads((t / "clips.json").read_text()); clips.append(clips[0])
    (t / "clips.json").write_text(json.dumps(clips))
    assert run(env, dest="gs://b/entrega/otro") == 2


def test_clip_without_calibration_or_device_record_fails_without_dummy(env):
    st, t = env
    make_mcap(t / "n.mcap", records=False)
    st.put(f"gs://b/fixed/{G}/{G}_0.mcap", t / "n.mcap")
    assert run(env, "--only", f"{G}_0") == 1


def test_summary_with_total_hours_is_saved_locally_and_not_uploaded(env, capsys):
    assert run(env, "--apply") == 0
    st, t = env
    sm = json.loads((t / "wd" / "summary.json").read_text())
    rows = [json.loads(l) for l in (t / "wd" / "results.jsonl").read_text().splitlines()]
    assert sm["clips"] == 2 and sm["con_sha256"] == 2
    assert sm["total_duration_sec"] == pytest.approx(sum(r["duration_sec"] for r in rows))
    assert sm["total_horas"] == pytest.approx(sm["total_duration_sec"] / 3600, abs=1e-3)
    assert sm["por_worker_id"]["PACKSOL_W002"]["clips"] == 2
    assert "h de video" in capsys.readouterr().out
    assert not (t / "gcs/b/entrega/batch-t/summary.json").exists()              # es interno


def test_dry_run_also_prints_the_hours(env, capsys):
    assert run(env) == 0
    assert "h de video" in capsys.readouterr().out and not (env[1] / "wd" / "summary.json").exists()


def test_calibration_mode_per_clip():
    cal = {"calibration_type": "batch"}
    assert E.calibration_mode({"calibration_selection": {"mode": "batch"}}, cal) == {"scope": "batch", "status": "provisional", "batch": True}
    assert E.calibration_mode({}, cal)["scope"] == "batch"                      # sin selection: lo dice calibration_type
    dev = {"calibration_selection": {"mode": "device"}, "sync": {"timeshift_match": "device"}}
    assert E.calibration_mode(dev, {}) == {"scope": "device", "status": "measured", "batch": False}
    dev["sync"]["timeshift_match"] = "approximate"
    assert E.calibration_mode(dev, {})["status"] == "provisional"
    with pytest.raises(E.ClipError):
        E.calibration_mode({"calibration_selection": {"mode": "otro"}}, {})
    with pytest.raises(E.ClipError):
        E.calibration_mode({}, {})


def test_device_calibration_clip_gets_device_scope_measured_and_no_batch_flag(env):
    st, t = env
    make_mcap(t / "m.mcap", mode="device", match="device")
    st.put(f"gs://b/fixed/{G}/{G}_1.mcap", t / "m.mcap")
    assert run(env, "--apply") == 0
    base = t / "gcs/b/entrega/batch-t"
    s0 = json.loads((base / f"{G}_0/{G}_0_metadata.json").read_text())
    s1 = json.loads((base / f"{G}_1/{G}_1_metadata.json").read_text())
    assert (s0["intrinsics_scope"], s0["camera_imu_time_offset_status"]) == ("batch", "provisional")
    assert (s1["intrinsics_scope"], s1["camera_imu_time_offset_status"]) == ("device", "measured")
    rows = {r["clip_id"]: r for r in map(json.loads, (base / "manifest.jsonl").read_text().splitlines())}
    assert rows[f"{G}_0"]["flags"] == ["batch_calibration"] and rows[f"{G}_1"]["flags"] == []


def test_clip_names_with_part_suffix_underscore_or_id():
    for stem in ("20260714_224045_25372f9f_0", "20260714_224045_25372f9f-id0", "20260714_224045_25372f9f-id12"):
        n = E.parse_clip_name(stem)
        assert n["session_id"] == "20260714_224045_25372f9f" and n["capture_date"] == "2026-07-14"
    with pytest.raises(E.ClipError):
        E.parse_clip_name("20260714_224045_25372f9f")
