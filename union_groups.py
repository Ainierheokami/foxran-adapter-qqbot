"""绑定了互联应用时，同一个群在不同机器人账号下 openid 不同，但 ``union_group_openid`` 相同：
据此把她几个 QQ 机器人账号所在的同一个群绑成一个（宿主的群绑定，可在身份页撤销）。"""

from __future__ import annotations

import asyncio

from app.logger import setup_logger

logger = setup_logger(__name__)

_sessions: dict[str, set[str]] = {}


def note(union_group: str, session_id: str) -> None:
    """记下这个会话的统一群标识；同一标识下出现新会话时绑定。"""
    if not union_group:
        return
    known = _sessions.setdefault(union_group, set())
    if session_id in known:
        return
    others = sorted(known)
    known.add(session_id)
    if others:
        asyncio.get_running_loop().run_in_executor(None, _link, session_id, others[0], union_group)


def _link(session_id: str, other: str, union_group: str) -> None:
    try:
        from app.config.presence_config import get_presence_config
        from app.memory.space_links import link_same_group, session_raw_space

        if get_presence_config().group_link_enabled:
            link_same_group(
                session_raw_space(session_id), session_raw_space(other),
                here_session=session_id, there_session=other, method="union_group_openid",
                evidence={"union_group_openid": union_group},
            )
    except Exception:
        logger.warning("按统一群标识绑定群失败: %s ↔ %s", session_id, other, exc_info=True)
