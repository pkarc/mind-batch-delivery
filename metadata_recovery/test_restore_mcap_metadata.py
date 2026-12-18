"""Tests del script que repone el metadata en .mcap de GCS (autónomos: no importan nada del repo
perception-describe-task). Sin red: GCS se simula con una
carpeta local (FakeStorage), pero la copia usa el subproceso real. Se corren con `pytest`."""

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

import mcap_source
from mcap.reader import make_reader
from mcap.writer import Writer

VIDEO = "foxglove.CompressedVideo"

# task_context.json de ejemplo (el que escribe perception_describe_task en MinIO).
CTX = {
    "task_name": "Wiring electrical switch panels",
    "task_description": "The person wires switch panels at a bench.",
    "task_name_es": "Cableado de paneles de interruptores",
    "task_description_es": "El operario cablea paneles de interruptores en un banco.",
    "direction": "joining",
    "direction_evidence": "finished panels accumulate in the bin",
    "review": {"verdict": "ok", "flags": []},
    "duration_s": 486.0, "num_frames_sent": 12, "model_name": "gemini-3.8-flash",
    "generated_at": "2026-10-04T00:00:00+00:00",
}


def _write(path, channels):
    """channels: {topic: (schema_name, [log_time_ns, ...])}"""
    with open(path, "wb") as f:
        w = Writer(f)
        w.start()
        for topic, (schema_name, times) in channels.items():
            sid = w.register_schema(name=schema_name, encoding="protobuf", data=b"")
            cid = w.register_channel(topic=topic, message_encoding="protobuf", schema_id=sid)
            for t in times:
                w.add_message(channel_id=cid, log_time=t, publish_time=t, data=b"")
        w.finish()
    return path


def _metadata(path):
    with open(path, "rb") as f:
        return {m.name: dict(m.metadata) for m in make_reader(f).iter_metadata()}


def _messages(path):
    with open(path, "rb") as f:
        return [(c.topic, m.log_time) for _s, c, m in make_reader(f).iter_messages()]

_spec = importlib.util.spec_from_file_location(
    "restore_mcap_metadata", Path(__file__).resolve().parent / "restore_mcap_metadata.py"
)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

G = "20260713_162927_70d8cce7"
OUT = "gs://b/fixed"


class FakeStorage:
    """gs://bucket/x se guarda en root/bucket/x; `generation` cambia en cada escritura."""

    def __init__(self, root: Path):
        self.root = root
        self.gen = {}

    def _p(self, url):
        return self.root / url.removeprefix("gs://")

    def put(self, url, src):
        p = self._p(url)
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, p)
        self.gen[url] = str(int(self.gen.get(url, "100")) + 1)

    def _obj(self, url):
        return R.Obj(url, self._p(url).stat().st_size, self.gen[url])

    def list_mcaps(self, prefix):
        return [self._obj(u) for u in sorted(self.gen) if u.startswith(prefix) and u.endswith(".mcap")]

    def exists(self, url):
        return url in self.gen

    def stat(self, url):
        return self._obj(url)

    def download(self, url, dest):
        shutil.copyfile(self._p(url), dest)

    def upload(self, src, url):
        if url not in self.gen:  # --no-clobber
            self.put(url, src)


@pytest.fixture
def env(tmp_path):
    st = FakeStorage(tmp_path / "gcs")
    src = _write(tmp_path / "part.mcap", {"/cam": (VIDEO, [1, 2, 3, 4])})
    for i in (0, 1):
        st.put(f"gs://b/entrada/{G}/{G}_{i}.mcap", src)
    # un grupo sin JSON
    st.put("gs://b/entrada/20260714_000000_deadbeef/20260714_000000_deadbeef_0.mcap", src)
    jdir = tmp_path / "json"
    jdir.mkdir()
    (jdir / f"{G}.json").write_text(json.dumps(CTX))
    (jdir / "20260101_000000_cafe0000.json").write_text(json.dumps(CTX))  # sin partes
    return st, jdir, tmp_path / "work", src


def run(env, *extra, out=OUT):
    st, jdir, work, _ = env
    return R.main(
        ["--json-dir", str(jdir), "--gcs-prefix", "gs://b/entrada", "--workdir", str(work),
         "--out-prefix", out, *extra],
        storage=st,
    )


def test_plan_groups_parts_and_reports_the_unmatched(env):
    st, jdir, *_ = env
    results, bad = R.load_results(jdir)
    plan = R.build_plan(st.list_mcaps("gs://b/entrada"), results)
    assert [(p.group, p.idx) for p in plan.parts] == [(G, 0), (G, 1)]
    assert plan.groups_without_json == ["20260714_000000_deadbeef"]
    assert plan.json_without_parts == ["20260101_000000_cafe0000"]


def test_unreadable_or_incomplete_json_is_reported_not_used(tmp_path):
    (tmp_path / "a.json").write_text("{no es json")
    (tmp_path / "b.json").write_text(json.dumps({"task_name": "x"}))
    ok, bad = R.load_results(tmp_path)
    assert ok == {} and set(bad) == {"a", "b"}


def test_dry_run_changes_nothing(env):
    st, *_ = env
    before = dict(st.gen)
    assert run(env) == 0
    assert st.gen == before


@pytest.mark.parametrize("out", ["gs://b/entrada/reparados", "gs://b/entrada", "gs://b"])
def test_out_prefix_cannot_be_inside_the_originals(env, out):
    with pytest.raises(SystemExit):
        run(env, "--apply", out=out)


def test_apply_writes_fixed_copies_elsewhere_and_never_touches_the_originals(env):
    st, _, work, src = env
    originals = {u: st._p(u).read_bytes() for u in st.gen}
    gens = dict(st.gen)
    assert run(env, "--apply") == 0

    records = []
    for i in (0, 1):
        fixed = st._p(f"{OUT}/{G}/{G}_{i}.mcap")
        rec = _metadata(fixed)[mcap_source.METADATA_NAME]
        records.append(rec)
        assert rec["task_name"] == CTX["task_name"]
        assert rec["metadata_restored"] == "true"
        assert rec["video_topic"] == "/cam"
        assert _messages(fixed) == _messages(src)
    assert records[0] == records[1]
    # los originales quedaron idénticos (mismos bytes, misma generation)
    for u, data in originals.items():
        assert st._p(u).read_bytes() == data and st.gen[u] == gens[u]
    # el grupo sin JSON no tiene copia
    assert not st.exists(f"{OUT}/20260714_000000_deadbeef/20260714_000000_deadbeef_0.mcap")
    assert not (work / "work" / G).exists()  # sin restos locales


def test_second_run_is_a_no_op(env):
    st, *_ = env
    run(env, "--apply")
    gens = dict(st.gen)
    assert run(env, "--apply") == 0
    assert st.gen == gens


def test_existing_destination_is_skipped_without_downloading(env, monkeypatch):
    st, *_ = env
    src = st._p(f"gs://b/entrada/{G}/{G}_0.mcap")
    st.put(f"{OUT}/{G}/{G}_0.mcap", src)  # destino previo (p. ej. de otra corrida)
    downloaded = []
    real = st.download
    monkeypatch.setattr(st, "download", lambda u, d: (downloaded.append(u), real(u, d)))
    assert run(env, "--apply") == 0
    assert all(f"{G}_0.mcap" not in u for u in downloaded)
    assert _metadata(st._p(f"{OUT}/{G}/{G}_0.mcap")) == {}  # no se pisó


def test_verify_rejects_a_copy_that_lost_messages(tmp_path):
    a = _write(tmp_path / "a.mcap", {"/cam": (VIDEO, [1, 2, 3])})
    b = _write(tmp_path / "b.mcap", {"/cam": (VIDEO, [1, 2])})
    with pytest.raises(RuntimeError, match="mensajes distintos"):
        R.verify(a, b, {})



G2 = "20260717_210431_fe0088a7"


def test_deliverables_group_uses_only_deliverables_and_reports_the_rest(env):
    st, jdir, work, src = env
    for u in (f"gs://b/entrada/{G2}/{G2}_0.mcap",                       # normal: se ignora
              f"gs://b/entrada/{G2}/deliverables/{G2}_0.mcap",
              f"gs://b/entrada/{G2}/deliverables/{G2}_1.mcap",
              f"gs://b/entrada/{G2}/post/hand_track_mediapipe/recording.mcap",  # intermedio
              "gs://b/entrada/solo.mcap",                                # sin grupo
              f"gs://b/entrada/{G}/deliverables/{G}_9.mcap"):            # deliverables de OTRO grupo
        st.put(u, src)
    (jdir / f"{G2}.json").write_text(json.dumps(CTX))
    results, _ = R.load_results(jdir)
    plan = R.build_plan(st.list_mcaps("gs://b/entrada"), results)

    mine = [(p.idx, "/deliverables/" in p.obj.url) for p in plan.parts if p.group == G2]
    assert mine == [(0, True), (1, True)]
    assert [o.url for o, _ in plan.ignored] == [f"gs://b/entrada/{G2}/{G2}_0.mcap"]
    assert {o.url.split("/entrada/")[1] for o in plan.unmatched} == {
        f"{G2}/post/hand_track_mediapipe/recording.mcap", "solo.mcap", f"{G}/deliverables/{G}_9.mcap",
    }
    # el grupo normal G sigue con sus 2 partes normales
    assert sorted(p.idx for p in plan.parts if p.group == G) == [0, 1]


def test_apply_for_a_deliverables_group_writes_to_the_usual_destination(env):
    st, jdir, work, src = env
    for i in (0, 1):
        st.put(f"gs://b/entrada/{G2}/deliverables/{G2}_{i}.mcap", src)
    (jdir / f"{G2}.json").write_text(json.dumps(CTX))
    assert run(env, "--apply", "--only", G2) == 0
    for i in (0, 1):
        assert mcap_source.METADATA_NAME in _metadata(st._p(f"{OUT}/{G2}/{G2}_{i}.mcap"))


def _with_record(tmp_path, src, name="has.mcap"):
    out = tmp_path / name
    mcap_source.write_with_metadata(src, out, {"task_name": "otro", "generated_at": "x"})
    return out


def test_has_record_fast_reads_only_the_summary(env, tmp_path):
    st, _, _, src = env
    assert R.has_record_fast(src) is False
    assert R.has_record_fast(_with_record(tmp_path, src)) is True
    bad = tmp_path / "raro.mcap"
    bad.write_bytes(b"no soy un mcap")
    assert R.has_record_fast(bad) is None  # no se sabe: camino normal


def test_originals_that_already_have_the_record_are_left_alone_without_downloading(env, tmp_path, monkeypatch):
    st, jdir, work, src = env
    st.put(f"gs://b/entrada/{G}/{G}_0.mcap", _with_record(tmp_path, src))  # esta ya está bien
    downloaded = []
    real = st.download
    monkeypatch.setattr(st, "download", lambda u, d: (downloaded.append(u), real(u, d)))
    mount = st.root / "b"  # el montaje de gcsfuse es la raíz del bucket
    assert run(env, "--apply", "--mount-root", str(mount)) == 0

    assert not any(f"{G}_0.mcap" in u for u in downloaded)           # ni se descargó
    assert not st.exists(f"{OUT}/{G}/{G}_0.mcap")                   # ni se hizo copia
    assert st.exists(f"{OUT}/{G}/{G}_1.mcap")                       # la otra sí
    assert _metadata(st._p(f"gs://b/entrada/{G}/{G}_0.mcap"))[mcap_source.METADATA_NAME]["task_name"] == "otro"
    rows = [json.loads(l) for l in (work / "report.jsonl").read_text().splitlines()]
    assert {r["status"] for r in rows if r["url"].endswith(f"{G}_0.mcap")} == {"has_record"}


def test_without_mount_the_record_is_found_after_downloading_and_still_respected(env, tmp_path):
    st, _, _, src = env
    st.put(f"gs://b/entrada/{G}/{G}_0.mcap", _with_record(tmp_path, src))
    assert run(env, "--apply") == 0
    assert not st.exists(f"{OUT}/{G}/{G}_0.mcap")
    assert st.exists(f"{OUT}/{G}/{G}_1.mcap")


def test_mount_path_maps_the_bucket_root():
    assert R.mount_path(Path("/m"), "gs://nurvai-mind/entrada/g/g_0.mcap") == Path("/m/entrada/g/g_0.mcap")


def _mcap_with_unindexed_metadata(path, src):
    """Un Metadata en el cuerpo pero sin entrada en el índice del resumen."""
    from mcap.writer import IndexType, Writer
    with open(path, "wb") as f:
        w = Writer(f, index_types=IndexType.ALL & ~IndexType.METADATA)
        w.start()
        sch = w.register_schema(name="foxglove.CompressedVideo", encoding="protobuf", data=b"")
        ch = w.register_channel(topic="/cam", message_encoding="protobuf", schema_id=sch)
        w.add_message(channel_id=ch, log_time=1, data=b"x", publish_time=1)
        w.add_metadata("otro_proceso", {"k": "v"})
        w.finish()
    return path


def test_metadata_without_index_is_flagged_not_silently_dropped(env, tmp_path):
    st, _, work, src = env
    odd = _mcap_with_unindexed_metadata(tmp_path / "odd.mcap", src)
    assert R.has_record_fast(odd) is None            # no se puede saber por el índice
    st.put(f"gs://b/entrada/{G}/{G}_0.mcap", odd)
    assert run(env, "--apply") == 1                  # esa parte falla con motivo claro
    assert not st.exists(f"{OUT}/{G}/{G}_0.mcap")
    assert st.exists(f"{OUT}/{G}/{G}_1.mcap")        # la otra parte sí se repara
    rows = [json.loads(l) for l in (work / "report.jsonl").read_text().splitlines()]
    bad = [r for r in rows if r["url"].endswith(f"{G}_0.mcap")][0]
    assert bad["status"] == "failed" and "sin índice" in bad["error"]
