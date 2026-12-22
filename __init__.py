from fastapi import APIRouter

from .adapter import QQBotAdapter
from .routes import router as webhook_router

router = APIRouter()
router.include_router(webhook_router)


def register_adapter(registry):
    from app.outbound import outbound_ports
    from .handlers import qqbot_outbound_port

    outbound_ports.register("qqbot", qqbot_outbound_port, owner=__name__)
    adapter = QQBotAdapter()
    registry.register_adapter("qqbot", adapter)


def _open_webhook() -> None:
    """QQ 的回调带不了 WebUI 登录信息：让它绕过登录检查，路由自己验签名。"""
    try:
        from app.api.public_paths import register_public_webhook
    except ImportError:  # 宿主低于 4.15.44：webhook 会被登录检查挡住，只能用 websocket
        return
    from .routes import WEBHOOK_PATH

    register_public_webhook(WEBHOOK_PATH, owner=__name__)


async def enable():
    _open_webhook()
    from .gateway import qqbot_gateway
    await qqbot_gateway.start()


async def disable():
    from app.api.public_paths import unregister_owner
    from .gateway import qqbot_gateway

    unregister_owner(__name__)
    await qqbot_gateway.stop()


async def shutdown():
    await disable()
