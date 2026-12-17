import asyncio, time
from server.utils.decoratorTool import extInterface
from server.utils.fileConfig import g_config
from server.utils.logger import log, warn

kCheckInterval = 0.25   # 采样间隔(秒): 4次/秒, 自身开销可忽略, 保证能测出 0.75s 级阻塞
kDefaultThreshold = 0.75 # 告警阈值(秒): 单次迭代实际耗时超过 采样间隔+阈值(合计 1.0s) 才告警
kHeartbeatSec = 60.0    # 心跳间隔(秒): 没有业务事件时也定期打一行, 用于区分"空转"和"卡死"

class watchdog(extInterface):
    "事件循环阻塞探测器: 定期测量loop被占用的滞后时间,超阈值告警"

    def __init__(self):
        super().__init__()
        config = g_config.info().get('watchdog', {})
        self._enable = config.get('enable', True)
        self._threshold = config.get('threshold', kDefaultThreshold)
        self._heartbeat = float(config.get('heartbeat', kHeartbeatSec))
        self._startedAt = time.time()
        self._blocks = 0

    async def run(self) -> None:
        if not self._enable:
            return
        loop = asyncio.get_running_loop()
        lastBeat = loop.time()
        while True:
            t0 = loop.time()
            await asyncio.sleep(kCheckInterval)
            lag = loop.time() - t0 - kCheckInterval
            if lag > self._threshold:
                self._blocks += 1
                # warn(f"[watchdog] 事件循环阻塞 {lag:.2f}s (阈值 {self._threshold}s),"
                #      f"排查同步IO/CPU密集调用")
            # if self._heartbeat <= 0 or loop.time() - lastBeat < self._heartbeat:
            #     continue
            # lastBeat = loop.time()
            # log(f"[watchdog] 心跳 运行{(time.time() - self._startedAt) / 3600:.2f}h "
            #     f"阻塞告警={self._blocks}次 本拍滞后={lag * 1000:.0f}ms")
