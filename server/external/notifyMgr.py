"""第三方通知管理器: 订阅 kEvt_Notify, 把日志消息分发给全部已激活的渠道"""
import asyncio
import threading
from collections import deque

from server.external.thirdParty.feishu import feishu
from server.external.thirdParty.telegram import telegram
from server.external.thirdParty.wecom import wecom
from server.utils import evtConnect, kEvt_Notify, warn
from server.utils.decoratorTool import extInterface
from server.utils.fileConfig import g_config

# 渠道名 -> 类; 与 user.json external.<渠道>.enable 同名
kChannels = {'wecom': wecom, 'tg': telegram, 'feishu': feishu}


class notifyMgr(extInterface):
    "通知管理器: 日志 notify=True 时经事件总线分发到全部已激活渠道"

    def __init__(self):
        super().__init__()
        self._pending: deque[tuple] = deque()
        self._lock = threading.Lock()
        self._channels = self._initChannels()
        evtConnect(kEvt_Notify, self)

    # 按user.json external.<渠道>.enable 实例化, 未激活的渠道不创建
    def _initChannels(self) -> list:
        config = g_config.external() or {}
        return [factory() for name, factory in kChannels.items()
                if config.get(name, {}).get('enable')]

    # 事件回调: 只入队, 网络发送全部放到run()的协程里; 无渠道时直接丢弃
    def evtProcess(self, key, *args):
        if not self._channels or len(args) != 2:
            return
        with self._lock:
            self._pending.append(args)

    def _drain(self) -> list:
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
        return items

    async def _sendAll(self, level: str, message: str) -> None:
        text = f'[{level}] {message}'
        for channel in self._channels:
            try:
                await channel.send(text)
            except (OSError, ValueError) as exception:   # 单渠道网络/响应异常不影响其余渠道
                warn(f'[notify] {channel.__class__.__name__} 发送失败: {exception}')

    async def run(self) -> None:
        if not self._channels:
            return
        while True:
            for level, message in self._drain():
                await self._sendAll(level, message)
            await asyncio.sleep(0.5)
