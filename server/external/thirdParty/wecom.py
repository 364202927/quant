"""企业微信通知模块"""
from server.external.baseNotify import baseNotify
from server.utils import log
from server.utils.decoratorTool import singleton
from server.utils.fileConfig import g_config


@singleton
class wecom(baseNotify):
    """企业微信群机器人(广播)通知服务, webhook 优先取 user.json external.wecom.webhook

    只用 text 类型: 群里的个人微信用户收不到 markdown/template_card, 微信侧会提示"暂不支持此消息"
    """

    WEBHOOK = ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
               "?key=3e8af4ef-d2d4-4174-aa89-730f333bed3f")   # 兜底默认地址, 配置为空时使用

    def __init__(self):
        super().__init__()
        self._webhook = (g_config.external('wecom') or {}).get('webhook') or self.WEBHOOK

    async def send(self, text: str, mentions: list[str] | None = None) -> dict | None:
        """发送文本消息(内容上限2048字节, 企微与微信均可见), mentions 传 ['@all'] 则@所有人"""
        payload = {"msgtype": "text", "text": {"content": text}}
        if mentions:
            payload["text"]["mentioned_list"] = mentions
        data = await self._post_json(self._webhook, payload)
        if data and data.get("errcode"):
            log(f"[WeCom] 发送失败: {data.get('errcode')} {data.get('errmsg')}")
        return data

    async def run(self) -> None:
        """模块只做被动发送, 常驻仅保持session可用"""
        try:
            await self._idle_loop()
        finally:
            await self._close_session()
