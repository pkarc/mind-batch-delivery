# Entrega batch-2026-12-08 (parcial: lo anotado hasta 2026-12-08 ~10:39Z) — pasos en la VM

Contenido: `export_clips.py` (idéntico al de `metadata_recovery/`, 49 tests), `survey_cal.py`, `batch_2026-12-08_clips.json`
(186 clips `-idN`, 33 sesiones COMPLETAS, 85.5 GB, de `entrada/08-12-2026/`), `batch_metadata_2026-12-08.json` (W001 86, W002 76, W005 24).
Regla aplicada: una sesión entra solo si TODOS sus `-idN` (los de su `delivery_manifest.json`) están en `entrada/` y tienen anotación.
Solo se entregan los .mcap (+ lo que genera el exportador: sidecar, anotación, calibración, manifest.jsonl); no los JSON del pipeline.
Pasos 1-3 SOLO LEEN. El paso 4 escribe en `entrega/` y el 5 es la entrega al cliente: cada uno necesita tu aprobación explícita.

## 1. Copiar a la VM
    gcloud compute scp --recurse vm_calibracion_2026-12-08 instance-20261027-012055:~/restore/ --zone us-central1-b
    # entrar: gcloud compute ssh instance-20261027-012055 --zone us-central1-b   (la VM está en us-central1-b, no en la zona por defecto de gcloud)

## 2. Sondeo de calibración (lee por rangos del montaje; no escribe)
    cd ~/restore/vm_calibracion_2026-12-08
    ~/restore/venv/bin/python survey_cal.py --clips batch_2026-12-08_clips.json --mount-root ~/nurvai-mind --jobs 4 --out survey_cal.json 2>&1 | tee survey_cal.log
Devuélveme el resumen (o `survey_cal.json`).

## 3. Dry-run del exportador con los 186 (no escribe en GCS; no calcula sha256)
    ~/restore/venv/bin/python export_clips.py --clips batch_2026-12-08_clips.json --metadata batch_metadata_2026-12-08.json \
      --dest gs://nurvai-mind/entrega/batch-2026-12-08-01 --workdir ./wd --jobs 4 2>&1 | tee dryrun.log
Debe terminar sin errores por clip; si hay alguno, no sigas.

## 4. [ESCRIBE en entrega/] primero 3 clips, luego el lote (mismo workdir: reanuda)
    ~/restore/venv/bin/python export_clips.py --clips batch_2026-12-08_clips.json --metadata batch_metadata_2026-12-08.json \
      --dest gs://nurvai-mind/entrega/batch-2026-12-08-01 --workdir ./wd --mount-root ~/nurvai-mind --jobs 3 \
      --only 20260714_224045_25372f9f-id0 20260714_224045_e6bc0bc8-id0 20260714_224045_e6bc0bc8-id1 --apply
    # verificar (yo releo desde GCS) y, con tu OK, el lote:
    ~/restore/venv/bin/python export_clips.py --clips batch_2026-12-08_clips.json --metadata batch_metadata_2026-12-08.json \
      --dest gs://nurvai-mind/entrega/batch-2026-12-08-01 --workdir ./wd --mount-root ~/nurvai-mind --jobs 3 --apply
Tiempo de referencia (batch anterior): ~1.5 GB en 22 s en serie; 640 GB en 68 min con --jobs 3 → estimación para 85.5 GB: ~10 min.
Los clips que se anoten después se agregan al MISMO destino con una lista nueva y el mismo workdir (reanuda, reescribe manifest.jsonl acumulado).

## 5. Copia al vendor (solo con aprobación aparte)
    gcloud storage cp -r --no-clobber gs://nurvai-mind/entrega/batch-2026-12-08-01 gs://mind-vendor-nurvai/nurvai-delivery/
