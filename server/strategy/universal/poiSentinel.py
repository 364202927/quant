from server.strategy.base.testCTA import *
import time

class poiSentinel(testCTA):
    '长周期poi获取'

    async def load(self) -> None:
        self.regTime("1d", "4h")
        print("~~~~~poiSentinel~~~~~~")

    def update_1d(self, id: str, timeKey: str) -> None:
        print("~~~~1d~~~~~~~~~~", time.strftime("%Y-%m-%d %H:%M", time.localtime()))
    
    def update_4h(self, id: str, timeKey: str) -> None:
        print("~~~~4h~~~~~~~~~~", time.strftime("%Y-%m-%d %H:%M", time.localtime()))

    # 回测入口: 隔离回放逐根调用, 暂无回测逻辑
    def startStrategy(self, kLine):
        return None