"""디스코드 메시지를 음성으로 읽을 텍스트로 변환합니다."""
from itertools import groupby
import re
from pathlib import PurePath

from .access import public_channel_name
from .pronunciation import count
from .text_preprocessor import (
    CHANNEL_MENTION_PATTERN, ROLE_MENTION_PATTERN, USER_MENTION_PATTERN,
    SECRET, display_name, normalize, preprocess_text, process_spoiler, remove_code_blocks,
)

MAX_MESSAGE_LENGTH = 200


def attachment_label(item) -> str:
    if item.is_spoiler():
        return '스포일러'
    if getattr(item, 'duration', None) is not None:
        return '음성 메시지'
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
    raw = normalize(message.content)
    if SECRET.search(raw):
        return None
    text = remove_code_blocks(process_spoiler(raw))
    target = getattr(getattr(message.reference, 'resolved', None), 'author', None)
    reply = read_names and target and target.id != message.author.id
    if read_names:
        # 답장 또는 작성자 안내에 포함되는 문두의 같은 멘션만 생략합니다.
        leading = USER_MENTION_PATTERN.match(text.lstrip())
        if leading and (leading[1] == str(message.author.id) or (reply and leading[1] == str(target.id))):
            rest = text.lstrip()[leading.end():].lstrip()
            if rest:
                text = rest
    if re.match(r'^!(?:play|skip|stop|pause|resume|queue|shuffle|volume|lyrics|nowplaying)(?:\s|$)', text.strip(), re.I):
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
    # 인접한 동일 링크만 묶어 다른 단어와의 순서를 유지합니다.
    if parts[0]:
        parts[0] = re.sub(r'(?<!\S)링크(?:\s+링크)+(?!\S)',
                          lambda m: '링크 ' + count(str(len(m[0].split())), '개'), parts[0])
    for label, items in groupby(message.attachments, attachment_label):
        n = sum(1 for _ in items)
        parts.append(label if n == 1 else label + ' ' + count(str(n), '개'))
    poll = getattr(message, 'poll', None)
    if poll:
        question = preprocess_text(str(poll.question))
        if question:
            parts.append('투표 ' + question)
    if getattr(message, 'message_snapshots', None):
        parts.append('전달된 메시지')
    parts.extend(preprocess_text(s.name) or '스티커' for s in message.stickers)
    body = ' '.join(filter(None, parts))
    if not body:
        return None
    # 답장 원문을 읽거나 별도의 Discord API 요청을 보내지 않습니다.
    if reply:
        name = display_name(target.display_name)
        body = f'{name} 님에게 답장, {body}'
    if len(body) <= MAX_MESSAGE_LENGTH:
        return body
    cut = body[:MAX_MESSAGE_LENGTH]
    boundary = cut.rfind(' ')
    return cut[:boundary] if boundary > MAX_MESSAGE_LENGTH - 25 else cut.rstrip()
