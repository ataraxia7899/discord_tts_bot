"""짧은 음성을 임시 파일 하나에 보관하는 크기 제한 LRU 캐시."""
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import logging
import tempfile
from typing import BinaryIO
from zlib import crc32

logger = logging.getLogger(__name__)
MAX_TEXT_LENGTH = 32
MAX_ENTRIES = 64
MAX_CLIP_BYTES = 64 * 1024


def cache_key(guild_id: int, text: str, voice: str, rate: str, pitch: str) -> bytes | None:
    text = ' '.join(text.split())
    if len(text) > MAX_TEXT_LENGTH:
        return None
    return sha256(repr((guild_id, text, voice, rate, pitch)).encode()).digest()


@dataclass(frozen=True)
class Clip:
    offset: int
    length: int
    checksum: int
    opus: bool


class AudioCache:
    """이벤트 루프에서만 사용합니다. 모든 파일 접근은 한 항목 크기로 제한합니다."""

    def __init__(self):
        self._file: BinaryIO | None = None
        self._clips: OrderedDict[bytes, Clip] = OrderedDict()

    def has_opus(self, key: bytes | None) -> bool:
        clip = self._clips.get(key)
        return bool(clip and clip.opus)

    def get(self, key: bytes | None) -> bytes | None:
        clip = self._clips.get(key)
        if clip is None or self._file is None:
            return None
        try:
            self._file.seek(clip.offset)
            data = self._file.read(clip.length)
            if len(data) == clip.length and crc32(data) == clip.checksum:
                self._clips.move_to_end(key)
                return data
            logger.warning("손상된 음성 캐시 항목을 제거합니다.")
        except OSError:
            logger.warning("음성 캐시 읽기 실패")
        self._clips.pop(key, None)
        return None

    def put(self, key: bytes | None, data: bytes | bytearray, *, opus=False) -> None:
        if key is None or not data or len(data) > MAX_CLIP_BYTES:
            return
        if key in self._clips and (not opus or self.has_opus(key)):
            return
        previous = self._clips.pop(key, None)
        if previous is None and len(self._clips) >= MAX_ENTRIES:
            _, previous = self._clips.popitem(last=False)
        if previous:
            offset = previous.offset
        else:
            used = {clip.offset for clip in self._clips.values()}
            offset = next(i * MAX_CLIP_BYTES for i in range(MAX_ENTRIES)
                          if i * MAX_CLIP_BYTES not in used)
        try:
            if self._file is None:
                self._file = tempfile.TemporaryFile()
            self._file.seek(offset)
            self._file.write(data)
            self._file.flush()
            self._clips[key] = Clip(offset, len(data), crc32(data), opus)
        except OSError:
            logger.warning("음성 캐시 저장 실패")
            self.close()

    def close(self) -> None:
        self._clips.clear()
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                logger.warning("음성 캐시 정리 실패")
            self._file = None


audio_cache = AudioCache()
