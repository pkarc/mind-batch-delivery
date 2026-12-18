"""Tests de apply_manifest.py: sin red (GCS simulado con una carpeta local)."""
import json
import shutil
from pathlib import Path

import pytest
from mcap.reader import make_reader
from mcap.writer import Writer

import apply_manifest as A
import manifest_logic as ml
import restore_mcap_metadata as rmm

BATCH = json.loads((Path(__file__).parent / "batch_records.json").read_text())
G = "20260713_162927_70d8cce7"
TC = {"task_name": "a", "task_description": "b", "task_name_es": "c", "task_description_es": "d",
      "direction": "x", "generated_at": "2026-10-31T00:00:00+00:00"}


def _write(path, existing_meta=None):
    with open(path, "wb") as f:
        w = Writer(f)
        w.start()
        sid = w.register_schema(name="foxglove.CompressedVideo", encoding="protobuf", data=b"")
        cid = w.register_channel(topic="/camera/image/compressed", message_encoding="protobuf", schema_id=sid)
        for t in range(1, 6):
            w.add_message(channel_id=cid, log_time=t, publish_time=t, data=b"x")
        for n, d in (existing_meta or {}).items():
            w.add_metadata(n, d)
        w.finish()
    return path


def _meta(path):
    with open(path, "rb") as f:
        return {m.name: dict(m.metadata) for m in make_reader(f).iter_metadata()}


class FakeStorage:
    def __init__(self, root: Path):
        self.root, self.gen = root, {}

    def _p(self, url):
        return self.root / url.removeprefix("gs://")

    def put(self, url, src):
        p = self._p(url); p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, p); self.gen[url] = "1"

    def _obj(self, url):
        return rmm.Obj(url, self._p(url).stat().st_size, self.gen[url])

    def list_mcaps(self, prefix):
        return [self._obj(u) for u in sorted(self.gen) if u.startswith(prefix) and u.endswith(".mcap")]

    def exists(self, url):
        return url in self.gen

    def stat(self, url):
        return self._obj(url)

    def download(self, url, dest):
        shutil.copyfile(self._p(url), dest)

    def upload(self, src, url):
        if url not in self.gen:
            self.put(url, src)

    def tail(self, url, n):
        return self._p(url).read_bytes()[-n:]

    def exists_prefix_urls(self, prefix):
        return {u for u in self.gen if u.startswith(prefix)}


@pytest.fixture
def env(tmp_path):
    st = FakeStorage(tmp_path / "gcs")
    for i in (0, 1):
        st.put(f"gs://b/entrada/{G}/{G}_{i}.mcap", _write(tmp_path / "p.mcap"))
    man = ml.resolve_group(G, [0, 1], {0: {"split_info": {"id": "s0"}}, 1: None}, TC, BATCH, "aabb")
    mdir = tmp_path / "man"; mdir.mkdir()
    (mdir / f"{G}.json").write_text(json.dumps(man))
    return st, mdir, tmp_path / "work"


def run(env, *extra, out="gs://b/fixed-full"):
    st, mdir, work = env
    return A.main(["--manifest-dir", str(mdir), "--gcs-prefix", "gs://b/entrada", "--workdir", str(work),
                   "--out-prefix", out, *extra], storage=st)


def test_dry_run_changes_nothing(env, capsys):
    assert run(env) == 0
    assert "DRY-RUN" in capsys.readouterr().out
    assert not [u for u in env[0].gen if "fixed-full" in u]


def test_apply_injects_missing_records_and_fills_video_topic(env):
    assert run(env, "--apply") == 0
    st = env[0]
    m0 = _meta(st._p(f"gs://b/fixed-full/{G}/{G}_0.mcap"))
    assert set(m0) == set(ml.KNOWN)                         # parte 0 trae split_info
    assert m0["perception_describe_task"]["video_topic"] == "/camera/image/compressed"
    assert m0["calibration_selection"]["provisional"] == "true"
    m1 = _meta(st._p(f"gs://b/fixed-full/{G}/{G}_1.mcap"))
    assert "split_info" not in m1 and len(m1) == 5          # sin entregable: sin split_info
    assert _meta(st._p(f"gs://b/entrada/{G}/{G}_0.mcap")) == {}   # el original no se toca


def test_second_run_skips_and_existing_records_are_respected(env, tmp_path):
    assert run(env, "--apply") == 0
    assert run(env, "--apply") == 0                          # done.jsonl: nada que hacer
    st = env[0]
    pre = {"device": {"device_id": "ORIGINAL"}}
    st.put(f"gs://b/entrada/{G}/{G}_2.mcap", _write(tmp_path / "q.mcap", pre))
    man = json.loads((env[1] / f"{G}.json").read_text())
    man2 = ml.resolve_group(G, [0, 1, 2], {0: None, 1: None, 2: None}, TC, BATCH, "aabb")
    (env[1] / f"{G}.json").write_text(json.dumps(man2))
    assert run(env, "--apply") == 0
    assert _meta(st._p(f"gs://b/fixed-full/{G}/{G}_2.mcap"))["device"] == {"device_id": "ORIGINAL"}


def test_out_prefix_cannot_be_inside_entrada(env):
    with pytest.raises(SystemExit):
        run(env, out="gs://b/entrada/fixed")


def test_group_without_manifest_is_not_touched(env, tmp_path):
    st = env[0]
    st.put("gs://b/entrada/20260101_000000_deadbeef/20260101_000000_deadbeef_0.mcap", _write(tmp_path / "z.mcap"))
    assert run(env, "--apply") == 0
    assert not [u for u in st.gen if "deadbeef" in u and "fixed-full" in u]


def test_part_that_arrived_after_the_manifest_is_not_touched(env, tmp_path):
    st = env[0]
    st.put(f"gs://b/entrada/{G}/{G}_5.mcap", _write(tmp_path / "n.mcap"))
    assert run(env, "--apply") == 0
    assert not st.exists(f"gs://b/fixed-full/{G}/{G}_5.mcap")


def test_deliverables_group_takes_only_deliverables_parts():
    G2 = "20260717_210431_fe0088a7"
    f = lambda u: rmm.Obj(u, 1, "1")
    objs = [f(f"gs://b/entrada/{G2}/{G2}_0.mcap"), f(f"gs://b/entrada/{G2}/deliverables/{G2}_0.mcap"),
            f(f"gs://b/entrada/{G2}/deliverables/{G2}_1.mcap"),
            f(f"gs://b/entrada/{G}/deliverables/{G}_0.mcap"), f(f"gs://b/entrada/{G}/{G}_0.mcap")]
    parts, unmatched = A.group_parts(objs)
    assert sorted((p.group, p.idx, "deliverables" in p.obj.url) for p in parts) == \
        [(G, 0, False), (G2, 0, True), (G2, 1, True)]
    assert len(unmatched) == 2
