#!/usr/bin/env bash
# Baja los task_context.json de MinIO a <dir>/<grupo>.json, para restore_mcap_metadata.py.
#
#   recovery/fetch_task_contexts.sh minio-a/trinet ./task_contexts
#
# Busca <bucket>/**/<grupo>/_pulsar_out/post/perception_describe_task/task_context.json (la
# carpeta del grupo es la clave de unión con GCS). Solo lee de MinIO.
set -euo pipefail
src="${1:?uso: $0 <alias/bucket> <carpeta destino>}"
dest="${2:?uso: $0 <alias/bucket> <carpeta destino>}"
mkdir -p "$dest"
n=0
while IFS= read -r path; do
  group="$(echo "$path" | sed -E 's#.*/([^/]+)/_pulsar_out/post/perception_describe_task/task_context\.json$#\1#')"
  mc cat "$path" > "$dest/$group.json"
  n=$((n + 1))
done < <(mc find "$src" --name task_context.json --path "*/_pulsar_out/post/perception_describe_task/*")
echo "$n task_context.json en $dest" >&2
