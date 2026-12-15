"""Rewrite a fragmented MP4 recording as a regular (faststart) MP4.

Home Assistant's stream recorder (used by camera.record and by this
integration) writes MP4 files with movflags "frag_keyframe+empty_moov".
The resulting moov box declares a duration of 0 and holds no sample table;
all frames live in moof fragments after it. Desktop players cope with that,
but Android's MediaMetadataRetriever does not, so the HA companion app finds
"0 frames" and shows no video in notifications.

remux_to_regular_mp4() copies the packets (no re-encoding) into a regular MP4
with the moov box at the front, then replaces the original file. The video
track's transform matrix (camera orientation, which HA writes into tkhd) is
carried over byte for byte.

All functions here are blocking and must run in the executor.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator

import av

_LOGGER = logging.getLogger(__name__)

# tkhd ends with: matrix (36 bytes), width (4), height (4).
_TKHD_MATRIX_FROM_END = 44
_TKHD_MATRIX_LEN = 36

_CONTAINER_BOXES = (b"moov", b"trak", b"mdia")


def _iter_boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """Yield (type, offset, size) for the boxes between start and end."""
    index = start
    while index + 8 <= end:
        size = int.from_bytes(data[index : index + 4], "big")
        box_type = data[index + 4 : index + 8]
        header = 8
        if size == 1:
            size = int.from_bytes(data[index + 8 : index + 16], "big")
            header = 16
        elif size == 0:
            size = end - index
        if size < header:
            return
        yield box_type, index, size
        index += size


def _scan_top_level(path: str) -> dict[bytes, tuple[int, int]]:
    """Return {box_type: (offset, size)} for the first of each top-level box.

    Reads only box headers, so it is cheap on large files.
    """
    found: dict[bytes, tuple[int, int]] = {}
    file_size = os.path.getsize(path)
    with open(path, "rb") as file:
        offset = 0
        while offset + 8 <= file_size:
            file.seek(offset)
            header = file.read(16)
            size = int.from_bytes(header[0:4], "big")
            box_type = header[4:8]
            if size == 1:
                size = int.from_bytes(header[8:16], "big")
            elif size == 0:
                size = file_size - offset
            if size < 8:
                break
            found.setdefault(box_type, (offset, size))
            offset += size
    return found


def _video_tkhd_matrix_offset(moov: bytes) -> int | None:
    """Return the offset of the video track's tkhd matrix inside moov bytes."""
    for box_type, trak_off, trak_size in _iter_boxes(moov, 8, len(moov)):
        if box_type != b"trak":
            continue
        tkhd: tuple[int, int] | None = None
        is_video = False
        for t_type, t_off, t_size in _iter_boxes(moov, trak_off + 8, trak_off + trak_size):
            if t_type == b"tkhd":
                tkhd = (t_off, t_size)
            elif t_type == b"mdia":
                for m_type, m_off, _ in _iter_boxes(moov, t_off + 8, t_off + t_size):
                    # hdlr: header(8) version/flags(4) pre_defined(4) handler_type(4)
                    if m_type == b"hdlr" and moov[m_off + 16 : m_off + 20] == b"vide":
                        is_video = True
        if is_video and tkhd is not None:
            return tkhd[0] + tkhd[1] - _TKHD_MATRIX_FROM_END
    return None


def _read_moov(path: str, boxes: dict[bytes, tuple[int, int]]) -> bytes | None:
    if b"moov" not in boxes:
        return None
    offset, size = boxes[b"moov"]
    with open(path, "rb") as file:
        file.seek(offset)
        return file.read(size)


def is_fragmented_mp4(path: str) -> bool:
    """Return True if the file is a fragmented MP4 (has top-level moof boxes)."""
    return b"moof" in _scan_top_level(path)


def _add_stream(output: av.container.OutputContainer, template: av.stream.Stream):
    # PyAV >= 13 has add_stream_from_template; older PyAV (HA 2024.x) used
    # add_stream(template=...).
    if hasattr(output, "add_stream_from_template"):
        stream = output.add_stream_from_template(template)
    else:
        stream = output.add_stream(template=template)
    # The template copy drops the codec tag, which turns HA's "hvc1" H.265
    # (needed by iOS) into "hev1". Keep the source tag.
    if template.codec_context.codec_tag:
        stream.codec_context.codec_tag = template.codec_context.codec_tag
    return stream


def remux_to_regular_mp4(path: str) -> bool:
    """Rewrite a fragmented MP4 as a regular faststart MP4, in place.

    Returns True if the file was rewritten, False if it was already a regular
    MP4. Raises on failure; the original file is left untouched in that case.
    """
    boxes = _scan_top_level(path)
    if b"moof" not in boxes:
        return False

    # Keep the orientation HA wrote into the source file.
    matrix: bytes | None = None
    if (src_moov := _read_moov(path, boxes)) is not None:
        if (m_off := _video_tkhd_matrix_offset(src_moov)) is not None:
            matrix = src_moov[m_off : m_off + _TKHD_MATRIX_LEN]

    tmp_path = path + ".remux.tmp"
    try:
        with av.open(path, "r") as source:
            in_streams = [s for s in source.streams if s.type in ("video", "audio")]
            if not in_streams:
                raise ValueError("no audio or video streams found")
            container_options = {"movflags": "+faststart"}
            if source.streams.video:
                # Keep HA's video timescale so timestamps are copied exactly.
                container_options["video_track_timescale"] = str(
                    int(1 / source.streams.video[0].time_base)
                )
            with av.open(
                tmp_path,
                "w",
                format="mp4",
                container_options=container_options,
            ) as output:
                mapping = {s.index: _add_stream(output, s) for s in in_streams}
                for packet in source.demux(in_streams):
                    if packet.dts is None:  # flush packet
                        continue
                    packet.stream = mapping[packet.stream.index]
                    output.mux(packet)

        if matrix is not None:
            out_boxes = _scan_top_level(tmp_path)
            if (out_moov := _read_moov(tmp_path, out_boxes)) is not None and (
                m_off := _video_tkhd_matrix_offset(out_moov)
            ) is not None:
                if out_moov[m_off : m_off + _TKHD_MATRIX_LEN] != matrix:
                    with open(tmp_path, "r+b") as file:
                        file.seek(out_boxes[b"moov"][0] + m_off)
                        file.write(matrix)
            else:
                _LOGGER.warning(
                    "camera_record_services: could not find video tkhd in remuxed "
                    "'%s'; orientation may be lost",
                    path,
                )

        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass
        raise
    return True
