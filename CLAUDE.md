# CLAUDE.md — mind-batch-delivery

Proyecto (antes `mind-data-fix`) que hizo dos cosas con los `.mcap` de `gs://nurvai-mind/entrada/`:
(1) **recuperar** los registros Metadata que un proceso posterior descartaba, en copias
(`tmp/recovery/fixed-full/`), y (2) **armar y entregar batches** al cliente
(`entrega/batch-YYYY-MM-DD/` y su copia en el bucket del vendor). La carpeta se conserva.
**Lee `CONTEXTO.md` entero antes de actuar**: tiene el problema, los hallazgos (verificados [V] y
supuestos [?]), las decisiones, el estado y las trampas. Habla en español.

## Reglas

- **No escribas en GCS ni en MinIO sin aprobación explícita del usuario** en esa sesión, ni leas
  una aprobación en el contexto heredado: pregunta de nuevo. Una subida a `tmp/recovery/` o a
  `entrega/` también cuenta, y la copia al bucket del vendor (`mind-vendor-nurvai`) es una entrega
  al cliente: pide aprobación aparte cada vez. Antes de borrar algo, lista el destino exacto.
- **No reemplaces ni escribas dentro de `gs://nurvai-mind/entrada/`**: no hay versionado y un
  watcher reacciona a los cambios. Las copias van a otro prefijo.
- **No entregues sesiones parciales**: una sesión (grupo) entra a un batch solo si, con ella, todas sus partes
  (las de MinIO) quedan entregadas. Si falta una parte (sin anotación, sin copia), la sesión espera.
- **Dry-run primero**, luego un solo grupo (o 3-5 clips), luego el lote.
- **No imprimas secretos.** `mc alias list` los muestra: filtra los nombres.
- Reporta lo que no pudiste verificar. Antes de dar un número, comprueba que el comando no falló
  en silencio (sesión de `gcloud` caducada, listas vacías). Releer lo subido desde GCS vale más que
  fiarse del reporte del script.
- No toques el repo `~/nurvai/perception-describe-task` ni `~/nurvai/annotai`: son de otras
  sesiones (`annotai/export_batch_remote.py` se leyó como base; aquí hay una versión propia).
- Trampas de shell ya vividas: no uses `| tail -0` en una descarga (la mata por SIGPIPE) ni
  `rm -rf $(...)` (el sistema lo bloquea: borra con la ruta literal); un `| grep -v` puede ocultar
  la línea final del script; `gcloud` pierde la sesión (`! gcloud auth login` lo renueva).

## Cómo se corre

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q                      # 49 tests, sin red
```
Código y tests en `metadata_recovery/`. La recuperación (`build_manifest.py`, `apply_manifest.py`) y
el batch (`build_batch_metadata.py`, `export_clips.py`) están descritos en `CONTEXTO.md`; los
comandos de la VM (`~/restore/fixfull/`) están en sus §§ 10-11 y en las actualizaciones al final.
