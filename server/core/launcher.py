import asyncio, signal,traceback
from server.core.engine import engine
from server.core.timerMsg import timerMgr
from server.utils import g_config,log,kOpenMarket,spawnTask
from server.external.thirdParty.webPort import web
from server.external.thirdParty.cli import cli
from server.external.msgHandler import msgHandler
from server.external.notifyMgr import notifyMgr
from server.market import marketMgr
from server.utils.watchdog import watchdog

kWsReadyTimeout = 30  # 等待交易所WS全部就绪的超时秒数,超时后放行避免单个交易所拖死全部策略启动
kRestartDelay = 1.0   # 模块崩溃后的初始重启延迟(秒),指数退避,上限60s
kShutdownTimeout = 10.0  # 停机时排空在途订单的超时秒数

class launcher:
    """启动器 - 初始化并协调所有模块运行"""

    def __init__(self):
        self.__modules: list = []
        self.__pendingProject: str | None = None  #待加载的测试任务
        self.__pendingStartFile: bool = False     #是否待按start.json加载任务
        self.__stopping = asyncio.Event()
        self.__moduleTasks: list[asyncio.Task] = []
        self.__marketMgr: marketMgr | None = None   #无交易所配置时保持None
        #
        self._initModules()

    def _initModules(self) -> None:
        self.__msgHandler = msgHandler()    #消息转换
        self.__engine = engine()            #策略任务
        self.__modules.append(timerMgr())   #时间调度器: 独立模块,崩溃由_supervise重启
        self.__modules.append(watchdog())
        self.__modules.append(notifyMgr())    # 通知管理器: 订阅 kEvt_Notify, 按配置建渠道

        # 根据配置启用三方模块
        config = g_config.external()
        for key, cls in {'web': web, 'console': cli}.items():
            module_config = config.get(key, {})
            if module_config.get('enable'):
                self.__modules.append(cls())
        # 交易所模块(账号/订单/行情缓存在 marketMgr 内部创建)
        if kOpenMarket and g_config.marketsApi():
            self.__marketMgr = marketMgr()          #交易所(内部持有oms/gateway下单流水线)
            self.__modules.append(self.__marketMgr)
        log("Launcher初始化完成")#,self.__modules)

    def run(self) -> None:
        asyncio.run(self._async_run())

    async def _async_run(self) -> None:
        loop = asyncio.get_running_loop()
        self._installSignalHandlers(loop)
        self.__moduleTasks = [spawnTask(self._supervise(m), name=f"module:{m.__class__.__name__}") for m in self.__modules]
        warmupTask = spawnTask(self._loadTasksWhenReady(), name="loadTasksWhenReady")
        try:
            await asyncio.gather(*self.__moduleTasks, warmupTask, return_exceptions=True)
        except (KeyboardInterrupt, asyncio.CancelledError):
            log("用户中断，正在退出...")
        finally:
            warmupTask.cancel()
            await self._shutdown()

    def _installSignalHandlers(self, loop: asyncio.AbstractEventLoop) -> None:
        def _onSignal():
            if self.__stopping.is_set():
                return
            log("[launcher] 收到停机信号,开始优雅退出...")
            self.__stopping.set()
            for t in self.__moduleTasks:
                t.cancel()
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, _onSignal)
        except (NotImplementedError, AttributeError):
            pass  # Windows事件循环不支持add_signal_handler,退化为默认KeyboardInterrupt处理

    # 模块崩溃后指数退避重启,单个模块崩溃不影响其余模块继续运行
    async def _supervise(self, module) -> None:
        delay = kRestartDelay
        while not self.__stopping.is_set():
            try:
                await module.run()
                return  # 模块正常结束(如无交易所配置时的marketMgr.run)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log(f"[{module.__class__.__name__}] 运行异常: {e}")
                traceback.print_exc()
                if self.__stopping.is_set():
                    return
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    # 停机序列由各模块自理(行情WS -> 排空订单 -> 落盘), launcher只负责统一广播停止
    async def _shutdown(self) -> None:
        self.__stopping.set()
        if self.__marketMgr:
            try:
                await self.__marketMgr.shutdown(kShutdownTimeout)
            except Exception as e:
                log(f"[launcher] marketMgr停机异常: {e}")
        for t in self.__moduleTasks:
            if not t.done():
                t.cancel()
        if self.__moduleTasks:
            await asyncio.gather(*self.__moduleTasks, return_exceptions=True)
        log("[launcher] 已停机")

    # 等交易所WS全部连接就绪(marketMgr.ready)后再加载任务(触发task.load/init());没有交易所模块时立即加载
    async def _loadTasksWhenReady(self) -> None:
        if self.__marketMgr:
            try:
                await asyncio.wait_for(self.__marketMgr.ready.wait(), timeout=kWsReadyTimeout)
            except asyncio.TimeoutError:
                log(f"[launcher] 等待交易所WS就绪超时({kWsReadyTimeout}s),跳过等待直接加载任务")
        if self.__pendingProject:
            await self.__engine.loadTask(self.__pendingProject)
        elif self.__pendingStartFile:
            await self.__engine.loadTaskList()

    # 通常用于测试任务
    def addProject(self, projectName: str) -> None:
        self.__pendingProject = projectName
    # 根据start.json读取任务
    def start(self) -> None:
        self.__pendingStartFile = True
        self.run()