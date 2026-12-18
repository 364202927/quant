from server.utils import evtConnect, evtReturn, evtFireAll, kEvt_GetTime, kEvt_Time, timeFrame2Float, kQueueMinSec, warn
from datetime import datetime
import asyncio, heapq, time

kMaxSleepTime = 60      # 最大休眠时间60秒
kAlignDelayMs = 2000    # 排队通道(>=kQueueMinSec)整点后的固定延迟: 等K线/行情落地,按数据源实测调整
kQueueWaitMaxSec = 60   # 排队通道等待大周期回调完成的上限,防止单个策略挂死拖住所有周期

def _nowMs() -> int:
    return int(time.time() * 1000)

class _timer:
    """定时器基类: 统一排序键(下次触发时间, 大周期优先)"""
    queued = False  # True: 排队通道,大周期先触发并等其回调完成; False: 快通道,不排队
    done = False    # True: 一次性任务已完成,堆里的残留项惰性丢弃

    def __init__(self, intervalMs: int) -> None:
        if intervalMs <= 0:
            raise ValueError(f"定时器间隔必须大于0: {intervalMs}ms")
        self.intervalMs = intervalMs
        self.nextMs = 0

    def next(self) -> datetime:
        return datetime.fromtimestamp(self.nextMs / 1000)

    def __lt__(self, other: "_timer") -> bool:
        return (self.nextMs, -self.intervalMs) < (other.nextMs, -other.intervalMs)

class schedule(_timer):
    """周期定时器: 按网格(epoch整点)对齐,下次时间只由网格和当前时刻决定,不累积漂移"""
    def __init__(self, timeKey: str) -> None:
        # timeKey: '5m' 或 '[MM-DD ]H:interval'(锚点只决定相位,锚点为本地时间)
        anchorStr, _, intervalStr = timeKey.rpartition(':')
        parts = anchorStr.split()
        if len(parts) > 2:
            raise ValueError(f"定时器格式错误: {timeKey}")
        now = datetime.now()
        month, day = map(int, parts[0].split('-')) if len(parts) == 2 else (now.month, now.day)
        super().__init__(int(round(timeFrame2Float(intervalStr) * 1000)))
        self.timeKey = timeKey
        self.pool = []  # 任务ID列表
        self.queued = self.intervalMs >= kQueueMinSec * 1000
        self.__anchorMs = int(datetime(now.year, month, day, int(parts[-1])).timestamp() * 1000) if parts else 0
        self.advance(_nowMs())

    def advance(self, nowMs: int) -> None:
        """计算下一次触发时间: 取严格晚于(now-延迟)的下一个网格点; 卡顿/休眠后自动跳过错过的次数,不追赶"""
        delayMs = kAlignDelayMs if self.queued else 0
        offset = nowMs - delayMs - self.__anchorMs
        self.nextMs = self.__anchorMs + (offset // self.intervalMs + 1) * self.intervalMs + delayMs

    def fire(self) -> list:
        """同步分发事件,返回各receiver产生的异步任务(排队通道据此等待大周期完成)"""
        responses = evtFireAll(kEvt_GetTime, self.timeKey, self.pool.copy())
        return [r for r in responses if asyncio.isfuture(r)]

    def pushId(self, taskId) -> None:
        if taskId not in self.pool:
            self.pool.append(taskId)

    def __repr__(self) -> str:
        return f"{self.timeKey} next={self.next().strftime('%m-%d %H:%M:%S')} tasks={self.pool}"

class oneShot(_timer):
    """单次/重试定时器: 不对齐整点, 回调返回True即完成"""
    def __init__(self, taskId: object, timeKey: str) -> None:
        super().__init__(int(round(timeFrame2Float(timeKey) * 1000)))
        self.taskId = taskId
        self.timeKey = timeKey
        self.advance(_nowMs())

    def advance(self, nowMs: int) -> None:
        self.nextMs = nowMs + self.intervalMs

    def fire(self) -> list:
        self.done = evtReturn(kEvt_GetTime, 'storageSubscribe', self.taskId, self.timeKey) is True
        return []

    def __repr__(self) -> str:
        return f"once:{self.taskId} {self.timeKey} next={self.next().strftime('%m-%d %H:%M:%S')}"

class timerMgr:
    """时间管理器"""

    def __init__(self):
        self.__heap = []        # 最小堆: schedule / oneShot
        self.__schedules = {}   # { '1m': scheduleObj, ... }
        self.__oneShots = {}    # 单次定时器去重表 { (id, timeKey): oneShot }
        evtConnect(kEvt_Time, self)  # 注册事件接收

    def addSchedule(self, timeKey, taskId):
        if timeKey not in self.__schedules:
            objSchedule = schedule(timeKey)
            self.__schedules[timeKey] = objSchedule
            heapq.heappush(self.__heap, objSchedule)
        self.__schedules[timeKey].pushId(taskId)

    def evtProcess(self, key, *args):
        if len(args) < 2:
            return
        taskId, timeKeys = args[0], args[1]
        loop: bool = args[2] if len(args) > 2 else True
        if not isinstance(timeKeys, list):
            timeKeys = [timeKeys]
        if not loop:
            if any((taskId, tk) in self.__oneShots for tk in timeKeys):
                return
            for tk in timeKeys:
                timer = oneShot(taskId, tk)
                self.__oneShots[(taskId, tk)] = timer
                heapq.heappush(self.__heap, timer)
            return
        for tk in timeKeys:
            self.addSchedule(tk, taskId)

    async def run(self):
        '常驻调度: 处理完一批继续等待下一批, 由 launcher 模块监督'
        while True:
            await self._runOnce()

    async def _runOnce(self):
        if not self.__heap:
            await asyncio.sleep(1)
            return
        restMs = self.__heap[0].nextMs - _nowMs()
        if restMs > 0:
            await asyncio.sleep(min(restMs / 1000, kMaxSleepTime))
        nowMs = _nowMs()
        # 阶段一(纯算术): 按(时间,大周期优先)取出所有到期项,先算好各自下次时间再压回堆,后续回调再慢也不影响调度
        due = []
        while self.__heap and self.__heap[0].nextMs <= nowMs:
            item = heapq.heappop(self.__heap)
            if item.done:
                continue
            due.append((item, item.nextMs))
            item.advance(nowMs)
            heapq.heappush(self.__heap, item)
        # 阶段二-快通道(<1m / oneShot): 不排队、不等待
        for item, _ in [d for d in due if not d[0].queued]:
            item.fire()
            # 让本次spawn的回调先跑起来:否则同一批次里更短周期的事件会看到"上一个回调未完成"
            # (任务刚create_task还没step)而被误跳过, 如15s与5s同点触发时5s必被丢
            await asyncio.sleep(0)
            if isinstance(item, oneShot) and item.done:
                self.__oneShots.pop((item.taskId, item.timeKey), None)
        # 阶段二-排队通道(>=1m): 大周期先触发,其异步回调全部完成后才触发下一个; 迟到超过一个周期的直接丢弃
        for item, scheduledMs in [d for d in due if d[0].queued]:
            lateMs = _nowMs() - scheduledMs
            if lateMs >= item.intervalMs:
                warn(f"[timer] {item.timeKey} 迟到{lateMs / 1000:.1f}s已超过一个周期,丢弃本次")
                continue
            tasks = item.fire()
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=kQueueWaitMaxSec)
                if pending:
                    warn(f"[timer] {item.timeKey} 回调超过{kQueueWaitMaxSec}s未完成,继续触发后续周期")
            await asyncio.sleep(0)  # 让出事件循环

    def show(self):
        print('\n=======定时器列表 (Heap)=====')
        for sch in sorted(x for x in self.__heap if not x.done):
            print(f"  {sch}")
        print('==================\n')
