"""최근 짧은 음성만 보관하는 프로세스 전용 LRU 캐시."""
from collections import OrderedDict
from hashlib import sha256
import logging
import tempfile
from typing import BinaryIO

logger = logging.getLogger(__name__)
MAX_TEXT_LENGTH = 32
MAX_ENTRIES = 64
MAX_CLIP_BYTES = 64 * 1024


def cache_key(guild_id: int, text: str, voice: str, rate: str, pitch: str) -> bytes | None:
    if len(text) > MAX_TEXT_LENGTH:
        return None
    return sha256(repr((guild_id, text, voice, rate, pitch)).encode()).digest()


class AudioCache:
    """이벤트 루프에서만 사용합니다. 임시 파일은 닫을 때 자동 삭제됩니다."""

    def __init__(self):
        self._files: OrderedDict[bytes, BinaryIO] = OrderedDict()
        self._opus: set[bytes] = set()

    def has_opus(self, key: bytes | None) -> bool:
        return key in self._opus

    def get(self, key: bytes | None) -> bytes | None:
        if key is None or key not in self._files:
            return None
        clip = self._files[key]
        try:
            clip.seek(0)
            data = clip.read()
            if data:
                self._files.move_to_end(key)
                return data
        except OSError:
            logger.warning("음성 캐시 읽기 실패", exc_info=True)
        self._discard(key)
        return None

    def _discard(self, key: bytes) -> None:
        self._opus.discard(key)
        try:
            self._files.pop(key).close()
        except OSError:
            logger.warning("음성 캐시 정리 실패", exc_info=True)

    def put(self, key: bytes | None, data: bytes | bytearray, *, opus=False) -> None:
        if key is None or not data or len(data) > MAX_CLIP_BYTES:
            return
        if key in self._files and (not opus or key in self._opus):
            return
        if key not in self._files and len(self._files) >= MAX_ENTRIES:
            self._discard(next(iter(self._files)))
        try:
            clip = tempfile.TemporaryFile()
            try:
                clip.write(data)
                clip.flush()
            except OSError:
                clip.close()
                raise
            if key in self._files:
                self._discard(key)
            self._files[key] = clip
            if opus:
                self._opus.add(key)
        except OSError:
            logger.warning("음성 캐시 저장 실패", exc_info=True)

    def close(self) -> None:
        while self._files:
            self._discard(next(iter(self._files)))


audio_cache = AudioCache()
