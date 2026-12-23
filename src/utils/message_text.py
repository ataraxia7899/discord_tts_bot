"""디스코드 메시지를 음성으로 읽을 텍스트로 변환합니다."""
import re
from pathlib import PurePath

from .access import public_channel_name
from .text_preprocessor import (
    CHANNEL_MENTION_PATTERN, ROLE_MENTION_PATTERN, USER_MENTION_PATTERN,
    display_name, normalize, preprocess_text, process_spoiler, remove_code_blocks,
)

MAX_MESSAGE_LENGTH = 200


def attachment_label(item) -> str:
    if item.is_spoiler():
        return '스포일러'
    mime = (item.content_type or '').lower()
    ext = PurePath(item.filename).suffix.lower()
    if mime == 'image/gif' or ext == '.gif':
        return '움짤'
    if mime.startswith('image/') or ext in {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.svg'}:
        return '이미지'
    if mime.startswith('video/') or ext in {'.webm', '.mp4', '.mov', '.mkv'}:
        return '동영상'
    return '첨부파일'


def message_text(message, read_names: bool) -> str | None:
    # 길이 제한 전에 가려진 전체 구간을 제거합니다.
    text = remove_code_blocks(process_spoiler(normalize(message.content)))
    if re.match(r'^!(?:play|skip|stop|pause|resume|queue)(?:\s|$)', text.strip(), re.I):
        return None
    for pattern, mentions, fallback in (
        (USER_MENTION_PATTERN, message.mentions, '사용자'),
        (ROLE_MENTION_PATTERN, message.role_mentions, '역할'),
        (CHANNEL_MENTION_PATTERN, message.channel_mentions, '채널'),
    ):
        names = {}
        for m in mentions:
            if pattern is CHANNEL_MENTION_PATTERN and not public_channel_name(m):
                continue
            names[str(m.id)] = display_name(getattr(m, 'display_name', None) or m.name)
        text = pattern.sub(lambda match: names.get(match[1], fallback), text)

    parts = [preprocess_text(text)]
    parts.extend(attachment_label(item) for item in message.attachments)
    parts.extend(preprocess_text(s.name) or '스티커' for s in message.stickers)
    body = ' '.join(filter(None, parts))
    if not body:
        return None
    # 답장 원문을 읽거나 별도의 Discord API 요청을 보내지 않습니다.
    target = getattr(getattr(message.reference, 'resolved', None), 'author', None)
    if read_names and target and target.id != message.author.id:
        name = display_name(target.display_name)
        body = f'{name} 님에게 답장, {body}'
    if len(body) <= MAX_MESSAGE_LENGTH:
        return body
    cut = body[:MAX_MESSAGE_LENGTH]
    boundary = cut.rfind(' ')
    return cut[:boundary] if boundary > MAX_MESSAGE_LENGTH - 25 else cut.rstrip()
