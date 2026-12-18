# mind-batch-delivery (antes mind-data-fix): recuperación de metadata en .mcap y entrega de batches — contexto completo

Estado al **2026-11-01**. Esta carpeta se CONSERVA (decisión del usuario: ya es un proyecto aparte; antes se pensaba eliminarla al resolver).
Viene de una sesión larga en `~/nurvai/perception-describe-task`. Lo verificado está marcado
**[V]**; lo supuesto o sin probar, **[?]**. No des por cierto nada marcado [?].

## 1. El problema

Un proceso posterior descartaba los registros **Metadata** de los `.mcap` (no los copiaba). Los
`.mcap` que llegan a `gs://nurvai-mind/entrada/**` salen sin ellos. Se quiere reponerlos en una
copia, **sin reemplazar los originales**.

Quien escribe cada registro:
- `perception_describe_task`: el worker `perception_describe_task` (repo `perception-describe-task`,
  `pulsar_worker.py:_mcap_metadata`). Campos: `task_name, task_description, task_name_es,
  task_description_es, direction, direction_evidence, review_verdict, review_flags, video_topic,
  duration_s, num_frames_sent, model_name, prompt_version, prompt_sha256, context_source,
  context_sha256, generated_at, status` (+ `metadata_restored: "true"` en las reparaciones).
- `calibration_json`, `calibration_selection`, `device`, `intrinsics_validity`: de la parte de
  calibración (otra sesión/proceso). `split_info`: del split (id, `session_id`, `segment_index`,
  `total_segments`, `start_offset_s`, `end_offset_s`, `source_filename`).

## 2. Dónde está cada cosa

**MinIO** (`mc`, alias `minio-a`, bucket `trinet`). Ruta de un grupo:
`trinet/YYYY/MM/DD/<8 hex del device>/<grupo>/_pulsar_out/…`
- `…/post/perception_describe_task/task_context.json` (sin plantilla de nombre, un output file se
  llama como el output).
- `…/deliverables/<grupo>_N.mcap`: el **entregable**, con Metadata (ver §3).
- **Clave de unión = el nombre del grupo** `YYYYMMDD_HHMMSS_<hex8>`. El `video_path` interno del
  JSON NO sirve (apunta al volumen compartido de Pulsar).
- 382 `task_context.json` hoy, los 382 válidos [V]. `mc find` sobre `trinet` tarda >6 min.

**GCS** (`gcloud`, bucket `nurvai-mind`, **us-central1, SIN versionado de objetos** [V]):
- `entrada/` — los `.mcap` derivados. Tres estructuras [V]:
  `entrada/<g>/<g>_N.mcap`, `entrada/<DD-MM-YYYY>/<g>/<g>_N.mcap` (carpetas `31-10-2026` con 216
  partes y `01-11-2026` con 126), y un caso especial `entrada/<g>/deliverables/<g>_N.mcap`.
- `entrega/batch-2026-10-28-tb/<g>_N/<g>_N.mcap` (7 archivos; fuera de alcance).
- `annotated/` con `*_watcher.log`: **hay un watcher que procesa `entrada/`, también subcarpetas**
  [V, logs de hoy]. Por eso NUNCA se escribe dentro de `entrada/`.
- `tmp/recovery/` (nuestro): `task_contexts/` (382 JSON), `bundle/` (script + `mcap_source.py`
  para la VM), `fixed/<g>/<g>_N.mcap` (278 partes, 130 grupos, 363 GB, con UN solo registro).

**VM** `instance-20261027-012055`: `~/restore/` (venv con `mcap`), bucket montado con gcsfuse en
`~/nurvai-mind`, `gcloud` autenticado, ~200 GB libres. `nproc` no consta [?].

## 3. Hallazgos

[V] Los `.mcap` de `entrada/` son un **producto derivado** del entregable de MinIO: agregan 11
canales `/post/...`, recortan `/tf` y **no traen ningún Metadata** (`statistics.metadata_count=0` y
escaneo completo sin registros, en 2 partes de `31-10`/`01-11`).

[V] El entregable de MinIO trae los registros **juntos al final** del archivo (últimos ~10 KB,
offsets 99.8–99.9 %). Leer la cola basta; no hace falta bajarlo entero.

[V] **Mismo segmento** (3 pares, partes `_2` pequeñas, 3 lotes): idénticos el primer/último
`log_time` y el número de mensajes de `/camera/image/compressed`, y la duración coincide con
`split_info`. Copiar `split_info` del entregable a `entrada/` es correcto. [?] No se probaron
partes grandes ni los lotes más nuevos.

[V] **No todos los entregables traen los seis registros.** `20260714_183013_116af271` (carpeta
antigua) solo trae `split_info`: sin calibración, sin `perception_describe_task`. Los de 15 y 16 de
julio traen los seis. Para los viejos, `perception_describe_task` sale del `task_context.json`;
la calibración no existe en ningún entregable.

[V] El archivo `Downloads/20260716_015905_9c95e8d1_2.mcap` que mostró metadata es el entregable de
MinIO (su MD5 = el ETag del objeto), no el de `entrada/`.

## 4. Lo hecho (solo `perception_describe_task`)

Script `metadata_recovery/restore_mcap_metadata.py` (autónomo; solo necesita `mcap_source.py` y
`pip install "mcap>=1.2,<2"`). Por cada parte de `entrada/` con JSON: baja el original → reescribe
con el registro → verifica (mismos mensajes y canales, registro presente) → sube a `--out-prefix`
con `--no-clobber` → compara tamaño. Dry-run por defecto; `--apply`, `--only`, `--jobs`,
`--mount-root` (omite sin descargar los que ya traen el registro), `--deliverables-groups`
(por defecto `20260717_210431_fe0088a7`: se toman solo sus partes de `deliverables/`).
Reanudable (`done.jsonl`, `report.jsonl` en el workdir). Estados: `restored`, `exists`,
`has_record`. Falla con motivo si un archivo tiene Metadata **sin índice** (una copia lo perdería).
Tests: `pytest` en esta carpeta (17, sin red; GCS simulado con una carpeta local).

Resultados en la VM [V]: prueba de 1 grupo (3 partes, 4.46 GB) bien; lote 1: 208 restauradas;
lote 2: 67; **0 fallos**. Último dry-run (VM, con montaje): 587 `.mcap` listados, **304 partes
por reparar (392.7 GB)**, 278 ya hechas, 0 grupos sin JSON, 109 JSON sin ninguna parte aún,
**0 partes que ya traigan el registro**, 4 archivos sin patrón que no se tocan
(`…fe0088a7/post/hand_track_mediapipe/recording.mcap`, dos `.mcap` sueltos sin `_N` y sin JSON
—`20260821_191101_1e4d631f`, `20260821_191121_1650341a`— y `electronic_assembly.mcap`).

## 5. Lo que falta / decisión pendiente

**Las 278 copias de `fixed/` están incompletas** (un registro de seis). Plan propuesto, **aún sin
aprobación del usuario**: reponer TODOS los registros uniendo (a) los que traiga el entregable de
MinIO (leer la cola) y (b) `perception_describe_task` desde el JSON cuando el entregable no lo
traiga; una sola pasada por parte (cada reescritura cuesta ~30–40 s/GB), a un prefijo **nuevo**
(p. ej. `fixed-full/`). Formato de manifiesto propuesto, **sin acordar**:
`tmp/recovery/metadata_manifest/<grupo>.json` = `{"shared": {registro: {clave: str}},
"per_part": {"0": {"split_info": {...}}, ...}}`.

Cambios de código que implica: `mcap_source.write_with_metadata*` solo escribe UN registro; hay
que generalizarlo a varios. [?] Leer la cola de MinIO con `mc cat` por rangos no está probado.

Preguntas abiertas:
1. ¿Cómo se reconstruye la calibración de los grupos viejos? (`calibration_selection` trae
   `mode: batch`, `file: trinet_V1_batch_calibration.json`, `recording_device_id`;
   `calibration_json` es el contenido de ese archivo.) ¿Por device_id + fecha?
2. ¿Qué grupos de `entrada/` pertenecen al lote afectado? El script repara todo lo que tenga JSON.
3. ¿Existe el entregable de MinIO para TODAS las partes de `entrada/`? Solo se vio en algunas [?].
4. Si la etapa posterior sigue descartando el Metadata hoy; los de `31-10`/`01-11` indican que sí
   [?]. Reparar no sirve si siguen llegando sin él.

Coordinación: se envió un mensaje a la sesión `calibration` (en cola, no se sabe si se leyó; ya no
aparece listada). El usuario nombró la sesión **`restore-data-distributed`**; con ella hay que
acordar el formato y evitar reescribir dos veces ~400 GB.

## 6. Mediciones

- Reescribir un `.mcap` es un bucle de Python puro: **~30–40 s/GB**, limitado por CPU, no por disco.
- Con hilos en un proceso las copias concurrentes se turnan el GIL (1.2 GB: 24 s sola, 111 s con
  4 hilos, 33 s con 4 subprocesos). Por eso la copia va en subproceso
  (`write_with_metadata_isolated`). Con salida en tmpfs y en una máquina de desarrollo.
- VM: partes de ~2 GB tardan ~48 s con `--jobs 2`; ritmo conjunto ~75–85 MB/s [V, 1 grupo].
- Las copias salen ~0.9 % más grandes que el original.

## 7. Trampas (aprendidas)

- **`mc alias list` imprime las claves de acceso en claro.** Para ver nombres:
  `mc alias list | grep -E "^[A-Za-z0-9_.-]+ *$"`. No lo vuelvas a ejecutar sin filtrar.
- `/tmp` es compartido y se limpia: usa `mktemp -d`; no confíes en nombres fijos.
- `gcloud` pierde la sesión (`Reauthentication failed`): si da cero resultados, mira el error antes
  de concluir. `gcloud storage ls --json` devuelve `url`, `type` y `metadata{size, generation}`;
  `gcloud storage cp` acepta `--no-clobber` y `--if-generation-match`.
- La lectura por índice de la librería `mcap` (`iter_metadata`) NO ve registros sin entrada en el
  índice; comparar `statistics.metadata_count` con `len(metadata_indexes)`.
- `entrada/` crece mientras se trabaja: lista siempre al ejecutar, no uses listas fijas.
- Un objeto de GCS aparece completo o no aparece (subida atómica) [no probado con este bucket].

## 8. Registro de correcciones (para no repetir errores)

- Dije "6 `.mcap` sin patrón" y eran 4; las partes con patrón "antes" eran 211, no 221.
- Propuse "la corrección no estaba desplegada" como causa; sin evidencia: eran artefactos distintos.
- Una expresión regular de análisis era más estricta que la del script y subestimó las partes.

## 9. Archivos

- `metadata_recovery/restore_mcap_metadata.py`, `fetch_task_contexts.sh`, `mcap_source.py` (copia
  del de `perception-describe-task`; solo se usan `write_with_metadata_isolated`, `METADATA_NAME`),
  `test_restore_mcap_metadata.py`.
- El repo `perception-describe-task` no se tocó (`master`); sus decisiones están en su `CLAUDE.md`.

## 10. Sesión 2026-11-01 (tarde): decisiones y estado

Decisiones del usuario: (1) el fix lo hace ESTA sesión; `restore-data-distributed` descartó su
trabajo y su carpeta `recovery/` se borró (queda `rescued/mcap_inject.py` y
`rescued/restore_mcap_metadata.py`, copiados de `gs://…/tmp/recovery/calibration/bundle/`).
(2) Calibración: SIEMPRE el archivo `batch` (`format-ingest-trinet-mcap-singlecam/calibration/
trinet_V1_batch_calibration.json`, sha256 `ab7d2986…917717`), incluso si el entregable trae otra;
`calibration_selection.provisional` = "true" salvo que el entregable ya dijera mode=batch con ese
archivo. (3) `split_info` solo si el entregable lo trae; si no, se omite. (4) Gana el
`perception_describe_task` del entregable; si no hay, el del `task_context.json`.

Verificado [V]: `rescued/mcap_inject.py` inyecta Metadata tras el Header sin recomprimir (24
combinaciones sintéticas + 2 partes reales `_2`, mensajes/canales/chunks idénticos, `verify` ok,
~0.04 s). `metadata_recovery/minio_tail.py` lee los registros de un entregable de MinIO solo con
`mc cat --tail` (Footer→MetadataIndex). `batch_records.json` (generado con `gen_batch_records.py`
importando `convert.py`) coincide carácter a carácter con el `calibration_json` de un entregable.
`device_id` = primeros 16 bytes del campo reservado del `.imu` (la cabecera v3 y la v2 difieren).

`build_manifest.py` (solo lectura) → `manifest/<grupo>.json` + `manifest/_report.json`
(corrida 2026-11-01: 691 `.mcap` en `entrada/`, 4 sin patrón, 323 grupos, 686 partes): TODAS tienen
entregable en MinIO; 374 `deliverable_full`, 286 `deliverable_partial`, 26 `deliverable_empty`
(sin ningún registro: grupos de 07-13, 07-14, 07-17, 08-07, sin `split_info`). 193 grupos con
`perception_describe_task` del entregable, 130 del `task_context.json` (ahí `provisional: true` y
`device` del `.imu`). 0 errores de lectura, 0 `device_id` vacíos.

Pendiente: el paso que APLICA el manifiesto (inyectar con `mcap_inject.py`, rellenar `video_topic`
vacío desde el canal de video del archivo, subir a un prefijo nuevo `fixed-full/`). Nada de esto
escribe aún en GCS/MinIO; hace falta aprobación explícita.

### Actualización (dry-run real de `apply_manifest.py`, 2026-11-01)
- Corte limpio [V]: toda parte subida a `entrada/` desde 2026-11-01T06:22Z TRAE los registros (88 de
  88 en la carpeta `01-11-2026`); ninguna de las 611 anteriores los trae. La etapa posterior ya no los
  descarta. [?] no se verificó la causa, solo el corte.
- Plan (manifiestos de 328 grupos): 611 partes por reparar (796.6 GB), 93 ya completas, 2 con
  manifiesto desfasado (`stale_manifest`: llegaron después de armarlo; no se tocan, hay que
  regenerar). `entrada/` crece: regenerar manifiestos (`build_manifest.py`, ~10 min) antes de aplicar.
- Corrección: faltan `split_info` en 60 partes (26 sin ningún registro + 34 que traen otros pero no
  `split_info`), no 26. 1 `_report.json` por corrida: `--only` lo sobrescribe.
- `apply_manifest.py` (dry-run hecho; `--apply` NO ejecutado). 30 tests sin red.
- Aclaración del usuario: `split_info` solo lo escribe el proceso de corte, que se activa solo para
  sesiones de más de 15 minutos. Que falte en las sesiones cortas es NORMAL (no es un hueco); las 60
  partes sin `split_info` del manifiesto no se corrigen.
- Fase 1 HECHA (aprobada por el usuario): grupo `20260716_015905_9c95e8d1` (3 partes, 3.4 GB) →
  `gs://nurvai-mind/tmp/recovery/fixed-full/20260716_015905_9c95e8d1/`. [V] Releído desde GCS: mismos
  mensajes (hash de topic+log_time+datos), canales y chunks que el original (que no cambió); los 6
  registros son idénticos a los del entregable de MinIO; copia +5.6 KB. Tiempo desde la máquina local
  con `--jobs 2`: 146 s y 154 s por parte de 1.7 GB, 156 s en total. La VM no está medida. `nproc`
  de la VM = 4.
- Fase 1b HECHA (aprobada): grupo viejo `20260714_183013_116af271` (3 partes, 3.2 GB) → `fixed-full/`.
  [V] releído desde GCS: mensajes (hash), canales y chunks idénticos al original; `split_info` igual al
  de MinIO; `perception_describe_task` igual al `task_context.json` (con `video_topic` =
  `/camera/image/compressed` tomado del archivo); `provisional: "true"`; `device` 4c41d14b…. 152 s con
  `--jobs 2` desde la máquina local. Con esto `fixed-full/` tiene 2 grupos (6 partes).
- Fase 3 (hecha, sin escribir en GCS): código + `manifest/` copiados a la VM en
  `~/restore/fixfull/` (directorio NUEVO; lo anterior en `~/restore/` no se tocó). Python del venv de la
  VM: `~/restore/venv/bin/python` (mcap 1.6.0, py 3.13). Cuenta de servicio de la VM:
  `395213807997-compute@developer.gserviceaccount.com`. 4 núcleos, 182 GB libres. El bucket está
  montado en `~/nurvai-mind` (gcsfuse, rw: usarlo SOLO para leer). Dry-run en la VM (6 min 41 s) =
  mismo plan que en local: 605 por reparar (786.8 GB), 100 completas, 6 ya existen (los 2 grupos de
  prueba). Falta: prueba corta con `--apply` en la VM y el lote.
- Prueba en la VM HECHA (la ejecutó el usuario): grupo `20260714_172657_0f3b8cdd` (3 partes, 3.0 GB),
  `--jobs 2`, SIN `--mount-root`: 28.5 s en total (desde la máquina local eran ~150 s por 3 GB).
  [V] releído desde GCS: mensajes (hash), canales y chunks idénticos; `split_info`==MinIO;
  `perception_describe_task`==task_context; `provisional: "true"`. `fixed-full/` = 3 grupos, 9 partes.
  Comando: `cd ~/restore/fixfull && ~/restore/venv/bin/python apply_manifest.py --manifest-dir
  manifest --gcs-prefix gs://nurvai-mind/entrada --out-prefix gs://nurvai-mind/tmp/recovery/fixed-full
  --workdir ~/restore/fixfull/wd [--only G] [--jobs N] [--apply]`.
- LOTE HECHO en la VM (2026-11-01, 86 min, `--jobs 4`): resumen del usuario `restored 599, exists 6,
  complete 100, failed 3`. Fallos: (a) grupo `20260717_210431_fe0088a7`: su `_0` existe en
  `entrada/<g>/<g>_0.mcap` Y en `entrada/<g>/deliverables/<g>_0.mcap` (2 bytes de diferencia); mi
  `group_parts` los trataba como la misma parte (mismo destino y carpeta de trabajo) y se pisaron.
  Corregido: para ese grupo solo valen las de `deliverables/` (regla heredada del script viejo); la
  normal queda ignorada. (b) `20260715_013202_7989704b_0`: falló la subida (`gcloud cp` rc=1, motivo no
  guardado; ahora el reporte incluye stderr); el destino no existía. Quedan 2 partes por reparar:
  `…fe0088a7_0` (desde deliverables/) y `…7989704b_0`; script corregido ya copiado a la VM (md5 igual).
- Verificado [V] desde local: 608 partes con copia en `fixed-full/` traen los registros esperados
  (por índice), +4.7–5.7 KB cada una; contenido (mensajes por hash, canales, chunks, registros ==
  manifiesto) en 3 muestras: entregable vacío, completo y parcial con describe_task del entregable.
- Repetición en la VM (ejecutada por el usuario): `restored 2` (`…7989704b_0` y `…fe0088a7_0` desde
  `deliverables/`). [V] contenido de ambas releído desde GCS: hash de mensajes, canales y chunks
  idénticos al original, 6 registros == manifiesto. ESTADO FINAL: `fixed-full/` tiene 610 objetos y
  las 610 partes con manifiesto que faltaban traen los registros (por índice); las otras 100 ya venían
  completas de `entrada/` (sin copia a propósito). 4+1 archivos sin patrón/ignorados no se tocaron.
  Pendiente FUERA de este plan: qué hacer con `fixed-full/` (reemplazar `entrada/` no se hizo; sin
  versionado + watcher). Causa de la falla de subida de `7989704b_0`: no se supo (al repetir, subió).

## 11. Batch (2026-11-01)
Decisión del usuario: la carpeta se conserva. Siguiente paso: generar un batch con TODAS las partes
arregladas (`fixed-full/`, 610) y las 100 que ya estaban bien en `entrada/`. Lista en
`batch_candidates.json` (710 partes, 330 grupos, 922.9 GB; 5 archivos sin patrón/ignorados fuera).
Cómo se genera un batch lo sabe la sesión **`organize`**; se le preguntó (formato, prefijo,
nombres, validación, duplicados con `entrada/`). Sin respuesta aún. No escribir nada hasta tenerla y
tener aprobación del usuario.
- Respuesta de `organize` [de su sesión, no verificada por mí]: el batch es de COPIAS (no referencias).
  Lo escribe a mano `annotai/export_batch_remote.py` (`--dest gs://nurvai-mind/entrega/<batch>`,
  `--metadata`, `--calibration-file`, `--clips`, `--jobs`), que hoy solo lista `entrada/**` (no acepta
  lista de URLs: habría que modificarlo para leer `batch_candidates.json`). Una carpeta por clip
  (`<dest>/<stem>/{stem.mcap, _annotations.json, _metadata.json, calibración…}`, `manifest.jsonl` por
  `clip_id`=stem: dos fuentes con el mismo stem se pisan). Exige `_annotations.json` en
  `annotated/<misma subcarpeta que en entrada>/<stem>_annotations.json` (lo escribe el watcher), un
  metadata JSON con campos obligatorios, y NO lee los registros de calibración de las copias (usa un
  `--calibration-file` único y marca `calibration_placeholder`). sha256 queda null. Hay que preguntar al
  usuario antes de escribir en `entrega/` o en el bucket del vendor.
- Cobertura de anotaciones [V, lectura de `annotated/`]: de las 710 partes del batch, 509 tienen su
  `_annotations.json` en la ruta exacta (todas de `fixed-full`), 201 NO (101 de `fixed-full`, 100 de
  `entrada`).
- Decisiones del usuario para el batch: (1) solo las partes con `_annotations.json` en la ruta exacta
  (509) y EXCLUIR lo ya entregado en `entrega/batch-2026-10-28-tb` (7 clips: `…210431_9ba558b5_0`,
  `…a865b728_0`, `…e8447918_0`, `…ec487554_0`, `20260807_031418_4c894ef6_0` y los dos sueltos de agosto
  `20260821_191101_1e4d631f`, `…191121_1650341a`). Resultado: 504 clips, 252 grupos, 647.3 GB, TODOS de
  `fixed-full` (las 100 de `entrada` no tienen anotación) → `batch_2026-11-01_clips.json`.
  (2) Calibración: la `batch` para todos; el script exportador debe generar el archivo de calibración A
  PARTIR del registro `calibration_json` del `.mcap` (hoy NO lo hace: usa `--calibration-file`; hay que
  adaptarlo, lo conoce `organize`). (3) Metadata de clip (`export_batch_remote.py --metadata`): campos
  constantes (`device_model`, `mount`, `stabilization`, `native_resolution`, `task_domain`, `flags`) y
  variables (`worker_id`, `site_id`, `setting`, `site_description`, `gloves`, `task_category`); pendiente
  que el usuario diga los valores. (4) Nombre: `batch-YYYY-MM-DD`.
- Decisiones (2026-11-01, noche): el batch se genera EN ESTA carpeta (no en `annotai`); se pidió a
  `organize` que entregue `export_batch_remote.py` y lo que falte (sin modificarlo). `setting` =
  `in_situ` para todos. `site_id`/`site_description`/`task_category` salen del PARTNER, que se obtiene del
  CSV `mapeo_rutas_minio-a.csv` (grupo = última parte de `ruta_minio_a`); verificado: los 252 grupos del
  batch tienen partner único, todos `PACKAGE SOLUTIONS`. `session_id` = nombre del archivo (interpretado:
  el grupo, sin `_N`; por confirmar). `partners.json` (se va llenando; `confirmado: true` cuando sea el valor
  definitivo) + `metadata_recovery/build_batch_metadata.py` (falla y añade esqueleto si falta un partner).
  `PACKAGE SOLUTIONS` está pre-llenado con los valores de `batch-2026-10-28-tb` (SIN CONFIRMAR;
  `worker_id` y `gloves` no los dio el usuario).
- Entrega de `organize` (sin escribir nada): copia de solo lectura del exportador en
  `/home/pkarc/nurvai/annotai_export_snapshot_2026-11-01/` (`export_batch_remote.py`, `export_batch.py`,
  `build_schema_validation_deliverable.py`, `fix_mcap_schemas.py`, tests). Hallazgos relevantes [V, leyendo
  el código y nuestros registros]: (1) el exportador saca `device_id` de `split_info.device_id`/
  `recording_device_id`, y NUESTRO `split_info` no lo trae (tiene id, session_id, segment_index,
  total_segments, start/end_offset_s, source_filename): habría que leerlo del registro `device` o de
  `calibration_selection`; si no, usa el dummy `00000000` y marca `calibration_placeholder`. (2) Nuestro
  `calibration_json` (batch) SÍ tiene la forma que espera `_calibration_json` (intrinsics fx/fy/cx/cy/
  distortion/image_size y extrinsics.timeshift_cam_imu_sec). (3) El sidecar fija `intrinsics_scope:
  "device"` y `camera_imu_time_offset_status: "measured"`: con calibración batch/provisional no son
  ciertos (lo señaló `organize`). (4) `sha256` queda null (DEL-04 del QC fallaría). (5) `main()` solo
  captura `ClipError`; cualquier otra excepción aborta antes de escribir `manifest.jsonl`. (6) El
  manifest se escribe solo al final y sobrescribe. (7) ruta de anotación = `annotated/<subcarpeta de
  entrada>/<stem>_annotations.json`: para `fixed-full/` hay que pasar la URL exacta por clip. (8)
  ffprobe existe en local (6.1.1) y en la VM (7.1.5); `mcap-protobuf-support` NO está instalado en ninguno
  (local ni venv de la VM: solo `mcap` 1.6.0). (9) QC (`nurvai_qc_validate.py`) es de archivos locales,
  etapa aparte.
- Decisiones del usuario (batch, ronda 3): `site_id` = código del partner (PACKAGE SOLUTIONS = `PACKSOL`,
  lo corrigió el usuario; se da a medida que aparecen partners). `task_category` = "Labeling".
  `site_description` = descripción generalizada por partner (generada a partir de los
  task_description de sus grupos; por revisar). `worker_id` se asigna por (partner, device): mapa
  `workers` {8 hex del device_id: worker_id} dentro de `partners.json`. `gloves` por partner
  (PACKAGE SOLUTIONS = false). Sidecar: `intrinsics_scope: "batch"` y `camera_imu_time_offset_status:
  "provisional"`. `sha256` SÍ debe ir en el manifest; el script se ejecutará DESDE LA VM. `session_id` =
  nombre sin `_N` (confirmado). Devices en el batch (clips): 4c41d14b 312, cc20f0c1 92, 0a53e638 63,
  536ab859 26, 6298ed1b 11 (este último = worker "023" en el batch anterior, sin confirmar).
  Pendiente: worker_id de 4 devices y confirmar descripción; luego escribir el exportador (aquí) y probarlo
  con 3-5 clips en un destino de prueba.
- Decisiones (ronda 4): `worker_id` = `<site_id>_W001`… por partner, generados por `build_batch_metadata.py`
  (orden por device_tag ascendente; PACKAGE SOLUTIONS: 0a53e638=W001, 4c41d14b=W002, 536ab859=W003,
  6298ed1b=W004, cc20f0c1=W005; el "023" del batch anterior se descartó). Flag del manifest:
  `batch_calibration` (no `calibration_placeholder`): calibración batch provisional, "funciona pero no es la
  ideal; se corregirá cuando estén las calibraciones correctas". `partners.json` quedó `confirmado: true`.
- Exportador propio HECHO: `metadata_recovery/export_clips.py` (+ `test_export_clips.py`; 44 tests en
  total, sin red). Derivado de `export_batch_remote.py` con: URL exacta por clip, `device_id`/calibración
  leídos de los registros del propio `.mcap` (sin dummies), `session_id` = stem sin `_N`, `device_id` de
  sidecar/archivo de calibración = 8 hex (como `batch-2026-10-28-tb`; ojo: ese batch usaba como session_id
  solo `a865b728`, ahora es `20260717_210431_a865b728` por decisión del usuario), sidecar con
  `intrinsics_scope: "batch"`/`camera_imu_time_offset_status: "provisional"`, `sha256` calculado, MD5
  origen==destino, no sobrescribe, reanudable, manifest incremental. Parsea el protobuf del video a mano
  (validado contra `mcap_protobuf`: 127/127 frames idénticos en una parte real). Dry-run REAL (solo
  lectura, 3 clips, ~10 s): fps 30.0, 1920x1080, duración coincide con `split_info` (4.23 vs 4.20 s; 9.27 vs
  9.24 s). Necesita solo `mcap` + `ffprobe` (los dos están en la VM). Probar en la VM con 3-5 clips a
  `entrega/batch-2026-11-01-prueba/` (hay que borrarlo después).
- `session_id` (aclaración del usuario): se deja el LARGO, igual al nombre del archivo sin `_N` (p. ej.
  `20260717_210431_a865b728`), porque es el mismo valor que escribe el split (`split_info.session_id`) y es
  como se sabe si dos `.mcap` pertenecen a la misma sesión. Ya implementado así en `export_clips.py`.
- Revisión de completitud (2026-11-01, solo lectura): se compararon, por grupo, las partes en `entrada/`
  de GCS con los entregables de MinIO (`_pulsar_out/deliverables/`). 324 de 330 grupos tienen exactamente
  las mismas partes. 6 grupos tienen MENOS partes en GCS que en MinIO, y esas partes no existen en NINGÚN
  prefijo de `nurvai-mind` (búsqueda en todo el bucket): `20260715_012847_5b721115` (falta `_1`),
  `20260715_013458_e276b897` (solo `_0`; faltan `_1`,`_2`), `20260715_013514_43636de4` (solo `_2`),
  `20260715_013514_ef88a96f` (solo `_2`), `20260715_013606_11e929da` (solo `_1`; falta `_0`),
  `20260716_023116_b291629e` (falta `_2`; llegó el 2026-11-01 09:25-09:31Z, quizá incompleto en tránsito;
  NO está en el batch). 5 de esos grupos están en el batch (7 clips presentes; 8 partes ausentes). Causa
  de la ausencia: DESCONOCIDA. Además, `total_segments` de `split_info` == partes en MinIO en los 204
  grupos del batch que lo traen (48 son sesiones cortas, sin split_info). Y 28 grupos del batch dejan
  fuera alguna parte por: 28 partes sin anotación, 3 ya entregadas, 8 no están en GCS.
- Decisión del usuario: los 5 grupos incompletos en GCS (7 clips) se SACAN de este batch y van en otro cuando
  estén completos. Registro: `batch_2026-11-01_excluidos.json` (grupos con motivo + filas de los 7 clips).
  `batch_2026-11-01_clips.json` ahora tiene 497 clips, 247 grupos, 639.8 GB; `batch_metadata.json`
  regenerado (497 clips; workers W001 63, W002 305, W003 26, W004 11, W005 92). Además el exportador guarda
  un RESUMEN INTERNO (no se sube al destino): `<workdir>/summary.json` con total de horas de video
  (suma de `duration_sec` del manifest), clips, grupos, GB, sha256 y desgloses por worker/fecha/site; en el
  dry-run solo se imprime. 46 tests.
- PRUEBA del exportador en la VM HECHA (la ejecutó el usuario; dry-run + `--apply`, 4 clips, 19.4 s, 0.3 GB,
  `--jobs 4`) → `gs://nurvai-mind/entrega/batch-2026-11-01-prueba/` (PREFIJO DE PRUEBA: hay que borrarlo
  cuando el usuario lo autorice; no se ha borrado). [V] releído desde GCS: 4 carpetas con .mcap + sidecar +
  anotaciones + 2 archivos de calibración, y `manifest.jsonl` (4 filas); `sha256` del manifest == sha256 del
  archivo copiado; MD5 y tamaño origen == destino; anotaciones == original salvo el `metadata.clip_id` que
  se añade; `calibration_full` == registro `calibration_json` del .mcap; archivo plano == esquema derivado
  (`kannala_brandt`, 1920x1080); sidecar: scope `batch`, offset_status `provisional`, device 8 hex, session_id
  largo, fps ~30, workers y site del metadata del batch. `summary.json` en la VM: 0.033 h (119.56 s).
  No probado: rendimiento con archivos grandes (los 4 clips son de 4-95 s) ni el QC de `organize`.
- Prueba con clip grande en la VM (usuario): `20260715_011422_a686f5b2_0` (1.5 GB = mediana del batch; 371 de
  497 clips pesan >1 GB), `--jobs 1 --apply`: 22 s en total (incluye sondeo por rangos, copia server-side,
  MD5 y sha256 leyendo el archivo entero). [V] releído: MD5/tamaño origen==destino; sha256 del manifest ==
  sha256 releído del destino; manifest con 5 filas. Estimación SIN medir con jobs>1: 640 GB / 1.5 GB ≈ 427
  clips × 22 s ≈ 2.6 h en serie. Bug cosmético corregido: el mensaje final contaba "5/1" (acumulado/filtrado).
- BORRADO (aprobado por el usuario) `gs://nurvai-mind/entrega/batch-2026-11-01-prueba/` (26 objetos, 1.64 GiB: 5
  clips de prueba + manifest). Antes se listó el contenido; `batch-2026-10-28-tb` quedó intacto (36
  objetos: 7 clips x 5 + manifest). El destino REAL del batch será `gs://nurvai-mind/entrega/batch-2026-11-01`
  (confirmado por el usuario), con workdir NUEVO en la VM (`~/restore/fixfull/export-wd`).
- Para verificar en Foxglove (pedido del usuario; verificado por el usuario y BORRADO después): `verificacion_foxglove/` contenía copias arregladas REALES
  (`20260716_015905_9c95e8d1_2`, `20260714_183013_116af271_2`) y sus originales en `verificacion_foxglove/original/`
  (descargados de `fixed-full/` y `entrada/`; local, no se sube). Los demás archivos descargados para
  verificar se borraron al terminar cada comprobación; en `/tmp/tmp.jkdpOzxMaE/` quedan 2 originales y 2 `out_*`
  de las PRUEBAS tempranas con valores de relleno (NO usar `out_*`: metadata falsa).
- LOTE REAL TERMINADO (2026-11-01, VM, `--jobs 3`, 68 min 28 s): `gs://nurvai-mind/entrega/batch-2026-11-01/`
  497/497 clips, 639.8 GB, 97.712 h de video (351764.37 s). Resumen interno en la VM:
  `~/restore/fixfull/export-wd/summary.json` (no se sube). [V, releído desde aquí]: 497 carpetas con los 5
  archivos cada una y `manifest.jsonl` (497 filas, ids únicos == lista del batch, ordenado, sha256 en las 497,
  flag `batch_calibration` en todas, suma de duraciones = la de la VM); MD5 y tamaño de los 497 `.mcap`
  == origen en `fixed-full/`; sha256 re-calculado leyendo el destino == manifest en 3 clips al azar; 497
  sidecars == metadata del batch (worker/site/gloves/setting; scope `batch`, status `provisional`; 1920x1080;
  fps 29.997-30.002; sensores rgb+imu; device_id 8 hex); 497 anotaciones == original salvo `metadata.clip_id`.
  NO verificado: sha256 de los otros 494 (solo MD5 contra el origen), lectores externos/QC, aceptación del
  cliente. Aún no copiado al bucket del vendor (`mind-vendor-nurvai/nurvai-delivery/`): requiere aprobación
  aparte. Los 7 clips de los 5 grupos incompletos están en `batch_2026-11-01_excluidos.json` para otro batch.
- Decisión del usuario: el batch se queda con UNA carpeta POR CLIP (como el ejemplo del cliente y `batch-2026-10-28-tb`);
  no se agrupa por sesión. Basta con que el sidecar (y el manifest) lleven `session_id` (largo = nombre sin `_N`);
  verificado en los 497 sidecars y en las 497 filas del manifest.
- Revisión de novedades (2026-11-01, tras el lote; solo lectura): `entrada/` sigue en 715 `.mcap` (0 partes
  nuevas). `annotated/` pasó de 512 a 542 anotaciones: 30 partes que ya existían en `fixed-full/` y NO estaban
  en el batch ahora tienen anotación y forman 9 grupos COMPLETOS (todas sus partes anotadas y completas vs
  MinIO), 40.6 GB, todos PACKAGE SOLUTIONS / device 4c41d14b (W002): `20260716_015908_bb3bc0e7` (4),
  `…020006_9cf8312d` (4), `…020019_c8e0569e` (3), `…020051_66f6e8ff` (2), `…020202_48d451a1` (5),
  `…020214_962b6ab0` (2), `…020228_c2c10792` (2), `…020313_8d57bbe9` (4), `…020411_98c1197b` (4). Siguen
  sin anotación 171 partes (el watcher de la VM las va anotando). Los 5 grupos excluidos siguen incompletos en
  GCS. Candidatas en `/tmp/.mdf_cand_new.json` (temporal). NO añadidas al batch: pendiente decisión del usuario.
- DECISIÓN del usuario: añadir al batch las partes que se anotaron después (opción 1). Lista actualizada
  (2026-11-01, tras renovar `gcloud auth login`): 31 clips nuevos en 10 grupos (42.2 GB, todos `fixed-full`,
  grupos completos en GCS, todos PACKSOL_W002), +`20260716_020412_89ef0a3d` (1). `batch_2026-11-01_clips.json`
  pasa de 497 a 528 clips (copia de la versión de 497 en `batch_2026-11-01_clips.497.json`);
  `batch_metadata.json` regenerado (528). Dry-run local de 3 nuevos OK (30 fps, 899.67-900 s). Para aplicarlo:
  mismo comando del lote en la VM, MISMO workdir `export-wd` y dest (reanuda: solo procesa los 31 y reescribe
  `manifest.jsonl` con 528 filas y `summary.json` acumulado). Respaldar antes `summary.json`/`results.jsonl`
  (97.712 h, 497 clips). Sin ejecutar aún.
- LOTE ACTUALIZADO (VM, 31 clips nuevos, 4 min 55 s, `--jobs 3`): `entrega/batch-2026-11-01/` = 528/528 clips,
  682.1 GB, 104.097 h de video (374749.34 s) [V]. Verificado desde aquí: 528 carpetas con 5 archivos
  (2641 objetos = 528x5 + manifest); MD5 y tamaño de los 528 `.mcap` == origen; manifest de 528 filas (ids
  únicos == lista, ordenado, sha256 64 hex en todas, flag `batch_calibration`, suma de duraciones == VM);
  528 sidecars == metadata del batch; 528 anotaciones == original salvo `clip_id`; sha256 re-calculado del
  destino == manifest en 2 clips nuevos al azar (antes: 3 de los 497). Workers: W001 63, W002 336, W003 26,
  W004 11, W005 92. Respaldos en la VM (`export-wd/`): `summary-497.json`, `results-497.jsonl`,
  `manifest-497.jsonl`. SIGUE sin copiarse al bucket del vendor (requiere aprobación aparte). Pendientes para
  otro batch: 7 clips de 5 grupos incompletos (`batch_2026-11-01_excluidos.json`) y ~170 partes sin anotación.
- COPIA AL VENDOR HECHA (aprobada por el usuario): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-11-01/`
  (comando: `gcloud storage cp -r --no-clobber gs://nurvai-mind/entrega/batch-2026-11-01
  gs://mind-vendor-nurvai/nurvai-delivery/`, ~2 min con arranque; copia server-side, 66.9 GiB/s). [V] 2641 objetos
  == origen (0 faltan, 0 sobran), tamaño + MD5 + CRC32C idénticos en los 2641; 528 carpetas + manifest en la raíz;
  682.1 GB; `batch-2026-10-28-tb` del vendor intacto (36 objetos). NO verificado: que el bucket del vendor esté en la
  misma región (mi cuenta no puede consultarlo: `storage.buckets.get` denegado; el usuario dice que sí), ni que el
  cliente haya recibido/aceptado el batch.

## 12. Renombre del proyecto (2026-11-01)
La carpeta pasa de `mind-data-fix` a **`mind-batch-delivery`** (decisión del usuario: ya no es solo
recuperar/arreglar sino también preparar y entregar batches). Qué cambia: (a) el `.venv` hay que RECREARLO
(sus scripts llevan la ruta absoluta vieja): `python3 -m venv .venv && .venv/bin/pip install -r
requirements.txt`; (b) el historial/memoria de Claude Code va atado a la ruta, así que una sesión nueva no
ve el de la anterior (este `CLAUDE.md` y `CONTEXTO.md` sí viajan con la carpeta); (c) la VM no cambia
(`~/restore/fixfull/`); (d) mensajes antiguos a otras sesiones citan la ruta vieja
(`/home/pkarc/nurvai/mind-data-fix/…`). Código aún en `metadata_recovery/` (nombre histórico; renombrarlo
tocaría `pytest.ini`). Archivos históricos: `batch_candidates.json` (710 partes, etapa anterior) y
`batch_2026-11-01_clips.497.json` (versión previa del batch).
- Renombre HECHO (por Claude, a pedido del usuario): `mv /home/pkarc/nurvai/mind-data-fix
  /home/pkarc/nurvai/mind-batch-delivery`; `.venv` recreado (mcap 1.6.0, pytest 9.2.0; el `.venv` anterior
  también tenía instaladas `mcap-protobuf-support`/`protobuf`/`foxglove-schemas-protobuf` solo para validar el
  parser de video; ya no están y no hacen falta). 46 tests pasan en la ruta nueva.

## 13. Revisión para un nuevo batch (2026-11-03, solo lectura)
`entrada/` sigue en 715 `.mcap` (0 partes nuevas desde el 01-nov); `annotated/` pasó de 543 a 681 anotaciones.
Ya entregadas: 533 partes (batch-2026-11-01 + batch-2026-10-28-tb). Restantes: 177 partes, 92 grupos, 232.3 GB:
- **LISTAS: 136 partes, 65 grupos, 173.2 GB** (anotadas, grupo completo en GCS == MinIO, con metadata, partner
  único en el CSV): 40 en `fixed-full/` y 96 que YA TRAÍAN la metadata de origen (nativas de `entrada/`, llegaron
  después del corte 06:22Z del 01-nov y ya fueron anotadas). Todas PACKAGE SOLUTIONS; devices 4c41d14b (85) y
  536ab859 (51), ambos con worker (W002, W003): no hay devices nuevos. Muestra de 6 nativas: calibration_json
  == batch, device == manifiesto, mode batch/provisional false, con split_info.
- Esperando anotación: 32 partes, 24 grupos, 48.4 GB. Grupos incompletos en GCS: 9 partes en 6 grupos (los 5 ya
  excluidos + `20260716_023116_b291629e`), 10.7 GB. Sin metadata y sin copia: 0. Sin partner: 0.
- 3 sesiones quedarían partidas (parte lista + parte aún sin anotación). 62 de los 65 grupos listos lo están al 100 %.
- Archivos: `nuevo_batch_candidatos.json` (136, formato de `batch_*_clips.json`) y `nuevo_batch_pendientes.json`
  (41, con motivo). Sin añadir nada a ningún bucket. Pendiente decisión del usuario.
- DECISIÓN del usuario (2026-11-03): NO se entregan sesiones PARCIALES. Una sesión (grupo) entra a un batch solo
  si, tras añadirla, todas sus partes (las de MinIO) están entregadas. AVISO/CORRECCIÓN: el usuario no recordaba
  haber permitido lo contrario; yo había interpretado "solo las 509" (las partes con anotación) como permitir
  sesiones a medias, sin preguntarlo explícitamente. Efecto: `batch-2026-11-01` (ya copiado al vendor) tiene 21 de
  257 sesiones INCOMPLETAS (30 de 528 clips): les faltan 29 partes, 28 siguen sin anotación y 1 ya está anotada
  (va en el nuevo batch). Seguimiento en `sesiones_entregadas_incompletas.json`.
- Nuevo batch (regla estricta): `nuevo_batch_candidatos.json` = 133 clips, 62 grupos, 170.2 GB (1 clip completa una
  sesión ya entregada); 3 clips retenidos (sesión con otra parte sin anotar) pasan a `nuevo_batch_pendientes.json`.
  La lista previa de 136 quedó en `nuevo_batch_candidatos.136.json`.
- ERROR PROPIO RECONOCIDO (2026-11-03): entregué sesiones incompletas (ver arriba). El usuario pide darles PRIORIDAD
  a los 30 clips afectados y, si es posible, ARREGLAR lo entregado: añadir las partes que faltan y actualizar los
  manifest (de `entrega/batch-2026-11-01/` y de su copia en el vendor). Cualquier escritura en `entrega/` o en
  `mind-vendor-nurvai` requiere aprobación explícita en su momento.
- DIAGNÓSTICO [V, lectura de logs]: las 32 partes sin anotación en `entrada/` NO están en cola: el watcher
  (`nurvai-watcher.service` en la VM) las procesó y la receta FALLÓ: 31 con `429 RESOURCE_EXHAUSTED` de Vertex y 1
  con `504 DEADLINE_EXCEEDED`. 28 grabadas el 2026-07-13 y 4 el 2026-07-16; 28 de ellas pertenecen a sesiones ya
  entregadas incompletas (prioridad). Lista en `partes_a_reanotar.json`. No sé si el watcher reintenta solo (las
  fallidas del 30-oct siguen sin anotar). Se preguntó a `organize` (dueña de annotai) cómo reencolarlas; no se tocó el
  watcher ni la VM. Plan para completar lo entregado, cuando haya anotaciones: (1) lista de clips solo con las partes
  faltantes; (2) `export_clips.py` al MISMO destino y workdir (reanuda: añade carpetas y reescribe `manifest.jsonl`
  acumulado); (3) copiar al vendor las carpetas nuevas y sobrescribir su `manifest.jsonl` (avisar al cliente);
  (4) releer y verificar. La 1 parte ya anotada (`20260716_020412_89ef0a3d_1`) completa una sesión ya.
- Respuesta de `organize` sobre reintentar la anotación (leída de `watch_inbox.py`; NO verificó la VM): el estado del
  watcher está en `gs://nurvai-mind/annotated/.watcher_state.json` (clave = ruta del .mcap relativa a `entrada/`); un clip
  `failed` no se reintenta solo (se agotaron `--clip-retries`) salvo con `--retry-failed` (reintenta TODOS los failed) o si
  cambia size/mtime del .mcap. Vía recomendada (B): PARAR el servicio, quitar del estado exactamente esas claves, subirlo,
  bajar la concurrencia y arrancar; el watcher las procesa solo. NO borrar el state entero (reprocesaría/baselinearía todo
  `entrada/`: coste enorme), NO tocar `entrada/`, NO editar el state con el servicio vivo, NO 2º watcher (hay lock).
  Causa: 429 = cuota/capacidad de Vertex; `organize` recomienda `ETAPA2_MAX_WORKERS` 1-2 antes de reencolar y probar 2-3 clips.
- Verificado [V] por mí (solo lectura): el state tiene 719 claves (685 done, 34 failed: las 32 + `fe0088a7/post/…/recording.mcap`
  y `electronic_assembly.mcap`, que no son clips del batch); las 32 claves existen. La VM corre el watcher con
  `ETAPA2_MAX_WORKERS=9`, `GEMINI_BACKEND=vertex`, `GEMINI_TIMEOUT_S=180` (la combinación que `organize` documenta que da 429/504),
  `TimeoutStopSec=600`; ESTÁ INACTIVO (último evento OK el 2026-11-02 08:17, carga ~0.2). Preparado en local, SIN subir:
  `reanotacion/` con `state_original_2026-11-03.json` (copia), `state_sin_3.json` (prueba), `state_sin_28.json`
  (prioritarias), `state_sin_32.json` (todas) y `claves.json`. Nada ejecutado en la VM ni en el bucket.
- CORRECCIÓN (2026-11-03): el error FINAL de las 32 partes fallidas en el watcher es `429 RESOURCE_EXHAUSTED` en 28 y
  `504 DEADLINE_EXCEEDED` ("Deadline expired before operation could complete") en 4 (`20260716_015439_19f44449_3`,
  `20260713_170543_22396f2d_1`, `…68882c0c_0`, `20260713_182449_3305a745_0`), NO 31/1 como se dijo antes (esa cifra
  salía de buscar "429" en cualquier parte del log; 22 de los 32 logs contienen líneas de ambos errores). Fechas del
  fallo (`updated_at` del state): 28 el 2026-10-30, 3 el 2026-11-01 y 1 el 2026-11-02 (la presión de Vertex no fue solo
  de un día). Tiempo de receta antes de fallar: 484-1637 s (mediana 773 s).
- ESTADO DEL WATCHER CAMBIÓ (2026-11-03 ~17:00Z) [V, lectura]: llegaron 118 partes NUEVAS a `entrada/03-11-2026/` (74
  grupos, 147.3 GB, todas grabadas el 2026-07-27; `entrada/` pasa de 715 a 833 `.mcap`) y el watcher las está procesando AHORA
  (88 done + 6 failed de 94 vistas; última actividad 17:01Z; cada clip 2-8 min con 9 workers). Respaldo del estado hecho (aprobado):
  `gs://nurvai-mind/tmp/watcher_state_backup_2026-11-03.json` (md5 == objeto vivo en ese instante; copia local
  `reanotacion/state_vivo_2026-11-03.json`, 813 claves: 773 done, 40 failed = las 32 + 6 nuevas de 03-11 + 2 no-clips). Mis
  archivos `state_sin_*.json` quedaron OBSOLETOS (partían de una copia vieja de 719 claves) y se borraron: en su lugar
  `reanotacion/quitar_claves.py` edita el estado VIVO tras parar el servicio (aborta si alguna clave no está 'failed';
  dry-run por defecto; deja `.bak`). NO se ha parado el servicio ni escrito nada en `annotated/`. Esperar a que quede inactivo.
- REANOTACIÓN, fase 1 (2026-11-03, ejecutada por el usuario en la VM; yo solo leí): el `stop` tardó los 600 s de
  `TimeoutStopSec` porque `watch_inbox.py` NO atiende SIGTERM (siguió procesando clips) y systemd lo mató con SIGKILL a las
  19:02:59Z. Se aplicó `reanotacion/quitar_claves.py --grupo 3 --apply` (respaldo `.bak` en `~/restore/fixfull/reanotacion/`),
  se creó el drop-in `/etc/systemd/system/nurvai-watcher.service.d/override.conf` con `ETAPA2_MAX_WORKERS=2` (verificado: el
  servicio ve `=2`) y se arrancó a las 19:20:35Z. Prueba de 3 clips: `20260716_015439_19f44449_3` OK en 388 s (receta 374 s)
  y su `_annotations.json` existe [V]; el estado lo marca `done`. Faltaban `30f50492_1` y `1d97c739_0` (en curso).
  Con `ETAPA2_MAX_WORKERS=2` quedan por reprocesar 29 claves failed de la lista + 6 nuevas de 03-11. Para deshacer la
  concurrencia: borrar el override.conf y `daemon-reload`.
- REANOTACIÓN, resultado de la prueba (2026-11-03, 21:10Z) [V, lectura]: los 3 clips de prueba terminaron `done`:
  `19f44449_3` 388 s, `30f50492_1` 579 s, `1d97c739_0` 510 s (receta 374/540/459 s) con `ETAPA2_MAX_WORKERS=2`; sus
  `_annotations.json` existen. Desde el reinicio (19:20:35Z): 13 `OK`, 0 `FALLO`, 0 `429`, 0 `DEADLINE`. La cola de 03-11-2026
  sigue avanzando (`entrada/` ahora 859 `.mcap`; 19 partes sin clave en el estado, 26.3 GB). Quedan 35 claves 'failed' de la
  lista (29 originales + 6 nuevas de 03-11), 27 de ellas prioritarias (sesiones ya entregadas incompletas). Fase 2: nuevo modo
  `quitar_claves.py --grupo pendientes` (solo quita las que SIGAN failed; copiado a la VM, md5 igual). Parada del servicio: SIGTERM
  se ignora, así que hay que `systemctl stop` + SIGKILL poco después de que empiece un clip (loop: esperar "OK en|FALLO", dormir 25 s,
  kill) para perder <1 min de trabajo y no coincidir con la escritura del estado. Anotaciones de las 3 de la prueba completan `30f50492` y
  `1d97c739` (ahora con todas sus partes anotadas).
- REANOTACIÓN, fase 2 ARRANCADA (usuario, VM, 2026-11-03 21:56:54Z) [V, lectura]: servicio `active`, `ETAPA2_MAX_WORKERS=2`; el
  estado pasó de 844 a 814 claves (se quitaron exactamente las 35 'failed' de la lista; quedan failed solo los 2 no-clips
  `recording.mcap` y `electronic_assembly.mcap`); empezó por `01-11-2026/…022843_81930622_0` (21:57:54Z). Respaldos del estado en la
  VM: `~/restore/fixfull/reanotacion/watcher_state.json.bak-20261103T215644Z` (y el del 19:18:24Z). Cola esperada: 35 + las partes
  nuevas de 03-11-2026 aún sin procesar. Siguiente paso mío cuando haya anotaciones: lista de partes que faltan de las 21 sesiones
  entregadas incompletas → `export_clips.py` al mismo destino (reanuda) → manifest → copia al vendor (aprobación aparte).
- ORDEN DE LA COLA del watcher (2026-11-03 ~22:10Z) [V, cálculo sobre estado + `entrada/`]: procesa por ORDEN ALFABÉTICO de ruta
  (confirmado: tras reiniciar empezó por la primera de las 35). Cola = 53 partes sin clave: 25 en `03-11-2026/` (19 nuevas + 6
  reintentadas de 03-11) y 28 de carpeta plana (grabaciones antiguas, 27 prioritarias, posiciones 26-53). Como "03-11-2026" ordena
  ANTES que "2026071…", las prioritarias se procesan al FINAL y cualquier parte nueva que llegue a 03-11-2026 se les cuela delante
  (`entrada/` pasó de 859 a 864 en ~1 h). Estimación (no medida): ~3-4 h hasta empezar con las prioritarias; ~7 h en total.
- RIESGO DE INANICIÓN de las prioritarias (planteado por el usuario, 2026-11-03 22:40Z) [V, medición]: llegan ~6 partes/hora a
  `entrada/03-11-2026/` de forma sostenida desde las 07:09Z (153 hoy; media 1.26 GB; ninguna llegada en otras carpetas en 24 h); el
  watcher procesa ~8.6 clips/h con 2 workers (6 OK en 42 min). La cola de 03-11 se vacía a ~2.6/h neto (≥10 h) y cualquier carpeta
  de fecha nueva ordena antes que "2026071…", así que las 27 prioritarias (carpeta plana) pueden esperar muchas horas o no
  procesarse. Se preguntó a `organize`: flag/orden en `watch_inbox.py`, idea del directorio de staging con symlinks como WATCH_DIR
  (mismas claves), o parche. NO se ha tocado nada.
- RESPUESTA de `organize` sobre priorizar (leyó `watch_inbox.py`, probó symlinks en local; no ejecutó nada): el watcher ordena con
  `sorted(watch_dir.rglob("*.mcap"))` y cada barrido empieza desde el principio, así que "03-11-2026" < "04-11-2026" < "2026071…"
  pasa SIEMPRE antes. No hay flag de orden/prefijo. Solución validada: STAGING con directorios de grupo REALES y SYMLINKS A LOS .mcap
  (no a directorios; `rglob` no sigue symlinks a directorios), `WATCH_DIR=<staging>` en un override (reinicio), mismas claves del
  estado (`<grupo>/<stem>.mcap`), mismo ANNOTATED_DIR (lock y estado compartidos). Mientras dure, el watcher NO ve `entrada/` real
  (las de 03-11 esperan; no se pierden). Al terminar: quitar el override, `daemon-reload`, reiniciar. Alternativa (parche
  `--priority-file` en el repo de `organize`) NO hecha. Preparado por mí: `reanotacion/armar_staging.py` (dry-run por defecto; guardas;
  `--limpiar`) y `reanotacion/staging_claves.json` (28 claves planas pendientes: 27 prioritarias + `20260713_171454_1491d620_0`),
  ya copiados a la VM (md5 igual); el dry-run en la VM se ejecutó (solo lectura). VM: Python 3.13.5; staging en `/var/tmp/nurvai-staging`.
- STAGING ACTIVO (usuario, VM, 2026-11-03 23:09:40Z) [V, lectura]: `WATCH_DIR=/var/tmp/nurvai-staging` (override `watchdir.conf`, además de
  `override.conf` con `ETAPA2_MAX_WORKERS=2`), 28 `.mcap` visibles (enlaces a archivos reales). El primer `Procesando` fue de las prioritarias
  (`20260713_162927_a94316b3_0`). A las 23:22Z: 2 de 28 `done` (341 s y 371 s), 0 fallos, 0 429/504. El clip de 03-11 que estaba en curso al parar
  (`20260727_011853_593441a8_1`) se perdió y se reprocesará al volver a `entrada/`. Pendiente al terminar las 28: quitar `watchdir.conf`,
  `daemon-reload`, parar con SIGKILL tras un OK, arrancar, y `armar_staging.py --staging /var/tmp/nurvai-staging --limpiar --apply`.
- STAGING TERMINADO (2026-11-04 02:15:58Z) [V]: las 28 claves `done` (mediana 388 s, máx 837 s); 28 OK, 0 FALLO, 0 429, 0 DEADLINE desde
  el arranque del staging con `ETAPA2_MAX_WORKERS=2`. El watcher siguió viendo solo el staging ~15 h tras terminar (ocioso; las de 03-11
  esperaron): lección = vigilar y revertir en cuanto terminen. Pasos de reversa dados al usuario (quitar `watchdir.conf`, restart, `--limpiar`).
- CORRECCIÓN DE LO ENTREGADO, preparada (2026-11-04, solo local): las 29 partes que faltaban a las 21 sesiones entregadas incompletas YA tienen
  anotación (847 anotaciones en total); 43.4 GB, todas en `fixed-full/`. `completar_entregadas_clips.json` (29). `batch_2026-11-01_clips.json`
  pasa de 528 a 557 (copia previa `…clips.528.json`); `batch_metadata.json` regenerado (`…metadata.528.json` es la previa). Tras añadirlas, las
  21 sesiones quedan completas (entregadas + nuevas == MinIO). NADA subido: faltan aprobaciones para escribir en `entrega/` y en el vendor.
- COMPLETITUD DEL BATCH TRAS AÑADIR LAS 29 (2026-11-04, solo lectura, contra MinIO) [V]: 257 sesiones, 557 clips: las 257 tienen TODAS
  sus partes (entregadas — contando las 5 ya entregadas en `batch-2026-10-28-tb` — == entregables de MinIO), 0 incompletas, 0 huecos
  de índice; en las 209 sesiones con `split_info`, `total_segments` == partes entregadas (48 son sesiones cortas, sin split_info).
  Es la comprobación de "no entregar sesiones parciales"; NO dice que estén todas las sesiones existentes (otras siguen fuera del batch).
  Nota: la primera lectura de MinIO falló por DNS momentáneo (`minio-a.nurvai.lan`) y otra vez devolvió un grupo vacío; se repitió y
  se añadió un assert para que una lectura fallida no se confunda con "sin partes". Aún NO aplicada la corrección en `entrega/`.
- PRÓXIMO BATCH (cálculo 2026-11-04, solo lectura; regla estricta de sesiones completas; el usuario espera la respuesta del cliente sobre las 29
  partes faltantes antes de actuar) [V; duraciones medidas sondeando cada clip por rangos, 0 errores]: `proximo_batch_candidatos.json` =
  **246 clips, 117 sesiones, 47.27 h de video (170 167 s), 305.7 GB** (41 de `fixed-full`, 205 nativos de `entrada/` con metadata de origen;
  grabaciones 07-13: 1, 07-16: 138, 07-27: 107; devices 4c41d14b 114, 536ab859 59, cc20f0c1 42, 0a53e638 31 — todos con worker W002/W003/W005/
  W001, sin devices nuevos; 223 con `split_info`; todos con `calibration_json`). Los 29 faltantes: 6.47 h, 43.4 GB. Juntos: 275 clips, 53.73 h,
  349.1 GB. NO entran ahora: 21 partes en 16 grupos incompletos en GCS y 169 partes en 70 grupos con partes aún sin anotar (el watcher sigue
  trabajando). `proximo_batch_pendientes.json` y `proximo_batch_duraciones.json` guardan el detalle. `entrada/` ya tiene 1003 `.mcap`.
- CALIBRACIÓN POR CLIP (2026-12-07, local; nada subido): ya no es siempre la batch. Revisados 4 `.mcap` de
  `annotation-caption-action/grabaciones/` [V, solo lectura de Metadata]: 2 con `calibration_selection.mode=batch`
  (cc20f0c1) y 2 con `mode=device` (4c41d14b; `calibration_json` sin `calibration_type`, con `diagnostics`/`source`
  de Kalibr; `sync.timeshift_match=device`). Decisión del usuario: la del device es la calibración real (se hizo con
  la app, por eso la versión distinta) y vale también para clips imu3; no se excluyen. `export_clips.py` ahora
  decide POR CLIP (`calibration_mode`): batch -> scope `batch`, offset `provisional`, flag `batch_calibration`;
  device -> scope `device`, offset `measured` (si `timeshift_match == device`, si no `provisional`), sin flag;
  otro modo -> el clip falla. 48 tests. Esos `.mcap` traen `handtrack_segment` (no `split_info`) y se llaman
  `…-idN.mcap`: `CLIP_NAME_RE` NO los acepta aún (pendiente confirmar nombre/`session_id` con el usuario).
- NOMBRE `-idN` (2026-12-07, confirmado por el usuario): los `.mcap` nuevos se llaman `<fecha>_<hora>_<hex8>-idN.mcap`;
  `session_id` = el nombre sin el `-idN` (== `handtrack_segment.session_id`). `export_clips.py` acepta `_N` y `-idN`
  (`parse_clip_name`) y valida `session_id` contra `split_info` Y `handtrack_segment`. 49 tests.
- COMPLETITUD DE SESIÓN CON `-idN` (2026-12-07) [V, lectura de MinIO + 4 `.mcap` de `grabaciones/`]: los `-idN` son RECORTES cortos
  (75-118 s) de sesiones largas, no las partes `_N` de MinIO (p. ej. `f4d75a45-id0` = 75.6 s desde t0_ns 3883953723768; MinIO tiene
  `_0` y `_1` de ~1.2 GB, `split_info.total_segments=2`, 0-1789.7 s). `handtrack_segment` NO trae `total_segments`. El usuario
  confirma que NO hay información de cuántos `-idN` tiene cada sesión: la regla "no entregar sesiones parciales" NO se puede
  verificar para estos clips con los datos actuales (sigue vigente para los `_N`). No se inventó ninguna referencia. Posible
  chequeo parcial, sin acordar: continuidad `t1_ns_exclusive` == `t0_ns` del siguiente (solo detecta huecos intermedios).
- ESTRUCTURA de los `-idN` (usuario, 2026-12-07): llegan en la misma carpeta de sesión: `<session_id>/<session_id>-idN.mcap`. El grupo
  es la carpeta (== `session_id`). La ruta de anotación (`annotated/<subcarpeta>/<stem>_annotations.json`) sigue valiendo. Sigue sin
  haber conteo esperado: el contenido de la carpeta es la única referencia.

## 14. Estado del bucket para los batches 07-12-2026 y 08-12-2026 (2026-12-07, solo lectura)
- `entrada/` ahora SOLO tiene `07-12-2026/` y `08-12-2026/` (las carpetas anteriores ya no están). Ruta: `entrada/<fecha>/<g>/<g>/<g>-idN.mcap`
  (carpeta del grupo REPETIDA) + JSON por grupo: `delivery_manifest.json`, `pipeline_validation.json`, `planning_manifest.json` y
  `<stem>.integrity.json` por segmento. [V]
- `08-12-2026` es SUPERCONJUNTO de `07-12-2026`: los 1044 objetos de 07-12 están en 08-12 con md5 idéntico (393 .mcap + 651 JSON). 08-12 añade
  91 .mcap (44.1 GB) en 16 grupos totalmente nuevos. Totales: 07-12 = 86 carpetas de grupo (80 con .mcap, 393 .mcap, 259.4 GB); 08-12 = 103
  carpetas (96 con .mcap, 484 .mcap, 303.6 GB). Entregar los dos completos repetiría los 393 de 07-12.
- 7 grupos sin .mcap (status `NO_ELIGIBLE_WINDOWS`, 0 segmentos elegibles; incluyen 4 ya entregados en batch-2026-10-28-tb): no hay nada que entregar.
- REFERENCIA DE COMPLETITUD: `delivery_manifest.json.segments` lista todos los segmentos de la sesión (id, file, sha256, start_ns, end_ns_exclusive,
  size_bytes). En los 96 grupos con .mcap: 484 listados == 484 presentes, tamaños iguales, índices -idN consecutivos desde 0, sin solapes, 484
  `integrity` PASS, `pipeline_validation.valid` true, `review_required` false. (Corrige la nota anterior de "no hay información de completitud".)
- AVISOS: los 96 manifests dicen `status: LOCAL_VALIDATED`, `ownership_certified: false`, `external_upload: false`; `planning_manifest.warning` =
  "Staging only; ownership not certified". Las 96 sesiones YA se entregaron como partes `_N` en `batch-2026-11-01`: los `-idN` son recortes
  distintos de esas sesiones (clip_ids nuevos), no datos nuevos. Pendiente decisión del usuario (reemplazo o entrega adicional).
- ANOTACIONES: solo 2 de 484 (`annotated/07-12-2026/<g>/<g>/<stem>_annotations.json`: `25372f9f-id0`, `e6bc0bc8-id0`); no existe `annotated/08-12-2026/`.
  El watcher tiene esas 2 `done` (estado de 1081 claves). El resto sin anotar.
- `entrega/` = batch-2026-10-28-tb (36 objetos) + batch-2026-11-01 (2641 = 528 clips; la corrección de 29 partes NO se aplicó). Vendor igual (2 carpetas).
- NO verificado: calibración (modo batch/device) de los 484 .mcap; el exportador usa `calibration_selection` por clip.
- BORRADO de `entrada/07-12-2026/` (lo hizo el usuario, 2026-12-07; yo no lo ejecuté) [V, lectura posterior]: `entrada/` solo tiene `08-12-2026/`
  (1277 objetos, 484 .mcap, md5 idénticos a antes: nada de 08-12 se tocó). Tampoco existe ya `annotated/07-12-2026/` (las 2 anotaciones
  `25372f9f-id0`, `e6bc0bc8-id0` desaparecieron; no sé quién las quitó). `.watcher_state.json` conserva 2 claves `07-12-2026/…` en `done`
  (obsoletas) y NINGUNA de 08-12: el watcher anotará 08-12 desde cero (484 clips). Sin anotaciones vigentes para el batch.
- DECISIONES (usuario, 2026-12-07): los `-idN` NO reemplazan lo entregado en `batch-2026-11-01`; van en un batch nuevo `batch-2026-12-08`
  (destino previsto `gs://nurvai-mind/entrega/batch-2026-12-08`; nada escrito). El watcher ya está corriendo sobre `entrada/08-12-2026/`
  (lo dijo el usuario; no verificado por mí). `ownership_certified`: el significado NO está documentado en ningún repo local (solo aparece en los
  manifests); pendiente que el usuario/otra sesión lo aclare.
- PREPARADO para el batch-2026-12-08 (2026-12-07, local, nada ejecutado contra GCS): `batch_2026-12-08_clips.json` (484 clips `-idN`, 96 grupos,
  303.6 GB, URL = `entrada/08-12-2026/…`), `batch_metadata_2026-12-08.json` (W002 390, W001 67, W005 27; `partners.json` sin cambios; devices
  tomados de `manifest/<g>.json`, 96/96 presentes: falta confirmar contra el registro `device` de cada .mcap). Paquete `vm_calibracion_2026-12-08/`
  (survey_cal.py + export_clips.py + LEEME.md) para sondear calibración y hacer dry-run EN LA VM: el usuario prefiere no descargar .mcap a la máquina
  local. Medición del watcher (logs del usuario, 3 clips, secuencial, sin solapar): 91.8 s (256 MB, 95 s de video), 213.8 s (793 MB, 316 s),
  278.1 s (1652 MB, 684 s); receta 85-249 s. Los 484 suman 37.0 h de video y 303.6 GB: estimación sin validar de ~18-26 h si sigue de a un clip.
- MEDICIÓN del watcher sobre 08-12-2026 (logs del usuario, 17 clips entre 05:22:55 y 05:49:50Z, 2026-12-08; sin 429/504; procesa de a UN clip, la suma de
  tiempos 1607 s == reloj 1615 s): ~0.55 s de proceso por s de video (ajuste lineal t = -3.7 + 0.552*duración; error medio 19 s, máx 96 s; por tamaño
  0.235 s/MB). Clips de ~60-110 s: 28-60 s; de 316-874 s: 214-539 s. Restantes 467 -> ~19-20 h (sin validar; 65 de 484 clips duran >600 s y solo 2
  de los medidos). Orden: alfabético por grupo.
- RESPUESTA de `organize` sobre concurrencia del watcher (2026-12-08; leyó el código, no la VM; [de su sesión, no verificada por mí]):
  `ETAPA2_MAX_WORKERS` (flag > env > default 3 en `annotate_v41_recipe.py::_resolve_max_workers`) = ventanas de UN clip clasificadas a la vez
  (`etapa2_orchestrator._run_parallel`, ThreadPoolExecutor); NO clips simultáneos. `watch_inbox.py::poll_once` procesa clips en serie y
  `acquire_lock` (flock en `.watcher.lock`) impide 2ª instancia sobre el mismo output-dir; solo cabría otro watcher con otro --output-dir y
  --watch-dir (no probado). Valor seguro: no se puede afirmar; con 9 workers en Vertex hubo 429/504 (receta 175-290 s vs ~75 s en Developer API).
  Medición: `deploy/vertex_smoke_test.py --burst N --video-seconds 35`; líneas `[reintento` en `<clip>_watcher.log`, `[reintentos Gemini]` y
  `[latencia por ventana]` en la receta. Ojo: el cuello puede ser CPU (ffmpeg cortando ventanas; VM de 4 vCPU), no Vertex. Cambiar el valor:
  `install.sh --max-workers N` o env + reinicio del servicio (decisión del usuario).
- AVANCE (2026-12-08 ~10:30Z, solo lectura) [V]: `entrada/08-12-2026/` SIGUE CRECIENDO: 562 .mcap / 341.9 GB / 41.52 h (antes 484): +78 .mcap (38.4 GB) en 26 grupos
  creados entre 05:35Z y 10:29Z (los 1277 objetos previos intactos, md5 iguales). Los 26 grupos nuevos YA se habían entregado como `_N` en
  `batch-2026-11-01`; en ellos manifest == .mcap presentes (78). Anotaciones: 183 de 562 (32.6 %; 9.87 de 41.52 h de video = 23.8 %), todas `done`, 0 fallos;
  19 de ellas son de los grupos nuevos. `batch_2026-12-08_clips.json` (484) y `batch_metadata_2026-12-08.json` quedaron DESACTUALIZADOS: regenerar
  cuando dejen de llegar archivos. Ritmo: 36 clips/h (últimas 2 h); 0.51 s de proceso por s de video desde el inicio, 0.41 en la última hora; video
  restante 31.7 h -> ~13-16 h a ese ritmo (si no llegan más). No sé si el usuario cambió ya ETAPA2_MAX_WORKERS.
- ENTREGA PARCIAL del batch-2026-12-08, preparada (2026-12-08 ~10:40Z, solo lectura/local; NADA subido): de 562 .mcap en `entrada/08-12-2026/` (115 grupos
  con .mcap), 33 grupos tienen TODAS sus partes (según `delivery_manifest.segments`, presentes en entrada y con anotación): `batch_2026-12-08_clips.json` =
  186 clips, 33 grupos, 85.5 GB (W001 86, W002 76, W005 24); los otros 82 grupos (376 clips) esperan, ninguno quedó a medias. Versiones previas de 484 clips:
  `batch_2026-12-08_clips.484.json`, `batch_metadata_2026-12-08.484.json`. Paquete actualizado en `vm_calibracion_2026-12-08/` (LEEME.md con los pasos:
  sondeo de calibración, dry-run, 3 clips, lote, copia al vendor). Pendiente: correr sondeo + dry-run en la VM; aprobar escritura en `entrega/` y, aparte, la copia al vendor.
- BATCH-2026-12-08 (parcial) ESCRITO EN `entrega/` (2026-12-08, lo ejecuté yo en la VM por pedido del usuario; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-08/`
  = 186 clips `-idN`, 33 sesiones completas, 85.5 GB, 10.326 h (37172.11 s) [V]. Flujo: paquete a la VM (`gcloud compute scp --zone us-central1-b`; la VM
  está en us-central1-b, la zona por defecto de gcloud es otra), sondeo de calibración (186/186 ok, 47 s: 162 `device` -> scope device/measured, 24 `batch`
  (cc20f0c1) -> batch/provisional + flag `batch_calibration`; device de cada .mcap == worker del metadata en los 186), dry-run 186/186 (4 min 53 s),
  prueba de 3 clips (uno por caso: cc20f0c1 batch, 0a53e638 device, 4c41d14b device; 16 s), lote de 183 (~19 min, `--jobs 3`, 0 fallos). Workdir VM:
  `~/restore/vm_calibracion_2026-12-08/wd-real` (summary-3.json/results-3.jsonl = respaldo tras los 3 clips). Verificado desde GCS [V]: 931 objetos (186x5 +
  manifest), 186 carpetas == lista; md5+tamaño de los 186 .mcap == origen (listados); manifest 186 filas (ids únicos == lista, ordenado, sha256 64 hex y
  únicos, flags según modo, suma de duraciones == VM); 186 sidecars == metadata (con defaults), scope/status según modo, calibración plana == calibration_full,
  anotaciones == original salvo `clip_id`; en la VM, sobre muestra de 12 (+ los 3 de prueba): sha256 del manifest == sha256 recalculado del destino,
  `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 171 clips (solo md5 de GCS vs origen), lectores externos/QC, aceptación del cliente.
  Pendiente: copia al vendor (aprobación aparte); 82 grupos (376 clips) esperan anotación y 78+ .mcap nuevos siguen llegando a `entrada/08-12-2026/`.
- NOMBRES de batch (2026-12-08, decisión del usuario, opción A): varios batches el mismo día -> `batch-2026-12-08-01`, `-02`, `-03`… (sufijo de 2 dígitos; cada
  uno es un DELTA de sesiones completas no incluidas en batches anteriores; workdir y destino nuevos por batch en la VM; ya no se agrega al mismo destino).
  COPIA hecha con permiso explícito del usuario (`gcloud storage rsync -r gs://nurvai-mind/entrega/batch-2026-12-08 gs://nurvai-mind/entrega/batch-2026-12-08-01`,
  servidor a servidor, 5 s) [V]: 931 objetos == 931, 0 faltan, 0 sobran, md5+tamaño+crc32c idénticos, 85.5 GB. El prefijo viejo `entrega/batch-2026-12-08/` AÚN EXISTE
  (pendiente borrarlo con aprobación explícita; nada copiado al vendor). Ni el manifest ni los sidecars llevan el nombre del batch.
- BORRADO (aprobado por el usuario, 2026-12-08): `gs://nurvai-mind/entrega/batch-2026-12-08/` (931 objetos, 85.5 GB) tras copiarlo a `batch-2026-12-08-01`. Releído después [V]:
  el prefijo viejo ya no existe; `entrega/` = batch-2026-10-28-tb, batch-2026-11-01, batch-2026-12-08-01 (931 objetos intactos). `gcloud storage rm` no tiene `--dry-run`: se usó
  el mismo URL con barra final que el listado previo (931, ninguno de `-01`). El workdir de la VM (`wd-real`) guarda el destino viejo en sus resultados: para `-02` usar workdir nuevo.
  `LEEME.md` local actualizado a `-01` (la copia en la VM aún dice el nombre viejo).
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-08): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-08-01/` (comando: `gcloud storage cp -r --no-clobber
  gs://nurvai-mind/entrega/batch-2026-12-08-01 gs://mind-vendor-nurvai/nurvai-delivery/`, ~7 s, servidor a servidor). [V] releído: 931 objetos == origen (0 faltan, 0 sobran),
  md5 + tamaño + crc32c idénticos en los 931; 186 carpetas + `manifest.jsonl` en la raíz; 85.5 GB; `batch-2026-10-28-tb` (36 objetos) y `batch-2026-11-01` (2641) intactos.
  NO verificado: región del bucket del vendor (`storage.buckets.get` denegado; lo dice el usuario), recepción/aceptación del cliente.
- BATCH-2026-12-08-02 PREPARADO (2026-12-08 ~23:30Z; el reloj real ya era 23:17Z al armarlo; solo lectura, NADA escrito en `entrega/`): delta sobre `-01`. `entrada/08-12-2026/` = 742 .mcap
  (154 grupos con .mcap), 458 anotaciones. Reparto: 186 ya en `-01` (33 grupos), 271 listos (57 grupos completos y anotados), 281 esperan (63 grupos sin anotar), 4 retenidos
  (grupo `20260716_020019_c8e0569e`: 1 de 4 anotado). `batch_2026-12-08-02_clips.json` = 271 clips, 57 grupos, 185.2 GB, sin solape con `-01` (aserción), todos device 4c41d14b
  (PACKSOL_W002); `batch_metadata_2026-12-08-02.json`; `partners.json` sin cambios. Copias del `-01`: `batch_2026-12-08-01_clips.json` / `batch_metadata_2026-12-08-01.json`
  (los `batch_2026-12-08_clips.json`/`metadata` sin sufijo son el mismo contenido que `-01`). Paquete VM: `vm_batch_2026-12-08-02/` (md5 local == VM, 5 archivos; verify_dest.py con la
  lista del -02 por defecto). En la VM (solo lectura) [V]: sondeo 271/271 ok (1 min 15 s): TODOS `device`/`measured`, archivo `calibration_imu4_vts4_4c41d14b…`, 22.65 h; dry-run
  271/271 verificados, 0 errores (~5 min), 22.651 h / 185.2 GB. Workdirs VM: `wd-dry` (dry-run); para escribir usar `wd-real` NUEVO. Pendiente: aprobación para escribir en
  `entrega/batch-2026-12-08-02` (3 clips, verificar, lote) y, aparte, copia al vendor.
- BATCH-2026-12-08-02 ESCRITO EN `entrega/` (aprobado por el usuario; ejecutado por mí en la VM, 2026-12-08 ~23:34-00:05Z; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-08-02/`
  = 271 clips `-idN`, 57 sesiones completas, 185.2 GB, 22.651 h (81543.62 s), todos device 4c41d14b / PACKSOL_W002 / calibración `device` (scope device, offset measured, sin flag) [V]. Flujo: prueba de 3
  clips (14 s; con/sin registro `clip`) verificada desde GCS, luego lote de 268 (~30 min, `--jobs 3`, 0 fallos). Workdir VM: `~/restore/vm_batch_2026-12-08-02/wd-real` (respaldos summary-3.json/results-3.jsonl).
  Verificado desde GCS: 1356 objetos (271x5 + manifest), 271 carpetas == lista; md5+tamaño de los 271 .mcap == origen; manifest 271 filas (ids únicos == lista, ordenado, sha256 64 hex y únicos, flags [],
  suma de duraciones == VM); 271 sidecars == metadata (con defaults), scope/status, calibración plana == full, anotaciones == original salvo `clip_id`; en la VM, muestra de 12 (+3 de prueba): sha256 del
  manifest == sha256 recalculado del destino y `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 256, lectores externos/QC, aceptación del cliente. Pendiente: aviso y aprobación del
  usuario para la copia al vendor (pidió AVISARLE ANTES). Esperan: 63 grupos (281 clips) sin anotar + 1 sesión a medias (4 clips).
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-09 ~00:15Z): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-08-02/` (`gcloud storage cp -r --no-clobber
  gs://nurvai-mind/entrega/batch-2026-12-08-02 gs://mind-vendor-nurvai/nurvai-delivery/`, ~12 s). [V] releído: 1356 objetos == origen (0 faltan, 0 sobran), md5 + tamaño + crc32c
  idénticos; 271 carpetas, 271 .mcap + `manifest.jsonl`; 185.2 GB. Vendor: `batch-2026-10-28-tb` 36, `batch-2026-11-01` 2641, `batch-2026-12-08-01` 931 (intactos), `-02` 1356.
  NO verificado: región del bucket del vendor, recepción/aceptación del cliente.
- ESTADO (2026-12-09 ~15:00Z, solo lectura; sin batch nuevo generado a pedido del usuario): `entrada/` = `08-12-2026` (758 .mcap; los 16 nuevos desde el `-02` ya anotados; última llegada
  2026-12-08 23:53Z) + `09-12-2026` (339 .mcap, 63 grupos, llegaron 00:37-05:23Z; disjunta de 08-12: 0 objetos en común). Anotaciones: 08-12 = 758/758 (la última a las 11:11Z); 09-12 en curso
  (estado del watcher: 71 done, 3 failed). Fallidos: `20260713_162927_a94316b3-id3/-id4/-id8`, tras 1100-1250 s de receta: `504 DEADLINE_EXCEEDED` (id3 además `499 CANCELLED`) de Vertex; el watcher
  no los reintenta solo (ver §13: `failed` no se reintenta salvo cambios de estado). Ya entregados: 457 clips (01+02). Reparto actual (grupos completos según delivery_manifest): listos 76 grupos / 363 clips /
  229.1 GB (67 grupos de 08-12 + 9 de 09-12); parciales 2 (`a94316b3` 7/10, `f88be5b1` 2/3); esperan sin anotar 52 grupos / 264 clips (09-12). Sin incompletos en entrada. Pendiente: decisión del usuario
  sobre el `-03` y sobre reencolar los 3 fallidos (requiere parar el servicio y editar el estado, con aprobación y coordinación con `organize`).
- BATCH-2026-12-08-03 PREPARADO (2026-12-09 ~15:20Z; solo lectura, NADA escrito en `entrega/`): decisión del usuario: el nombre lleva la fecha de la carpeta de `entrada/`; `-03` = lo pendiente de `08-12-2026`;
  después, cuando haya más, `batch-2026-12-09-01` con `09-12-2026` (no se mezclan carpetas); antes de ese, revisar/corregir los 3 fallidos de `a94316b3`. `batch_2026-12-08-03_clips.json` = 301 clips, 67 grupos
  completos y anotados, 190.9 GB (excluye los 457 de `-01`/`-02`, aserción); `batch_metadata_2026-12-08-03.json` (W002 134, W005 109, W001 54, W003 4); `partners.json` sin cambios. Paquete VM `vm_batch_2026-12-08-03/`
  (md5 local == VM). Sondeo en la VM [V] 301/301 ok (1 min 36 s): 188 `device` (0a53e638 54, 4c41d14b 134; scope device/measured) y 113 `batch` (cc20f0c1 109, 536ab859 4; batch/provisional + flag `batch_calibration`);
  device de cada .mcap == worker del metadata en los 301; 23.10 h. Dry-run 301/301 verificados, 0 errores (~4 min), 23.103 h / 190.9 GB. Pendiente: aprobación para escribir en `entrega/batch-2026-12-08-03`
  (3 clips, verificar, lote) y, aparte, copia al vendor.
- BATCH-2026-12-08-03 ESCRITO EN `entrega/` (aprobado por el usuario; ejecutado por mí en la VM, 2026-12-09 ~19:25-20:04Z; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-08-03/` = 301 clips `-idN`,
  67 sesiones completas, 190.9 GB, 23.103 h (83169.27 s) [V]. Flujo: prueba de 4 clips (el más corto de cada device: cc20f0c1 batch, 0a53e638 device, 4c41d14b device, 536ab859 batch; 16 s) verificada desde GCS, luego lote de
  297 (~30 min, `--jobs 3`, 0 fallos). Workdir VM `~/restore/vm_batch_2026-12-08-03/wd-real` (respaldos summary-4.json/results-4.jsonl). Verificado desde GCS: 1506 objetos (301x5 + manifest), 301 carpetas == lista; md5+tamaño
  de los 301 .mcap == origen ACTUAL (listado fresco); manifest 301 filas (ids únicos == lista, ordenado, sha256 64 hex y únicos, suma de duraciones == VM; flags: 113 `batch_calibration`, 188 sin flag); 301 sidecars == metadata (con
  defaults), scope/status según modo (188 device/measured, 113 batch/provisional), calibración plana == full, anotaciones == original salvo `clip_id`; en la VM, muestra de 12 (+4 de prueba): sha256 del manifest == sha256
  recalculado del destino y `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 285, lectores externos/QC, aceptación del cliente. Con esto `08-12-2026` queda entregada completa: -01 (186) +
  -02 (271) + -03 (301) = 758 clips, 56.08 h. Pendiente: aviso y aprobación del usuario para la copia al vendor; luego los 3 fallidos de `a94316b3` y el `batch-2026-12-09-01`.
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-09 ~20:20Z): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-08-03/` (`gcloud storage cp -r --no-clobber
  gs://nurvai-mind/entrega/batch-2026-12-08-03 gs://mind-vendor-nurvai/nurvai-delivery/`, ~9 s). [V] releído: 1506 objetos == origen (0 faltan, 0 sobran), md5 + tamaño + crc32c idénticos; 301 carpetas, 301 .mcap +
  `manifest.jsonl`; 190.9 GB. Vendor: 10-28-tb 36, 11-01 2641, 12-08-01 931, 12-08-02 1356 (intactos), 12-08-03 1506. NO verificado: región del bucket del vendor, recepción/aceptación del cliente.
  `08-12-2026` completa entregada (758 clips, 56.08 h). Siguen: 3 fallidos de `a94316b3` (reencolar, con aprobación y `organize`) y `batch-2026-12-09-01`.
- 3 FALLIDOS de `a94316b3` — preparación (2026-12-09 ~21:00Z, solo local/lectura): watcher ACTIVO (última anotación 20:48:53Z, ~24-28/h); `09-12-2026` = 346 .mcap (llegaron 7 más), 249 anotados, 97 sin anotar, 3 `failed`:
  `09-12-2026/20260713_162927_a94316b3/20260713_162927_a94316b3/20260713_162927_a94316b3-id3|id4|id8.mcap` (900 s/2005 MB, 715 s/1517 MB, 374 s/838 MB; fallaron tras 1117-1249 s de receta con `504 DEADLINE_EXCEEDED`,
  id3 además `499 CANCELLED`). `id1` (383 s, 877 MB) casi igual que `id8` terminó en 256 s: el fallo es de Vertex en ese momento, no del clip. El estado es PLANO (2091 claves). `reanotacion/quitar_claves.py` ahora acepta
  `--grupo explicitas --keys K1 K2 …` (dry-run local OK: 2091 -> 2088, 3 claves; aborta si alguna no está 'failed'; los modos anteriores no cambiaron). NADA ejecutado en la VM ni en el bucket. Procedimiento (el del 3-nov):
  parar servicio (SIGTERM se ignora; esperar línea `OK en` + ~25 s y SIGKILL), `quitar_claves.py --state ~/nurvai-mind/annotated/.watcher_state.json --grupo explicitas --keys … --apply` (deja .bak en el cwd), arrancar.
- 3 FALLIDOS DE `a94316b3` CORREGIDOS (aprobado por el usuario; ejecutado por mí en la VM, 2026-12-09 20:54-21:10Z): script `reanotacion/requeue_3.sh` (en la VM `~/restore/fixfull/reanotacion/`, con `trap` que siempre
  arranca el servicio): dry-run previo, espera de un `OK en`, 15 s, `systemctl stop --no-block` + `kill -s KILL` (el unit tiene `Restart=on-failure`: un SIGKILL suelto lo reiniciaría solo), verificación de que el estado se
  lee, `quitar_claves.py --grupo explicitas --apply` (2095 -> 2092; respaldo `~/restore/fixfull/reanotacion/watcher_state.json.bak-20261209T205527Z`), arranque. Perdido: el clip en curso al parar
  (`20260714_172657_bd5db17e-id3`, sin clave: se reprocesa solo). Verificado desde GCS [V]: estado con 2092 claves, 0 claves perdidas aparte de las 3, 0 estados cambiados; el watcher (nuevo PID) procesó
  `id3` OK en 317.2 s, `id4` 205.4 s, `id8` 259.6 s (antes fallaron a 1117-1249 s con 504); sus `_annotations.json` existen en GCS (25352, 4074, 3709 bytes); sesión `a94316b3` 10/10 `done`; `failed` en 09-12 = 0.
  NOTA: la VM corre hoy con `ETAPA2_MAX_WORKERS=4` (en nov. estaba en 2; alguien lo subió); los 3 fallos del 9-dic (12:38-13:20Z) ocurrieron ya con ese entorno según el orden de eventos, pero NO lo verifiqué.
- AVANCE (2026-12-09 21:15Z, solo lectura): `09-12-2026` = 346 .mcap, 67 grupos, 22.55 h (llegaron 7 más); 264 anotados (76 %), 0 fallidos, watcher activo (~29 anotaciones/h; 92 en 3 h). Reparto para `batch-2026-12-09-01` (sesiones completas
  según delivery_manifest): listos 47 grupos / 262 clips / 16.66 h / 133.3 GB; parcial 1 grupo (`20260714_172657_c2455a65`, 2 de 7; 0.23 h); sin anotar 19 grupos / 77 clips / 5.66 h. Sin incompletos en entrada.
  Faltan por anotar 82 clips (5.89 h): ~3-4 h estimado (sin validar; pueden llegar más). `08-12-2026` ya entregada completa.
- LLEGADAS a `entrada/` (2026-12-09 21:35Z, solo lectura) [V, timeCreated]: `08-12-2026` = 157 carpetas de sesión; la ÚLTIMA llegó el 08-dic 23:53:01Z (`20260714_222842_2204d024`, 5 clips). `09-12-2026` = 67 sesiones: la mayoría (51 en la hora 05Z) llegó
  entre 00:39Z y ~05:23Z; tras ~10 h sin llegadas, el 09-dic 15:45-16:07Z llegaron 4 sesiones NUEVAS grabadas el 2026-10-14 (7 clips): `20261014_173747_710589b6` (3), `20261014_173747_a5f45e93` (2; la última, 16:07:36Z), `20261014_180048_3a49df77` (1),
  `20261014_231702_204a1211` (1). Esas 4 NO tienen `manifest/<g>.json` (device) ni partner en `mapeo_rutas_minio-a.csv`: `build_batch_metadata.py` fallaría (y añadiría esqueleto a `partners.json`) hasta tener partner/device. Las otras 63 sesiones son de julio.
- BATCH-2026-12-09-01 PREPARADO (2026-12-09 ~21:50Z; solo lectura, NADA escrito en `entrega/`): `batch_2026-12-09-01_clips.json` = 285 clips, 51 sesiones completas y anotadas de `09-12-2026` (julio), 140.9 GB, 17.641 h; excluye las 4
  sesiones de octubre (sin partner/device, y sin anotar) y 12 grupos aún sin anotar; sin solape con `12-08-01/02/03` (aserción). `batch_metadata_2026-12-09-01.json` (W002 192, W005 86, W003 6, W004 1); `partners.json` sin cambios. Paquete VM
  `vm_batch_2026-12-09-01/` (md5 local == VM). Sondeo en la VM [V] 285/285 ok (1 min 10 s): 193 `device` (4c41d14b 192, 6298ed1b 1 = W004, tiene calibración propia; scope device/measured) y 92 `batch` (cc20f0c1 86, 536ab859 6; batch/provisional +
  flag `batch_calibration`); device de cada .mcap == worker del metadata en los 285. Dry-run 285/285 verificados, 0 errores (~4.5 min), 17.641 h / 140.9 GB. Pendiente: aprobación para escribir en `entrega/batch-2026-12-09-01` (4 clips de prueba, verificar, lote) y, aparte, copia al vendor.
- BATCH-2026-12-09-01 ESCRITO EN `entrega/` (aprobado por el usuario; ejecutado por mí en la VM, 2026-12-09 ~22:40-23:12Z; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-09-01/` = 285 clips `-idN`, 51 sesiones completas
  (el corte de las ~21:41Z; el usuario eligió entregar ese corte y no esperar a que terminara julio), 140.9 GB, 17.641 h (63509.36 s) [V]. Flujo: prueba de 4 clips (el más corto de cada device: 4c41d14b device, cc20f0c1 batch, 536ab859 batch, 6298ed1b device = W004; 18 s)
  verificada desde GCS, lote de 281 (~27 min, `--jobs 3`, 0 fallos). Workdir VM `~/restore/vm_batch_2026-12-09-01/wd-real` (respaldos summary-4.json/results-4.jsonl). Verificado desde GCS: 1426 objetos (285x5 + manifest), 285 carpetas == lista; md5+tamaño de los 285 .mcap == origen
  actual (listado fresco); manifest 285 filas (ids únicos == lista, ordenado, sha256 64 hex y únicos, suma de duraciones == VM; flags: 92 `batch_calibration`, 193 sin flag); 285 sidecars == metadata (con defaults), scope/status según modo (193 device/measured, 92 batch/provisional),
  calibración plana == full, anotaciones == original salvo `clip_id`; en la VM, muestra de 12 (+4 de prueba): sha256 del manifest == sha256 recalculado del destino y `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 269, lectores externos/QC,
  aceptación del cliente. Quedan fuera de este batch (para `12-09-02`+): ~54 clips de julio que se anotaron o se anotarán después del corte, y 4 sesiones de octubre (7 clips; sin partner/device). Pendiente: aviso y aprobación del usuario para la copia al vendor.
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-09 ~23:30Z): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-09-01/` (`gcloud storage cp -r --no-clobber gs://nurvai-mind/entrega/batch-2026-12-09-01
  gs://mind-vendor-nurvai/nurvai-delivery/`, ~8 s). [V] releído: 1426 objetos == origen (0 faltan, 0 sobran), md5 + tamaño + crc32c idénticos; 285 carpetas, 285 .mcap + `manifest.jsonl`; 140.9 GB. Vendor: 10-28-tb 36, 11-01 2641, 12-08-01 931, 12-08-02 1356,
  12-08-03 1506 (intactos), 12-09-01 1426. NO verificado: región del bucket del vendor, recepción/aceptación del cliente. Entregado con `-idN` en total: 1043 clips (758 de 08-12 + 285 de 09-12), 73.72 h (56.08 + 17.64).
  Pendiente: `12-09-02` (~54 clips de julio anotados/por anotar tras el corte) y las 4 sesiones de octubre (7 clips; falta partner/device).
- LLEGADAS (2026-12-09 23:36Z, solo lectura) [V]: la ÚLTIMA sesión recibida es `20261019_223930_54d85e8c` (7 clips; 09-dic 23:29Z, carpeta `09-12-2026`); siguen entrando sesiones de OCTUBRE (grabaciones 14, 17, 19 y 23-oct) sin `manifest/<g>.json` (device) ni partner en el CSV. Desde el batch `12-09-01`
  `09-12-2026` pasó de 346 a 366 .mcap (72 carpetas de sesión; 1124 .mcap en `entrada/`). Nota: mi 1er intento de análisis incluyó por error un `rm -f /dev/null` sin motivo y el sistema lo bloqueó; se repitió sin esa línea (solo lecturas).
- SESIONES DE OCTUBRE (2026-12-09 ~23:45Z) [V, lectura del CSV]: el usuario dice que son de OTRO lugar (no PACKAGE SOLUTIONS). `mapeo_rutas_minio-a.csv` (9012 filas, `fecha_carpeta` hasta 2026-10-26; partners: PACKAGE SOLUTIONS, NVLABS, FUNNY K, KRONI, LARS, MONCHIMANÍA, LA NACIONAL, BENMART, FIMEGA) NO trae ninguna sesión de los días 14/17/19/23-oct (0 filas con esos prefijos);
  las de octubre que sí trae son MONCHIMANÍA (1257), BENMART (866) y FIMEGA (12), pero eso es solo una pista. `partners.json` solo tiene PACKAGE SOLUTIONS. Para armar su metadata `build_batch_metadata.py` necesita por sesión: partner (hoy solo del CSV) y device (de `manifest/<g>.json`; para estas se leería del registro `device` del .mcap), y por partner:
  `site_id`, `site_description`, `task_category`, `gloves`, `confirmado:true` y workers (`<site_id>_W001…` por device). `CONSTANTS` del script (task_domain manufacturing, setting in_situ, etc.) son globales: si el nuevo sitio difiere habrá que admitir override por partner. Pendiente: respuesta del usuario.
- PARTNER NUEVO "Peche" (código `PECH`, dado por el usuario, 2026-12-09 ~00:10Z del 10-dic; solo lectura/local; NADA escrito en GCS): las 9 sesiones de octubre (27 clips, 11.3 GB, 1.348 h; `pech_octubre_clips.json`) son de este partner. Sondeo en la VM [V] (`vm_pech_octubre/probe_sitio.py`, 27/27 ok): 5 devices
  distintos, todos con calibración PROPIA (`device`/`measured`; archivos `calibration_imu5_vts4_<device>.json`, imu5 = firmware distinto al imu4 de PACKSOL), un solo device por sesión, 1920x1080, 30 fps, todos los `perception_describe_task` en `draft`; tareas de costura de prendas (una de planchado/doblado):
  bcba613d (13 clips, 3 sesiones del 14-oct), 069df8d8 (7, 19-oct), 1f1b2762 (4, 14 y 23-oct), 635d1e1d (2, 14-oct), d2a16853 (1, 17-oct). Código: `build_batch_metadata.py` ahora acepta `--extra-partner-map` (grupo->partner, el CSV manda) y `--extra-device-map` (grupo->device, el manifiesto manda); 51 tests.
  Archivos: `grupos_partner_extra.json`, `grupos_device_extra.json`, `partners.json` (respaldo `partners.pre-PECH.json`): entrada "Peche" con site_id PECH, `site_description` BORRADOR mía (sin aprobar), workers generados PECH_W001 (069df8d8), W002 (1f1b2762), W003 (635d1e1d), W004 (bcba613d), W005 (d2a16853), `confirmado:false`.
  Faltan del usuario: `task_category`, `gloves`, aprobar `site_description`, confirmar valores fijos (task_domain "manufacturing", setting in_situ, device_model "Panoculon Trinet", mount head, stabilization none, native_resolution 2304x1296). Además esas sesiones aún NO están anotadas (el watcher las procesará al final por orden alfabético).
- CORRECCIÓN (usuario, 2026-12-10): el partner se llama "Peche" (NO "Peche Partner"); código `PECH`. Renombrado en `partners.json` (clave "Peche"; workers PECH_W001-W005 intactos) y en `grupos_partner_extra.json` (9 grupos -> "Peche"). Corrida de prueba de `build_batch_metadata.py` con la clave nueva: rc=1 por `task_category` y `gloves` vacíos (esperado).
- PECH CONFIRMADO (usuario, 2026-12-10): `task_category` = "Garment making / sewing", `gloves` = false, `site_description` (borrador de Claude) aprobada, valores fijos confirmados (task_domain manufacturing, setting in_situ, Panoculon Trinet, head, none, 2304x1296), worker_id PECH_W001..W005 confirmados (069df8d8, 1f1b2762, 635d1e1d, bcba613d, d2a16853). `partners.json` "Peche": `confirmado: true`.
  `build_batch_metadata.py` con `pech_octubre_clips.json` + `--extra-partner-map grupos_partner_extra.json` + `--extra-device-map grupos_device_extra.json` -> `batch_metadata_pech_octubre.json` (27 clips, rc=0). Esas sesiones aún NO están anotadas: cuando el watcher termine con ellas se arma su batch (fecha de la carpeta: `batch-2026-12-09-NN`).
- ESTADO (2026-12-10 03:10Z, solo lectura): `09-12-2026` = 374 .mcap, 73 sesiones, 23.81 h; TODO anotado (374 `done`, 0 fallidos; última anotación 00:20:15Z, el watcher está ocioso: no llegan más .mcap, el último 09-dic 23:49:23Z). `batch-2026-12-09-02` LISTO: 22 sesiones / 89 clips / 6.17 h / 49.4 GB
  = julio 12 sesiones / 54 clips / 4.46 h / 35.2 GB + Peche (octubre) 10 sesiones / 35 clips / 1.71 h / 14.3 GB. Sin incompletas en entrada. Pendiente: aprobación para armar (lista + metadata mezclando PACKSOL y Peche, con `--extra-partner-map/--extra-device-map`), sondeo y dry-run en la VM.
- DISPONIBLE PARA BATCH (2026-12-10 ~03:20Z, solo lectura) [V]: aparece la carpeta NUEVA `entrada/10-12-2026/` (145 .mcap, 25 sesiones, todas grabadas en OCTUBRE, sin incompletas). `entrada/` = 1277 .mcap (08-12: 758 | 09-12: 374 | 10-12: 145); entregados 1043 (`12-08-01/02/03` + `12-09-01`); no entregados 234 (09-12: 89 | 10-12: 145), de ellos anotados 177 y sin anotar 57.
  Con la regla de sesiones completas: 09-12 LISTO 22 sesiones / 89 clips / 6.17 h / 49.4 GB (julio 12 + Peche 10; partners conocidos); 10-12 LISTO 12 sesiones / 85 clips / 5.44 h / 45.7 GB, sin anotar 12 sesiones / 53 clips / 3.91 h, a medias 1 sesión / 7 clips / 0.87 h. Las 12 sesiones listas de 10-12 NO tienen partner (ni en el CSV ni en
  `grupos_partner_extra.json`) ni `manifest/<g>.json`: hay que preguntar su partner al usuario. Total listo ahora: 34 sesiones / 174 clips / 11.61 h / 95.1 GB (89 con partner conocido + 85 pendientes de partner). Nombres: `batch-2026-12-09-02` (carpeta 09-12) y `batch-2026-12-10-01` (carpeta 10-12). NOTA: pedir `gcloud storage ls -r --json` con 2 URLs en un comando pega dos listas JSON y rompe el parseo: pedirlas por separado.
- 10-12-2026 = PECHE (usuario, 2026-12-10 ~03:35Z): las 25 sesiones de `entrada/10-12-2026/` (145 clips, 86.2 GB, 10.226 h) son del partner "Peche". `grupos_partner_extra.json` 9 -> 34 grupos (todos "Peche"; respaldo `.pre-1012.json`) y `grupos_device_extra.json` 9 -> 34 (respaldo `.pre-1012.json`). Sondeo en la VM [V]
  (`vm_pech_octubre/probe_sitio.py --clips pech_1012_clips.json`, 145/145 ok): 8 devices, TODOS con calibración propia (device/measured; `calibration_imu5_vts4_<device>.json`), un device por sesión, 1920x1080, 30 fps. 5 ya conocidos (069df8d8 26 clips, 1f1b2762 13, 635d1e1d 24, bcba613d 45, d2a16853 8) y 3 NUEVOS: bfcd2b29 (16 clips; sesión 20261014_173215_*),
  c8f22a3a (10; 20261014_231528_*), ce91014d (3; 20261019_144525_*). Vista previa del metadata (copia de partners.json, NO guardado): workers nuevos PECH_W006 (bfcd2b29), W007 (c8f22a3a), W008 (ce91014d); `partners.json` real SIN cambios (sigue con W001-W005). Pendiente: que el usuario confirme W006-W008. Lo que llegue después a 10-12 debe añadirse a los dos mapas
  (si no, el script falla con "grupo sin partner": es seguro). Anotación de 10-12 al 03:22Z: 90 de 145 (6.13 de 10.23 h), faltan 55 clips / 4.10 h (~1.8 h al ritmo medido de 0.43 s/s).
- AVANCE 10-12 (2026-12-10 04:28Z, solo lectura): `10-12-2026` sigue RECIBIENDO: 164 .mcap / 30 sesiones / 11.06 h (antes 145/25; el último .mcap llegó 04:27:41Z). Llegadas de sesiones por hora: 00h 2, 01h 9, 02h 13, 03h 5, 04h 1 (cada vez menos). Anotado 8.63 h (78 %), pendiente 39 clips / 2.43 h; 125 `done`, 0 fallidos; ~65 anotaciones en 2 h.
  Reparto: LISTO 19 sesiones / 120 clips / 7.97 h / 67.6 GB; a medias 1 sesión (6 clips, 0.76 h); sin anotar 10 sesiones (38 clips, 2.33 h). Sin incompletas en entrada. Se añadieron 5 sesiones nuevas a `grupos_partner_extra.json` (34 -> 39, todas Peche): `20261014_231702_642001fb`, `20261019_223930_044fb4b3/59851714/74ac71e0`, `20261022_195145_ba108e82`;
  su device se leerá en la VM al armar el batch (falta en `grupos_device_extra.json`). Usuario decidió ESPERAR a que terminen de llegar para armar `12-10-01`; `12-09-02` (89 clips, 6.17 h) sigue listo sin armar. Pendiente: confirmar PECH_W006-W008.
- CADENCIA DE LLEGADA a `entrada/` (2026-12-10 04:36Z, solo lectura; timeCreated de los .mcap) [V]: llegan en RÁFAGAS por sesión (los clips de una sesión entran en 1-2 min; mediana entre sesiones nuevas 1.4 min, media 11.8, p90 27.6 min, máx 625 min). `08-12`: 758 clips repartidos en ~22 h (~15-25 clips/h típicos, ~4 sesiones/h); `09-12`: salto de 286 clips en 04-05Z (72 sesiones) y luego goteo (2-23 clips/h); `10-12`: 168 clips en 3.9 h, pico 01-02Z
  (61-64 clips/h, 10-13 sesiones/h) y en descenso: 18 clips a las 03Z, 7 a las 04Z (últimos 60 min: 9 clips; últimos 120 min: 35). Último .mcap de 10-12 a las 04:36:09Z (sigue llegando).
- BATCH-2026-12-09-02 PREPARADO (2026-12-10 ~05:10Z; solo lectura, NADA escrito en `entrega/`): `batch_2026-12-09-02_clips.json` = 89 clips, 22 sesiones completas y anotadas de `09-12-2026` (49.4 GB, 6.165 h): julio 12 sesiones / 54 clips (PACKAGE SOLUTIONS, W002) + Peche octubre 10 sesiones / 35 clips (PECH_W001 7, W002 12, W003 2, W004 13, W005 1). `batch_metadata_2026-12-09-02.json` (con `--extra-partner-map`/`--extra-device-map`).
  NOTA: la sesión `20261014_231702_e582dc2f` (8 clips; llegó 09-dic 23:49Z, no estaba en mis mapas) la AÑADÍ a los mapas como Peche POR INFERENCIA MÍA (device 1f1b2762 = PECH_W002 ya confirmado, calibración device, misma tarea de costura; leído con `probe_sitio.py`); pendiente que el usuario lo confirme. `grupos_partner_extra.json` 40 grupos, `grupos_device_extra.json` 35.
  Paquete VM `vm_batch_2026-12-09-02/` (md5 local == VM). Sondeo [V] 89/89 ok (17 s): TODOS `device`/`measured` (sin `batch`); device de cada .mcap == worker del metadata en los 89. Dry-run 89/89 verificados, 0 errores (~3 min), 6.165 h / 49.4 GB. `partners.json` sin cambios. Pendiente: aprobación para escribir en `entrega/batch-2026-12-09-02` y, aparte, copia al vendor.
- BATCH-2026-12-09-02 ESCRITO EN `entrega/` (aprobado por el usuario, que también confirmó que `20261014_231702_e582dc2f` es de Peche; ejecutado por mí en la VM, 2026-12-10 ~05:10-05:20Z; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-09-02/` = 89 clips `-idN`, 22 sesiones completas (julio 12 / 54 clips PACKSOL + Peche octubre 10 / 35 clips),
  49.4 GB, 6.165 h (22194.22 s) [V]. Flujo: prueba de 6 clips (el más corto de cada device: 069df8d8, 1f1b2762, 4c41d14b, 635d1e1d, bcba613d, d2a16853; 35 s), verificada desde GCS, lote de 83 (~8 min, `--jobs 3`, 0 fallos). Workdir VM `~/restore/vm_batch_2026-12-09-02/wd-real` (respaldos summary-6.json/results-6.jsonl). Verificado desde GCS: 446 objetos (89x5 + manifest),
  89 carpetas == lista; md5+tamaño de los 89 .mcap == origen actual; manifest 89 filas (ids únicos == lista, ordenado, sha256 64 hex y únicos, suma de duraciones == VM; flags []; task_category: 54 "Labeling" + 35 "Garment making / sewing"); 89 sidecars == metadata (con defaults; site_id PACKSOL 54 / PECH 35), scope device/measured en los 89, calibración plana == full, anotaciones == original salvo `clip_id`;
  en la VM, muestra de 12 (+6 de prueba): sha256 del manifest == sha256 recalculado del destino y `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 71, lectores externos/QC, aceptación del cliente. Pendiente: aviso y aprobación del usuario para la copia al vendor.
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-10 ~05:30Z): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-09-02/` (`gcloud storage cp -r --no-clobber gs://nurvai-mind/entrega/batch-2026-12-09-02 gs://mind-vendor-nurvai/nurvai-delivery/`, ~5 s). [V] releído: 446 objetos == origen (0 faltan, 0 sobran), md5 + tamaño + crc32c idénticos; 89 carpetas, 89 .mcap + `manifest.jsonl`; 49.4 GB.
  Vendor: 10-28-tb 36, 11-01 2641, 12-08-01 931, 12-08-02 1356, 12-08-03 1506, 12-09-01 1426 (intactos), 12-09-02 446. NO verificado: región del bucket del vendor, recepción/aceptación del cliente. Entregado con `-idN`: 1132 clips (758 de 08-12 + 285 + 89 de 09-12), 79.89 h (56.08 + 17.64 + 6.17). Pendiente: `batch-2026-12-10-01` (Peche, carpeta 10-12, aún recibiendo/anotándose) y confirmar PECH_W006-W008.
- LOTE QUE FALTA = `batch-2026-12-10-01` (2026-12-10 14:28Z, solo lectura/local; NADA escrito en `entrega/`): `10-12-2026` = 219 .mcap, 37 sesiones, 15.48 h, 128.8 GB; TODO anotado (219 `done`, 0 fallidos; última anotación 07:50Z); dejó de recibir (último .mcap 05:21:55Z, hace ~9 h); 0 sesiones incompletas/a medias. `batch_2026-12-10-01_clips.json` (219 clips) generado.
  Entre el último análisis y hoy llegaron 55 clips / 12 sesiones más; 7 sesiones no estaban en el mapa de partner y 12 sin device: se leyeron en la VM (74 clips, 5.255 h, todos device/measured; devices 635d1e1d 42 clips = PECH_W003, 1f1b2762 17 = W002, 069df8d8 15 = W001; todos ya conocidos) y se AÑADIERON a `grupos_partner_extra.json` (40 -> 47, "Peche", POR INFERENCIA: el usuario dijo que 10-12 es de Peche pero esas 7 llegaron después) y
  `grupos_device_extra.json` (35 -> 47). Respaldos `*.pre-faltantes.json`. Vista previa del metadata (copia de partners.json, no guardada): 219 clips; workers W001 41, W002 30, W003 66, W004 45, W005 8, W006 16 (bfcd2b29), W007 10 (c8f22a3a), W008 3 (ce91014d). `partners.json` real sigue con W001-W005. Pendiente del usuario: confirmar PECH_W006-W008 y las 7 sesiones nuevas como Peche; luego guardar, copiar paquete a la VM, sondeo, dry-run y aprobación de escritura.
- BATCH-2026-12-10-01 PREPARADO (2026-12-10 ~14:45Z; solo lectura, NADA escrito en `entrega/`): el usuario confirmó (a) `PECH_W006` (bfcd2b29), `PECH_W007` (c8f22a3a), `PECH_W008` (ce91014d) y (b) que las 12 sesiones de 10-12 añadidas por inferencia (7 sin partner + 5 previas) son de Peche. `partners.json` actualizado con W006-W008 (respaldo `partners.pre-W006.json`; PACKAGE SOLUTIONS intacto).
  `batch_2026-12-10-01_clips.json` = 219 clips, 37 sesiones completas y anotadas de `10-12-2026` (todo Peche), 128.8 GB, 15.481 h; `batch_metadata_2026-12-10-01.json` (PECH_W001 41, W002 30, W003 66, W004 45, W005 8, W006 16, W007 10, W008 3). `entrada/10-12` sin cambios entre 14:28Z y 14:37Z. Paquete VM `vm_batch_2026-12-10-01/` (md5 local == VM).
  Sondeo [V] 219/219 ok (55 s): TODOS `device`/`measured` (8 devices con calibración propia imu5), device de cada .mcap == worker del metadata en los 219. Dry-run 219/219 verificados, 0 errores (~4 min), 15.481 h / 128.8 GB. Pendiente: aprobación para escribir en `entrega/batch-2026-12-10-01` (8 clips de prueba, uno por device, verificar, lote) y, aparte, copia al vendor.
- BATCH-2026-12-10-01 ESCRITO EN `entrega/` (aprobado por el usuario; ejecutado por mí en la VM, 2026-12-10 ~14:55-15:19Z; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-10-01/` = 219 clips `-idN`, 37 sesiones completas de `10-12-2026` (todo Peche), 128.8 GB, 15.481 h (55729.95 s) [V]. Flujo: prueba de 8 clips (el más corto de cada device: 069df8d8, 1f1b2762, 635d1e1d,
  bcba613d, bfcd2b29, c8f22a3a, ce91014d, d2a16853; 49 s) verificada desde GCS, lote de 211 (~19 min, `--jobs 3`, 0 fallos). Workdir VM `~/restore/vm_batch_2026-12-10-01/wd-real` (respaldos summary-8.json/results-8.jsonl). Verificado desde GCS: 1096 objetos (219x5 + manifest), 219 carpetas == lista; md5+tamaño de los 219 .mcap == origen actual (`entrada/10-12` sigue en 219 .mcap);
  manifest 219 filas (ids únicos == lista, ordenado, sha256 64 hex y únicos, suma de duraciones == VM; flags []; task "manufacturing"/"Garment making / sewing"); 219 sidecars == metadata (con defaults), scope device/measured en los 219, calibración plana == full, anotaciones == original salvo `clip_id`; workers W001 41, W002 30, W003 66, W004 45, W005 8, W006 16, W007 10, W008 3;
  en la VM, muestra de 12 (+8 de prueba): sha256 del manifest == sha256 recalculado del destino y `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 199, lectores externos/QC, aceptación del cliente. Pendiente: aviso y aprobación del usuario para la copia al vendor.
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-10 ~15:30Z): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-10-01/` (`gcloud storage cp -r --no-clobber ...`, ~10 s). [V] releído: 1096 objetos == origen (0 faltan, 0 sobran), md5 + tamaño + crc32c idénticos; 219 carpetas, 219 .mcap + `manifest.jsonl`; 128.8 GB. Vendor: 10-28-tb 36, 11-01 2641, 12-08-01 931, 12-08-02 1356, 12-08-03 1506, 12-09-01 1426, 12-09-02 446 (intactos), 12-10-01 1096.
  NO verificado: región del bucket del vendor, recepción/aceptación del cliente. Total con `-idN` entregado: 1351 clips, 95.37 h (343318.53 s), 780.7 GB, 267 sesiones (08-12: 758 clips/56.08 h; 09-12: 374/23.81 h; 10-12: 219/15.48 h). Todas las carpetas de `entrada/` quedan entregadas completas.
- ORIGEN DE LAS HORAS (2026-12-10, a pregunta del usuario) [V]: las horas del manifest (`duration_sec`) las calcula `export_clips.py::probe` desde el VIDEO del propio .mcap: (timestamp del último frame de `/camera/image/compressed` − el del primero) + 1 frame (1/fps), con el timestamp leído del protobuf `foxglove.CompressedVideo`; NO sale del registro `perception_describe_task.duration_s` ni de `handtrack_segment`/`split_info`.
  Contraste con la duración que declara el pipeline en `delivery_manifest.json` (`segments[].duration_ns`) sobre los 1351 clips entregados: total 95.3663 h en ambos (dif 0.01 s), máx 0.007 s por clip; por lote la dif total es <= 0.13 s.
- LISTADO `<sesión>/<sesión>.mcap` para +15 h de Peche (2026-12-10, solo local): el usuario agregó `peche_qa90_minio-a_15h.csv` (43 sesiones Peche en `minio-a/web-uploads/2026/10/…`, 14.946 h, QA 90.6-95.6 %, tareas SKILL_PECHE_001/002/007; 0 solapes con lo ya generado) y pidió un archivo "como" `mcaps_peche_qa90.txt` (54 líneas `<sesión>/<sesión>.mcap`). Generado `mcaps_peche_qa90_15h.txt` (43 líneas, mismo formato, orden del CSV). Observado [V, `mc ls` solo lectura]: esas 43 sesiones tienen `.mp4/.imu/.vts` crudos + `_pulsar_out/manifest.json|metadata.json` pero NINGÚN `.mcap` todavía (aún sin procesar). Entregado hasta hoy 95.37 h; +14.95 h = 110.3 h (para 100 h bastan ~4.63 h).
- LLEGADA DE LOS +15 h (2026-12-10 20:25Z, solo lectura) [V]: lo nuevo que llega a `entrada/10-12-2026/` ES el resultado del procesamiento de las 43 sesiones del CSV `peche_qa90_minio-a_15h.csv`. Hasta ahora llegaron 3 clips (2 sesiones: `20261014_231702_07a2ca13` 2 clips 0.090 h y `20261014_231702_992fc4dd` 1 clip 0.065 h = 0.155 h; 20:16-20:21Z), YA ANOTADOS (watcher `done`), completos según su delivery_manifest;
  siguen sin estar en `grupos_partner_extra.json`/`grupos_device_extra.json` (device esperado 1f1b2762 por su ruta; partner Peche por el CSV). `entrada/` = 1354 .mcap (08-12 758, 09-12 374, 10-12 222), sin carpeta `11-12`. En MinIO (`web-uploads/.../_pulsar_out/`): 40 de 43 sesiones ya tienen `post/format_ingest_trinet_mono` y `post/perception_describe_task`; ninguna tiene aún `recording.mcap`/entregable en MinIO (el mcap llega a GCS al final del pipeline).
  Para 100 h faltan 100 - 95.366 = 4.634 h; llevamos 0.155 h (3 %). Ritmo de llegada no medible aún (2 sesiones en 5 min).
- VIGILANCIA (2026-12-10 20:35Z, solo lectura): `vigilar_100h.py` corre como tarea de fondo del harness (log `vigilancia_100h.log`; la 1ª versión con nohup quedó fuera de seguimiento y se relanzó): cada 10 min lista `entrada/` y `annotated/`, cuenta clips/sesiones NUEVOS (no entregados) y horas LISTAS (sesión completa en entrada y toda anotada); termina al llegar a 4.634 h listas (100 − 95.366) o a los 115 min. Prueba de un ciclo OK (3 clips / 2 sesiones / 0.154 h listas).
- VIGILANCIA DETENIDA (usuario, 2026-12-10 ~20:55Z): `vigilar_100h.py` se detuvo (ciclo de 10 min "muy prolongado"); el script y su log (`vigilancia_100h.log`, caché `.vigilancia_100h/`) se conservan en la carpeta. Los conteos se hacen ahora a demanda con un listado fresco. Último conteo (20:52Z): 12 clips / 7 sesiones / 0.721 h recibidos (listas 0.669 h en 6 sesiones; esperando anotación 0.052 h en 1 sesión) de 4.634 h necesarias para 100 h.
- VIGILANCIA con ciclo de 3 min (usuario, 2026-12-10 ~21:03Z): `vigilar_100h.py --cada-min 3 --max-min 115` como tarea de fondo del harness (log `vigilancia_100h.log`). Primero se probó con ciclo de 1 min (el usuario lo cambió a 3); al detener esa versión maté por error el envoltorio de la shell y no el python (PID distinto): se detuvo el python aparte y se verificó que no quedaba ningún proceso. Logs viejos: `vigilancia_100h.anterior.log` (10 min), `vigilancia_100h.1min.log`.
- VIGILANCIA TERMINADA por tiempo (2026-12-10 22:55Z; 115 min; el código de salida 0 del harness era el de `tee`, no del script): último ciclo (22:54Z): 69 clips / 23 sesiones nuevas (de las 43 del CSV); LISTAS 3.690 h (20 sesiones), esperando anotación 0.978 h (3 sesiones), último .mcap 22:51:19Z. Recibido en total 4.668 h >= 4.634 h necesarias para 100 h (95.366 + 4.668 = 100.034 h) cuando se anoten las 3 sesiones pendientes.
  Ritmo de llegada medido 20:16-22:51Z: ~1.8 h/h. Quedan por llegar más sesiones del CSV (14.946 h en total). Pendiente: confirmar anotación de las 3 sesiones, leer el device de cada sesión en la VM (no están en los mapas), armar `batch-2026-12-10-02` (carpeta 10-12) y pedir aprobación de escritura.
- BATCH-2026-12-10-02 PREPARADO (2026-12-10 ~23:30Z; solo lectura, NADA escrito en `entrega/`): pedido del usuario "completar las 100 h" con las +15 h de Peche (`peche_qa90_minio-a_15h.csv`, 43 sesiones; los .mcap procesados llegaron a `entrada/10-12-2026/` entre 20:16Z y 23:04Z+, 28 de 43 hasta ahora). Corte: `batch_2026-12-10-02_clips.json` = 77 clips, 25 sesiones completas y anotadas (todas están en el CSV de las 43),
  41.6 GB, 4.996 h (manifests); acumulado entregado 95.366 + 4.996 = 100.36 h. `grupos_partner_extra.json` 47 -> 72 y `grupos_device_extra.json` 47 -> 72 (respaldos `*.pre-1002.json`); devices d2a16853 (21 clips, W005), bfcd2b29 (17, W006), 1f1b2762 (15, W002), 635d1e1d (10, W003), c8f22a3a (10, W007), bcba613d (4, W004): todos con worker ya confirmado, todos device/measured. `batch_metadata_2026-12-10-02.json` (77 clips, PECH, "Garment making / sewing", gloves false); `partners.json` sin cambios. Paquete VM `vm_batch_2026-12-10-02/` (md5 local == VM).
  Sondeo [V] 77/77 ok; device == worker en los 77; dry-run (ver siguiente línea). OBSERVACIÓN: el CSV declara 5.735 h para estas mismas 25 sesiones y el video procesado suma 4.996 h (-13 %): el CSV da la duración cruda y el pipeline conserva solo las ventanas elegibles (planning_manifest); las 43 sesiones rendirán ~13 h, no 14.95.
- BATCH-2026-12-10-02 ESCRITO EN `entrega/` (aprobado por el usuario; ejecutado por mí en la VM, 2026-12-10 ~23:30-23:42Z; NO copiado al vendor): `gs://nurvai-mind/entrega/batch-2026-12-10-02/` = 77 clips `-idN`, 25 sesiones completas de `10-12-2026` (todo Peche; de las 43 del CSV de +15 h), 41.6 GB, 4.996 h (17986.34 s) [V]. Acumulado entregado con `-idN`: 1351 + 77 = 1428 clips, 95.366 + 4.996 = 100.36 h.
  Incidente: mi 1.er intento de escribir los 6 clips de prueba fue interrumpido por el usuario y el 2.º lo bloqueó el clasificador de permisos ("Undermining Oversight"); NO se buscó otra vía: se informó, el usuario dio autorización explícita en el chat y el reintento del MISMO comando pasó. Flujo: prueba de 6 clips (el más corto de cada device: 1f1b2762, 635d1e1d, bcba613d, bfcd2b29, c8f22a3a, d2a16853; 28 s) verificada desde GCS, lote de 71 (~7 min, `--jobs 3`, 0 fallos).
  Workdir VM `~/restore/vm_batch_2026-12-10-02/wd-real` (respaldos summary-6.json/results-6.jsonl). Verificado desde GCS: 386 objetos (77x5 + manifest), 77 carpetas == lista; md5+tamaño de los 77 .mcap == origen actual; manifest 77 filas (ids únicos == lista, ordenado, sha256 64 hex y únicos, suma de duraciones == VM; flags []; "Garment making / sewing"); 77 sidecars == metadata (con defaults), scope device/measured, calibración plana == full, anotaciones == original salvo `clip_id`; workers W002 15, W003 10, W004 4, W005 21, W006 17, W007 10;
  en la VM, muestra de 12 (+6 de prueba): sha256 del manifest == sha256 recalculado del destino y `calibration_full` == registro del .mcap. NO verificado: sha256 de los otros 59, lectores externos/QC, aceptación del cliente. Pendiente: aviso y aprobación del usuario para la copia al vendor. Quedan por llegar/anotar sesiones de las 43 del CSV (aprox. 15 más).
- COPIA AL VENDOR HECHA (aprobada por el usuario, 2026-12-10 ~23:50Z): `gs://mind-vendor-nurvai/nurvai-delivery/batch-2026-12-10-02/` (`gcloud storage cp -r --no-clobber gs://nurvai-mind/entrega/batch-2026-12-10-02 gs://mind-vendor-nurvai/nurvai-delivery/`, ~5 s). [V] releído: 386 objetos == origen (0 faltan, 0 sobran), md5 + tamaño + crc32c idénticos; 77 carpetas, 77 .mcap + `manifest.jsonl`; 41.6 GB.
  Vendor: 10-28-tb 36, 11-01 2641, 12-08-01 931, 12-08-02 1356, 12-08-03 1506, 12-09-01 1426, 12-09-02 446, 12-10-01 1096 (intactos), 12-10-02 386. NO verificado: región del bucket del vendor, recepción/aceptación del cliente.
  TOTAL con `-idN` entregado al vendor: 1428 clips, 100.36 h (95.366 + 4.996; 8 batches `12-08-01..12-10-02`; ver tabla en la conversación) — meta de 100 h CUMPLIDA. Quedan ~15 sesiones del CSV de +15 h por llegar/anotar (un posible `12-10-03`).
