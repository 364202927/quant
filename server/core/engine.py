import asyncio
import traceback
from server.core.task import task
from server.utils import require, path2File, log, evtConnect,switchFn, g_config, kEvt_Engine
kStrategyFile2 = 'server/strategy/'

class engine:
    "量化引擎"

    def __init__(self):
        self.__taskMgr = {}
        evtConnect(kEvt_Engine, self)

    def task(self, strategyName):
        return self.__taskMgr.get(strategyName)

    def show(self):
        print('\n=======当前总运行任务=====')
        for key in self.__taskMgr:
            print(">>", key, self.__taskMgr[key])
        print('==================')

    def getActiveTasks(self):
        taskList = []
        for name, task in self.__taskMgr.items():
            if task.get('active'):
                taskList.append(name)
        return taskList

    def getTasks(self):
        '全部已加载任务(含暂停)的状态快照, 供数据聚合层读取'
        return [{'className': objTask.get('className'), 'active': objTask.get('active'),
                 'tacticsTime': objTask.get('tacticsTime'), 'info': objTask.get('info')}
                for objTask in self.__taskMgr.values()]

    def evtProcess(self, key, *args):
        def _callFn(taskName, fnName, *fnArgs):
            if taskName == 'main':
                fn = getattr(self, fnName)
                if fn:
                    return fn(*fnArgs)
            object = self.__taskMgr.get(taskName)
            if not object:
                return {}
            return object.method(fnName, *fnArgs)
        # print('~~~~engine:call~~',args)
        if not args:
            return None
        return _callFn(*args)

    async def get_task_status(self, task_name: str):
        """获取单个任务状态"""
        # async with self.__lock:
        #     objTask = self.__taskMgr.get(task_name)
        #     if not objTask:
        #         return None
        #     return {
        #         # 'state': task.state(),
        #         'info': objTask.get('info'),
        #         'indicators': objTask.get('indicators'),
        #         'id': objTask.get('id')
        #     }

    # def is_running(self) -> bool:
    #     """检查运行状态"""
    #     return self.__is_running

    # 创建一个任务
    async def _newTask(self, tabStrategy: list[str]) -> None:
        async def _bind(strategyName: str) -> None:
            objTask = task()
            try:
                if await objTask.bind(strategyName):
                    self.__taskMgr[objTask.get("className")] = objTask
            except asyncio.CancelledError:
                raise
            except Exception as exception:
                log(f"策略初始化失败 {strategyName}: {exception}\n{traceback.format_exc()}")

        await asyncio.gather(*(_bind(strategyName) for strategyName in tabStrategy))

    # 加载strategy文件下全部策略
    async def loadTask(self, projectName: str) -> None:
        fileList = path2File(kStrategyFile2 + projectName, '.py')
        taskList = [projectName + '.' + file.split('.')[0] for file in fileList]
        await self._newTask(taskList)

    # 根据策略文件加载
    async def loadTaskList(self, config: dict | None = None) -> None:
        config = config or g_config.startFiles() or {}
        taskList = [f"{project}.{className}" for project, classList in config.items() for className in classList]
        if not taskList:
            log("start.json 未配置策略,跳过任务加载")
            return
        log("加载文件：", taskList)
        await self._newTask(taskList)
