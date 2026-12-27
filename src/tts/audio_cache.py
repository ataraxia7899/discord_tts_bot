"""짧은 음성을 임시 파일 하나에 보관하는 크기 제한 LRU 캐시."""
from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from hashlib import sha256
import logging
import os
import tempfile
import time
from typing import BinaryIO
from zlib import crc32

logger = logging.getLogger(__name__)
MAX_TEXT_LENGTH = 32
MAX_ENTRIES = 64
IDLE_SECONDS = 3600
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
    guild_id: int | None
    message_id: int | None
    onset: float | None
    sound_end: float | None


class AudioCache:
    """이벤트 루프에서만 사용합니다. 모든 파일 접근은 한 항목 크기로 제한합니다."""

    def __init__(self):
        self._file: BinaryIO | None = None
        self._clips: OrderedDict[bytes, Clip] = OrderedDict()
        self._access = {}
        self.stats = Counter()
        self.capacity = MAX_ENTRIES

    def disk_bytes(self):
        if self._file is None:
            return 0
        try:
            return os.fstat(self._file.fileno()).st_blocks * 512
        except (AttributeError, OSError, ValueError):
            return None

    def maintain(self, pressure: bool = False) -> None:
        """최근 사용 순으로 만료합니다. 사용량이 높으면 가장 오래된 항목부터 줄입니다."""
        cutoff = time.monotonic() - IDLE_SECONDS
        self.capacity = max(1, self.capacity // 2) if pressure else MAX_ENTRIES
        while self._clips:
            key = next(iter(self._clips))
            expired = self._access[key] <= cutoff
            if not expired and len(self._clips) <= self.capacity:
                break
            self.stats['expired' if expired else 'pressure'] += 1
            self.discard(key)

    def discard(self, key: bytes | None) -> None:
        self._access.pop(key, None)
        clip = self._clips.pop(key, None)
        if not clip or self._file is None:
            return
        if not self._clips:
            self.close()
            return
        try:
            # 빈 슬롯을 마지막 항목으로 채우고 파일 끝을 돌려줍니다. LRU 순서는 유지합니다.
            key, last = max(self._clips.items(), key=lambda pair: pair[1].offset)
            if clip.offset < last.offset:
                self._file.seek(last.offset)
                data = self._file.read(last.length)
                if len(data) != last.length or crc32(data) != last.checksum:
                    self.stats['corrupt'] += 1
                    self.close()
                    return
                self._file.seek(clip.offset)
                self._file.write(data)
                if clip.length > last.length:
                    self._file.write(bytes(clip.length - last.length))
                self._clips[key] = replace(last, offset=clip.offset)
            self._file.truncate(max(c.offset + c.length for c in self._clips.values()))
        except OSError:
            self.close()

    def purge(self, guild_id: int, message_ids=None) -> None:
        for key, clip in list(self._clips.items()):
            if clip.guild_id == guild_id and (message_ids is None or clip.message_id in message_ids):
                self.discard(key)

    @staticmethod
    def _valid_packets(data: bytes) -> bool:
        offset = 0
        while offset < len(data):
            length = int.from_bytes(data[offset:offset + 2])
            if not 0 < length <= 1275:
                return False
            offset += length + 2
        return offset == len(data)

    def onset(self, key: bytes | None) -> float | None:
        clip = self._clips.get(key)
        return clip.onset if clip and clip.opus else None

    def sound_end(self, key):
        clip = self._clips.get(key)
        return clip.sound_end if clip and clip.opus else None

    def has_opus(self, key: bytes | None) -> bool:
        clip = self._clips.get(key)
        return bool(clip and clip.opus)

    def get(self, key: bytes | None) -> bytes | None:
        clip = self._clips.get(key)
        if clip is None or self._file is None:
            self.stats['long' if key is None else 'miss'] += 1
            return None
        if time.monotonic() - self._access[key] >= IDLE_SECONDS:
            self.stats['expired'] += 1
            self.stats['miss'] += 1
            self.discard(key)
            return None
        try:
            self._file.seek(clip.offset)
            data = self._file.read(clip.length)
            if len(data) == clip.length and crc32(data) == clip.checksum:
                self._clips.move_to_end(key)
                self._access[key] = time.monotonic()
                return data
            self.stats["corrupt"] += 1
            logger.warning("손상된 음성 캐시 항목을 제거합니다.")
        except OSError:
            self.stats["io"] += 1
            logger.warning("음성 캐시 읽기 실패")
        self.discard(key)
        return None

    def put(self, key: bytes | None, data: bytes | bytearray, *, opus=False,
            guild_id: int | None = None, message_id: int | None = None,
            onset: float | None = None, sound_end: float | None = None) -> None:
        if key is None or not data:
            return
        if len(data) > MAX_CLIP_BYTES:
            self.stats['oversize'] += 1
            return
        if key in self._clips and (not opus or self.has_opus(key)):
            return
        # 패킷 구조는 저장 시 한 번, 디스크 손상은 읽을 때마다 CRC로 확인합니다.
        if opus and not self._valid_packets(data):
            self.stats["invalid"] += 1
            return
        previous = self._clips.pop(key, None)
        if previous is None and len(self._clips) >= min(self.capacity, MAX_ENTRIES):
            old, previous = self._clips.popitem(last=False)
            self._access.pop(old)
            self.stats['evicted'] += 1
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
            if previous and previous.length > len(data):
                if all(c.offset < offset for c in self._clips.values()):
                    self._file.truncate(offset + len(data))
                else:
                    self._file.write(bytes(previous.length - len(data)))
            self._file.flush()
            self._access[key] = time.monotonic()
            self.stats["opus" if opus else "mp3"] += 1
            self._clips[key] = Clip(offset, len(data), crc32(data), opus, guild_id, message_id, onset, sound_end)
        except OSError:
            self.stats["io"] += 1
            logger.warning("음성 캐시 저장 실패")
            self.close()

    def close(self) -> None:
        self._clips.clear()
        self._access.clear()
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                logger.warning("음성 캐시 정리 실패")
            self._file = None


audio_cache = AudioCache()
