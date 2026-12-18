#!/usr/bin/env python3
"""
mcap_source.py - Frames de un .mcap con canal de video, para frame_sampler.py

Mismo alcance acotado que motion-track-hand-mediapipe (`mcap_io.py`), de donde se tomó el
enfoque; aquí es una reimplementación solo de lectura, no un import entre repos:

- Solo canales con schema protobuf `foxglove.CompressedVideo` (h264/h265). No soporta
  `sensor_msgs/Image`, `foxglove.CompressedImage` ni otros esquemas de imagen.
- El topic nunca se elige en silencio: se autodetecta solo si hay exactamente UN canal con
  ese schema. Con varias cámaras en la misma grabación hay que pasarlo explícito.
- Decodifica con PyAV solo desde el keyframe anterior a cada frame pedido (ver
  sample_mcap_frames), y asume que los frames decodificados corresponden 1:1 en orden a los
  mensajes (no reordena por PTS). Con B-frames el log_time asignado a un frame puede
  desfasarse unos pocos frames; se detecta y se avisa por stderr (validado solo con un
  stream sintético, no con un .mcap real con B-frames).

El timeline del clip es el log_time del canal de video, relativo a su primer mensaje. NO el
del archivo: un .mcap puede traer IMU minutos antes de que arranque la cámara.
"""

import bisect
import io
import json
import logging
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

PathLike = Union[str, Path]

log = logging.getLogger(__name__)

MCAP_EXTENSIONS = (".mcap",)

COMPRESSED_VIDEO_SCHEMA = "foxglove.CompressedVideo"


def is_mcap(path: PathLike) -> bool:
    return Path(path).suffix.lower() in MCAP_EXTENSIONS


def _import_deps():
    # Import diferido: quien solo procesa mp4 no debería necesitar av/mcap instalados.
    try:
        import av
        from mcap.reader import make_reader
        from mcap_protobuf.decoder import DecoderFactory
    except ImportError as err:
        raise RuntimeError(
            f"Soporte .mcap requiere av, mcap y mcap-protobuf-support ({err}). "
            "Instálalos con: pip install -r requirements.txt"
        ) from err
    return av, make_reader, DecoderFactory


def find_video_topics(mcap_path: PathLike) -> List[str]:
    """Todos los topics con schema foxglove.CompressedVideo, en orden del summary."""
    _, make_reader, _ = _import_deps()
    from mcap.exceptions import McapError

    with open(mcap_path, "rb") as f:
        try:
            summary = make_reader(f).get_summary()
        except McapError as err:
            # Los mensajes crudos ("invalid magic", "record has length 7093015960141966704")
            # no dicen qué hacer. Casos reales: un puntero de git-lfs en vez del archivo, o
            # una grabación truncada.
            raise ValueError(
                f"'{mcap_path}' no es un MCAP legible ({type(err).__name__}). ¿Archivo "
                f"truncado/corrupto, o un puntero de git-lfs sin descargar? "
                f"Tamaño: {Path(mcap_path).stat().st_size} bytes."
            ) from err
        if summary is None:
            raise ValueError(
                f"'{mcap_path}' no tiene summary: no se pueden listar sus canales."
            )
        return [
            ch.topic
            for ch in summary.channels.values()
            if (s := summary.schemas.get(ch.schema_id)) is not None
            and s.name == COMPRESSED_VIDEO_SCHEMA
        ]


def resolve_topic(mcap_path: PathLike, topic: Optional[str] = None) -> str:
    """Valida un topic explícito, o autodetecta el único canal de video."""
    topics = find_video_topics(mcap_path)
    if topic is not None:
        if topic not in topics:
            raise ValueError(
                f"El topic '{topic}' no es un canal '{COMPRESSED_VIDEO_SCHEMA}' de "
                f"'{mcap_path}'. Canales de video disponibles: {topics or 'ninguno'}."
            )
        return topic
    if not topics:
        raise ValueError(
            f"'{mcap_path}' no tiene ningún canal '{COMPRESSED_VIDEO_SCHEMA}'. "
            "El soporte de .mcap solo lee ese formato."
        )
    if len(topics) > 1:
        raise ValueError(
            f"'{mcap_path}' tiene {len(topics)} canales '{COMPRESSED_VIDEO_SCHEMA}' "
            f"({', '.join(topics)}): no se puede elegir uno en automático. "
            "Especifica cuál con --mcap-topic (o mcap_topic=...)."
        )
    return topics[0]


def probe_mcap_duration(mcap_path: PathLike, topic: Optional[str] = None) -> float:
    """Segundos entre el primer y el último mensaje del canal de video. Lee los mensajes
    sin decodificar, así que es barato frente a sample_mcap_frames."""
    _, make_reader, _ = _import_deps()
    topic = resolve_topic(mcap_path, topic)
    first = last = None
    with open(mcap_path, "rb") as f:
        for _schema, _channel, message in make_reader(f).iter_messages(topics=[topic]):
            if first is None:
                first = message.log_time
            last = message.log_time
    if first is None or last is None or last <= first:
        raise RuntimeError(
            f"El canal '{topic}' de {mcap_path} no tiene una duración usable "
            "(0 o 1 mensajes)."
        )
    return (last - first) / 1e9


# Start codes Annex B: 00 00 01 <cabecera NAL>. La emulation prevention garantiza que esa
# secuencia no aparece dentro de un payload, así que el escaneo no da falsos positivos.
_START_CODE = re.compile(rb"\x00\x00\x01(.)", re.DOTALL)


def _nal_types(data: bytes, hevc: bool) -> set:
    # Opera sobre el mensaje protobuf crudo: el campo `data` va embebido contiguo, sin
    # transformar, así que los start codes se ven igual que en el stream original.
    if hevc:
        return {(m.group(1)[0] >> 1) & 0x3F for m in _START_CODE.finditer(data)}
    return {m.group(1)[0] & 0x1F for m in _START_CODE.finditer(data)}


def _is_keyframe(types: set, hevc: bool) -> bool:
    # h264: IDR=5. hevc: BLA/IDR/CRA = 16..21.
    return bool(types & set(range(16, 22))) if hevc else 5 in types


def _has_param_sets(types: set, hevc: bool) -> bool:
    return 33 in types if hevc else 7 in types  # SPS


def _index_stream(mcap_path: PathLike, topic: str):
    """Una pasada SIN decodificar: log_time de cada mensaje, el índice desde el cual se
    puede arrancar un decoder para llegar a él (`start_for`), y si el codec es hevc.

    `start_for[i]` es el último mensaje <= i que es keyframe Y trae SPS (así un decoder
    nuevo tiene con qué configurarse). Si ningún keyframe trae SPS salvo el primer mensaje,
    cae a ese: correcto pero decodifica desde el inicio, como antes.
    """
    av, make_reader, DecoderFactory = _import_deps()
    times: List[int] = []
    start_for: List[int] = []
    hevc = None
    last_start = 0
    with open(mcap_path, "rb") as f:
        for schema, channel, message in make_reader(f).iter_messages(topics=[topic]):
            if hevc is None:
                decode = DecoderFactory().decoder_for(channel.message_encoding, schema)
                hevc = decode(message.data).format.lower() in ("h265", "hevc")
            types = _nal_types(message.data, hevc)
            if _is_keyframe(types, hevc) and _has_param_sets(types, hevc):
                last_start = len(times)
            times.append(message.log_time)
            start_for.append(last_start)
    return times, start_for, bool(hevc)


def sample_mcap_frames(
    mcap_path: PathLike,
    timestamps_s: List[float],
    topic: Optional[str] = None,
    *,
    max_dimension: int = 1024,
    jpeg_quality: int = 85,
) -> Dict[float, Tuple[float, bytes]]:
    """Devuelve, por cada timestamp pedido, el primer frame con log_time >= ese instante:
    {pedido: (timestamp_real_s, jpeg)}. Uno que cae tras el último mensaje queda fuera.

    Un stream h264/h265 no admite seek por frame, pero SÍ por keyframe: se indexa el canal
    sin decodificar (que keyframes hay y cuándo), y por cada instante pedido se arranca un
    decoder nuevo en el keyframe anterior y se decodifica solo hasta ahí. Pedidos que caen
    en el mismo tramo comparten la decodificación. Con ~12 frames sobre un clip de 8 min son
    unos cientos de frames decodificados en vez de decenas de miles.

    Se sigue asumiendo correspondencia 1:1 y en orden entre mensajes y frames decodificados
    (sin reordenamiento por B-frames; si los hay se avisa, ver más abajo).
    """
    av, make_reader, DecoderFactory = _import_deps()
    topic = resolve_topic(mcap_path, topic)
    out: Dict[float, Tuple[float, bytes]] = {}
    if not timestamps_s:
        return out

    times, start_for, hevc = _index_stream(mcap_path, topic)
    if not times:
        return out
    t0 = times[0]

    # pedido -> índice del primer mensaje con rel >= pedido; agrupado por punto de arranque.
    groups: Dict[int, List[Tuple[int, float]]] = {}
    for ts in timestamps_s:
        j = bisect.bisect_left(times, t0 + int(round(ts * 1e9)))
        if j >= len(times):
            continue
        groups.setdefault(start_for[j], []).append((j, ts))

    codec_name = "hevc" if hevc else "h264"
    saw_b = False
    with open(mcap_path, "rb") as f:
        reader = make_reader(f, decoder_factories=[DecoderFactory()])
        for start, wants in sorted(groups.items()):
            last = max(j for j, _ in wants)
            # offset del frame buscado dentro del tramo -> pedidos que lo quieren
            by_offset: Dict[int, List[float]] = {}
            for j, ts in wants:
                by_offset.setdefault(j - start, []).append(ts)

            # iter_messages con start_time puede traer antes mensajes con el MISMO log_time
            # que `start` pero índice menor: se descartan para no desalinear el conteo.
            skip = start - bisect.bisect_left(times, times[start])
            ctx = av.CodecContext.create(codec_name, "r")
            produced = 0
            picked: Dict[int, bytes] = {}

            def take(frame) -> None:
                nonlocal produced, saw_b
                if _is_b_frame(frame):
                    saw_b = True
                if produced in by_offset:
                    picked[produced] = _frame_to_jpeg(frame, max_dimension, jpeg_quality)
                produced += 1

            idx = start
            it = reader.iter_decoded_messages(
                topics=[topic], start_time=times[start], end_time=times[last] + 1
            )
            for _s, _c, message, proto in it:
                if skip:
                    skip -= 1
                    continue
                for packet in ctx.parse(proto.data):
                    for frame in ctx.decode(packet):
                        take(frame)
                idx += 1
                if idx > last:
                    break
            # Vaciar el decoder: con delay interno los últimos frames salen solo al flush.
            for packet in ctx.parse(None):
                for frame in ctx.decode(packet):
                    take(frame)
            for frame in ctx.decode(None):
                take(frame)

            for off, tss in by_offset.items():
                # Si el decoder produjo menos frames que mensajes (corrupción), se usa el
                # último disponible en vez de perder el pedido.
                jpeg = picked.get(off) or (picked[max(picked)] if picked else None)
                if jpeg is None:
                    continue
                real_ts = (times[start + off] - t0) / 1e9
                for ts in tss:
                    out[ts] = (real_ts, jpeg)
    if saw_b:
        # El decoder entrega en orden de presentación y los mensajes vienen en orden de
        # decodificación, sin PTS que los reconcilie: el frame k del tramo se etiqueta con
        # el log_time del mensaje k. El desfase es de a lo sumo la profundidad del
        # reordenamiento (unos pocos frames, <0.1 s a 30 fps); el contenido es correcto.
        log.warning(
            "%s usa B-frames: los timestamps pueden desfasarse unos pocos frames "
            "respecto al contenido.",
            Path(mcap_path).name,
        )
    return out


def _is_b_frame(frame) -> bool:
    # pict_type es un int (1=I, 2=P, 3=B) en unas versiones de PyAV y un enum con nombre en
    # otras; `== 3` vale para ambos.
    pt = frame.pict_type
    return getattr(pt, "name", None) == "B" or pt == 3


def _frame_to_jpeg(frame, max_dimension: int, jpeg_quality: int) -> bytes:
    img = frame.to_image()  # PIL.Image
    img.thumbnail((max_dimension, max_dimension))  # solo reduce, conserva aspecto
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=max(1, min(100, jpeg_quality)))
    return buf.getvalue()


# Nombre del registro Metadata que se escribe en el .mcap de salida.
METADATA_NAME = "perception_describe_task"


# Cada cuánto, como mucho, avisa progreso la copia. El `timeout_seconds` de Pulsar acota el
# tiempo ENTRE reportes, y una copia de varios GB sin avisar se lo come entero.
_PROGRESS_EVERY_S = 2.0


def write_with_metadata(
    src_path: PathLike,
    dest_path: PathLike,
    fields: Dict[str, str],
    name: str = METADATA_NAME,
    progress: Optional[Callable[[float], None]] = None,
) -> None:
    """Copia `src_path` a `dest_path` (esquemas, canales, mensajes, attachments y metadata
    previos, intactos) y agrega UN registro Metadata `name` con `fields`.

    Nunca modifica el original. Un registro previo con el mismo `name` (clip ya anotado y
    vuelto a procesar) se reemplaza en vez de duplicarse. Los valores de un Metadata MCAP
    son strings, así que `fields` debe ser Dict[str, str].

    `progress(fraction)` se llama como mucho cada `_PROGRESS_EVERY_S` segundos, con la
    fracción de mensajes copiados (0-1); sin `statistics` en el resumen no hay total y no
    se llama. Es un bucle de Python puro: dentro de un worker con hilos compite por el GIL
    con las demás tareas, por eso el worker usa `write_with_metadata_isolated`.
    """
    from mcap.reader import make_reader
    from mcap.writer import Writer

    if Path(src_path).resolve() == Path(dest_path).resolve():
        raise ValueError("dest_path no puede ser el mismo archivo que el original.")

    with open(src_path, "rb") as fin:
        reader = make_reader(fin)
        summary = reader.get_summary()
        if summary is None:
            raise ValueError(f"'{src_path}' no tiene summary: no se puede copiar.")

        with open(dest_path, "wb") as fout:
            writer = Writer(fout)
            writer.start()
            schema_ids = {
                s.id: writer.register_schema(name=s.name, encoding=s.encoding, data=s.data)
                for s in summary.schemas.values()
            }
            channel_ids = {
                c.id: writer.register_channel(
                    topic=c.topic,
                    message_encoding=c.message_encoding,
                    # schema_id 0 = canal sin schema; se conserva tal cual.
                    schema_id=schema_ids.get(c.schema_id, 0),
                    metadata=dict(c.metadata),
                )
                for c in summary.channels.values()
            }
            stats = getattr(summary, "statistics", None)
            total = stats.message_count if stats is not None else 0
            copied = 0
            last_report = time.monotonic()
            for _s, channel, message in reader.iter_messages():
                writer.add_message(
                    channel_id=channel_ids[channel.id],
                    log_time=message.log_time,
                    data=message.data,
                    publish_time=message.publish_time,
                    sequence=message.sequence,
                )
                copied += 1
                # El reloj se mira cada 512 mensajes: llamarlo por mensaje costaría más que
                # lo que se ahorra.
                if progress is not None and total and copied % 512 == 0:
                    now = time.monotonic()
                    if now - last_report >= _PROGRESS_EVERY_S:
                        last_report = now
                        progress(min(copied / total, 1.0))
            for att in reader.iter_attachments():
                writer.add_attachment(
                    create_time=att.create_time, log_time=att.log_time,
                    name=att.name, media_type=att.media_type, data=att.data,
                )
            for md in reader.iter_metadata():
                if md.name != name:
                    writer.add_metadata(md.name, dict(md.metadata))
            writer.add_metadata(name, fields)
            writer.finish()


class CopyCancelled(RuntimeError):
    """La copia se interrumpió porque quien la pidió ya no espera el resultado."""


def write_with_metadata_isolated(
    src_path: PathLike,
    dest_path: PathLike,
    fields: Dict[str, str],
    name: str = METADATA_NAME,
    on_progress: Optional[Callable[[float], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> None:
    """`write_with_metadata` en un SUBPROCESO, con progreso y cancelación.

    Medido: la copia es un bucle de Python puro, así que con hilos en un mismo proceso las
    copias concurrentes se turnan el GIL (1.2 GB: 24 s sola, 111 s con 4 en hilos, 34 s con 4
    en procesos). Un subproceso por copia las deja correr en paralelo de verdad.

    `on_progress(fraction)` se llama desde el hilo que invoca esta función (nunca desde el
    hijo) y `should_cancel()` se consulta cada ~0.5 s; si da True se mata el subproceso, se
    borra el destino parcial y se lanza CopyCancelled. Cualquier otro fallo también borra el
    destino parcial. Los ValueError del hijo (archivo ilegible, sin summary) se relanzan como
    ValueError; el resto como RuntimeError.
    """
    if Path(src_path).resolve() == Path(dest_path).resolve():
        raise ValueError("dest_path no puede ser el mismo archivo que el original.")

    # `-m mcap_source` desde su propio directorio: no depende de que el cwd del worker o el
    # PYTHONPATH apunten aquí, ni re-importa el módulo principal del worker (que arrancaría
    # otro worker, como haría multiprocessing con "spawn").
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcap_source", str(src_path), str(dest_path), name],
        cwd=str(Path(__file__).resolve().parent),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8",
    )
    lines: "queue.Queue[Optional[str]]" = queue.Queue()

    def _pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line.rstrip("\n"))
        lines.put(None)

    threading.Thread(target=_pump, daemon=True).start()
    tail: List[str] = []
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(fields, ensure_ascii=False))
        proc.stdin.close()
        while True:
            if should_cancel is not None and should_cancel():
                raise CopyCancelled("copia del .mcap cancelada")
            try:
                line = lines.get(timeout=0.5)
            except queue.Empty:
                continue
            if line is None:
                break
            if line.startswith("PROGRESS "):
                if on_progress is not None:
                    on_progress(float(line.split(" ", 1)[1]))
            elif line:
                tail = (tail + [line])[-20:]
        code = proc.wait()
        if code != 0:
            detail = "\n".join(tail) or f"código de salida {code}"
            if any(t.startswith("ERROR ValueError:") for t in tail):
                msg = next(t for t in tail if t.startswith("ERROR ValueError:"))
                raise ValueError(msg.removeprefix("ERROR ValueError: "))
            raise RuntimeError(f"falló la copia del .mcap: {detail}")
    except BaseException:
        # Matar ANTES de borrar: un hijo vivo seguiría escribiendo y recrearía el destino.
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        Path(dest_path).unlink(missing_ok=True)
        raise
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _child_main() -> int:
    """Entrada del subproceso: `python -m mcap_source <src> <dest> <name>`, fields por stdin."""
    src, dest, name = sys.argv[1:4]
    fields = json.loads(sys.stdin.read())
    try:
        write_with_metadata(
            src, dest, fields, name,
            progress=lambda f: print(f"PROGRESS {f:.4f}", flush=True),
        )
    except Exception as err:  # noqa: BLE001
        print(f"ERROR {type(err).__name__}: {err}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_child_main())
