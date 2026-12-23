"""음성 연결 전과 재생 직전에 Discord의 현재 채널 권한을 확인합니다."""
import discord


def can_read(channel, member) -> bool:
    if channel is None or member is None:
        return False
    if isinstance(channel, discord.Thread) and channel.parent is None:
        return False
    permissions = channel.permissions_for(member)
    if not permissions.view_channel:
        return False
    if isinstance(channel, discord.Thread) and channel.is_private():
        return permissions.manage_threads or channel.get_member(member.id) is not None
    return True


def public_channel_name(channel) -> bool:
    """기본 역할 외에 별도의 열람 제한이 있는 채널도 이름을 숨깁니다."""
    if isinstance(channel, discord.Thread):
        if channel.is_private() or channel.parent is None:
            return False
        channel = channel.parent
    return (channel.permissions_for(channel.guild.default_role).view_channel
            and all(rule.view_channel is not False for rule in channel.overwrites.values()))


def audience_allowed(text_channel, room) -> bool:
    """청취자 정보를 확인하지 못할 때도 비공개 대화는 읽지 않습니다."""
    if text_channel is None or room is None:
        return False
    guild = room.guild
    if guild.me is None:
        return False
    members = {m.id: m for m in room.members}
    for user_id in room.voice_states:
        if user_id not in members and user_id != guild.me.id:
            return False
    return all(can_read(text_channel, member) for member in members.values()
               if member.id != guild.me.id)


def connection_issue(text_channel, room):
    me = room.guild.me
    if isinstance(room, discord.StageChannel):
        return "스테이지 채널에서는 읽을 수 없습니다. 일반 음성 채널에 접속해주세요."
    if not me:
        return "봇의 서버 권한을 확인할 수 없습니다."
    permissions = room.permissions_for(me)
    if not (permissions.view_channel and permissions.connect and permissions.speak):
        return "봇에 음성 채널 보기, 연결, 발언 권한이 필요합니다."
    if me.voice and me.voice.mute:
        return "봇이 서버에서 음소거되어 있습니다. 관리자에게 해제를 요청해주세요."
    if (room.user_limit and len(room.voice_states) >= room.user_limit
            and me.id not in room.voice_states and not permissions.move_members):
        return "음성 채널 인원이 가득 찼습니다."
    if not audience_allowed(text_channel, room):
        return "음성 채널의 모든 참여자가 이 채팅을 볼 수 있을 때만 읽습니다."
    return None
