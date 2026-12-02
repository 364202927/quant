from server.strategy.base.testCTA import *
import time

class main(testCTA):
    '伏击型策略，平时完全静止只在猎物踏入POI 区间时出击'

    async def load(self) -> None:
        self.regTime("1h", "15m", "5m")
        print("~~~~~mantis~~~~~~")

    def update_1h(self, id: str, timeKey: str) -> None:
        print("~~~~mantis 1h~~~~~~~~~~", time.strftime("%Y-%m-%d %H:%M", time.localtime()))
    
    def update_15m(self, id: str, timeKey: str) -> None:
        print("~~~~mantis 15m~~~~~~~~~~", time.strftime("%Y-%m-%d %H:%M", time.localtime()))

    def update_5m(self, id: str, timeKey: str) -> None:
        print("~~~~mantis 5m~~~~~~~~~~", time.strftime("%Y-%m-%d %H:%M", time.localtime()))

    # 回测入口: 隔离回放逐根调用, 暂无回测逻辑
    def startStrategy(self, kLine):
        return None