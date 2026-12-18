import json

import build_batch_metadata as B

P = {"site_id": "PACKSOL", "site_description": "d", "task_category": "Labeling", "gloves": False,
     "workers": {"4c41d14b": "W1", "cc20f0c1": "W2"}, "confirmado": True}
G = "20260101_000000_aaaaaaaa"
CLIPS = [{"stem": f"{G}_0", "group": G}, {"stem": f"{G}_1", "group": G}]
DEV = {G: "4c41d14bb70f4e9d311fd31e33c308e9"}


def test_partner_and_device_fill_each_clip():
    meta, bad = B.build(CLIPS, {G: {"P"}}, {"P": P}, DEV)
    assert not bad
    assert meta["defaults"]["setting"] == "in_situ" and meta["defaults"]["task_domain"] == "manufacturing"
    c = meta["clips"][f"{G}_1"]
    assert c["worker_id"] == "W1" and c["site_id"] == "PACKSOL" and c["gloves"] is False and c["task_category"] == "Labeling"


def test_missing_unconfirmed_incomplete_or_worker_less_partner_blocks_the_batch():
    g2p = {G: {"P"}}
    assert "partner:P" in B.build(CLIPS, g2p, {}, DEV)[1]
    assert "sin confirmar" in B.build(CLIPS, g2p, {"P": {**P, "confirmado": False}}, DEV)[1]["partner:P"]
    assert "vacíos" in B.build(CLIPS, g2p, {"P": {**P, "task_category": None}}, DEV)[1]["partner:P"]


def test_group_without_or_with_two_partners_or_without_device_is_a_problem():
    assert "sin partner" in B.build(CLIPS, {}, {"P": P}, DEV)[1][CLIPS[0]["stem"]]
    assert "ambiguo" in B.build(CLIPS, {G: {"P", "Q"}}, {"P": P}, DEV)[1][CLIPS[0]["stem"]]
    assert "device_id" in B.build(CLIPS, {G: {"P"}}, {"P": P}, {})[1][CLIPS[0]["stem"]]


def test_cli_adds_skeleton_for_new_partner_and_devices_and_fails(tmp_path):
    (tmp_path / "c.json").write_text(json.dumps(CLIPS))
    (tmp_path / "m.csv").write_text(f"partner,ruta_minio_a\nNUEVO,minio-a/trinet/2026/01/01/x/{G}\n")
    md = tmp_path / "man"; md.mkdir()
    (md / f"{G}.json").write_text(json.dumps({"shared": {"device": {"device_id": DEV[G]}}}))
    pj = tmp_path / "p.json"
    rc = B.main(["--clips", str(tmp_path / "c.json"), "--csv", str(tmp_path / "m.csv"), "--partners", str(pj),
                 "--manifest-dir", str(md), "--out", str(tmp_path / "o.json")])
    assert rc == 1 and not (tmp_path / "o.json").exists()
    e = json.loads(pj.read_text())["NUEVO"]
    assert e["confirmado"] is False and e["workers"] == {"4c41d14b": None}


def test_workers_are_generated_consecutively_per_partner_and_existing_ones_are_kept():
    partners = {"P": {**P, "workers": {"cc20f0c1": "PACKSOL_W007"}}}
    new = B.assign_workers(partners, {"P": {"aaaaaaaa", "cc20f0c1", "4c41d14b"}})
    assert new == {"P": {"4c41d14b": "PACKSOL_W008", "aaaaaaaa": "PACKSOL_W009"}}
    assert partners["P"]["workers"]["cc20f0c1"] == "PACKSOL_W007"
    assert B.assign_workers(partners, {"P": {"aaaaaaaa"}}) == {}                      # idempotente


def test_build_generates_worker_ids_when_missing():
    partners = {"P": {k: v for k, v in P.items() if k != "workers"}}
    meta, bad = B.build(CLIPS, {G: {"P"}}, partners, DEV)
    assert not bad and meta["clips"][f"{G}_0"]["worker_id"] == "PACKSOL_W001"


def test_extra_partner_map_supplies_partner_for_groups_missing_in_csv_and_csv_wins(tmp_path):
    (tmp_path / "c.json").write_text(json.dumps(CLIPS))
    (tmp_path / "m.csv").write_text("partner,ruta_minio_a\nOTRO,minio-a/trinet/2026/01/01/x/otro_grupo\n")   # el grupo de CLIPS no está
    md = tmp_path / "man"; md.mkdir()
    (md / f"{G}.json").write_text(json.dumps({"shared": {"device": {"device_id": DEV[G]}}}))
    (tmp_path / "extra.json").write_text(json.dumps({G: "EXTRA", "otro_grupo": "NO_DEBE_GANAR"}))
    pj = tmp_path / "p.json"
    pj.write_text(json.dumps({"EXTRA": {"site_id": "EX", "site_description": "d", "task_category": "t", "gloves": False,
                                         "workers": {"4c41d14b": "EX_W001"}, "confirmado": True}}))
    rc = B.main(["--clips", str(tmp_path / "c.json"), "--csv", str(tmp_path / "m.csv"), "--partners", str(pj),
                 "--manifest-dir", str(md), "--extra-partner-map", str(tmp_path / "extra.json"), "--out", str(tmp_path / "o.json")])
    assert rc == 0
    meta = json.loads((tmp_path / "o.json").read_text())["clips"]
    assert {v["site_id"] for v in meta.values()} == {"EX"}
    # sin la opción el mismo caso falla: el grupo no tiene partner
    rc2 = B.main(["--clips", str(tmp_path / "c.json"), "--csv", str(tmp_path / "m.csv"), "--partners", str(pj),
                  "--manifest-dir", str(md), "--out", str(tmp_path / "o2.json")])
    assert rc2 == 1


def test_extra_device_map_supplies_device_for_groups_without_manifest_and_manifest_wins(tmp_path):
    (tmp_path / "c.json").write_text(json.dumps(CLIPS))
    (tmp_path / "m.csv").write_text(f"partner,ruta_minio_a\nP,minio-a/trinet/2026/01/01/x/{G}\n")
    md = tmp_path / "man"; md.mkdir()                                  # sin manifiesto para G
    pj = tmp_path / "p.json"
    pj.write_text(json.dumps({"P": {"site_id": "PP", "site_description": "d", "task_category": "t", "gloves": True,
                                     "workers": {}, "confirmado": True}}))
    args = ["--clips", str(tmp_path / "c.json"), "--csv", str(tmp_path / "m.csv"), "--partners", str(pj), "--manifest-dir", str(md)]
    assert B.main(args + ["--out", str(tmp_path / "o0.json")]) == 1    # sin device: falla
    (tmp_path / "dev.json").write_text(json.dumps({G: "abcdef0123456789abcdef0123456789"}))
    assert B.main(args + ["--extra-device-map", str(tmp_path / "dev.json"), "--out", str(tmp_path / "o1.json")]) == 0
    assert {v["worker_id"] for v in json.loads((tmp_path / "o1.json").read_text())["clips"].values()} == {"PP_W001"}
    (md / f"{G}.json").write_text(json.dumps({"shared": {"device": {"device_id": "1111111122222222"}}}))   # el manifiesto manda
    assert B.main(args + ["--extra-device-map", str(tmp_path / "dev.json"), "--out", str(tmp_path / "o2.json")]) == 0
    assert json.loads(pj.read_text())["P"]["workers"] == {"abcdef01": "PP_W001", "11111111": "PP_W002"}
