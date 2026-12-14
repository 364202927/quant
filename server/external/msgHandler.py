import asyncio
import inspect
import re
from server.utils import switchFn, evtConnect, evtFire, kEvt_Web, kEvt_Engine, rtWeb
from server.utils.fileConfig import g_config, kCtaLogType

kMonitorTask = 'monitorCenter'   # 数据聚合策略: web 需要的策略态与行情都由它统一取
kLogTimePrefix = re.compile(r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\s*')

eMsgId = {
    #set数据,内部通知
    'sPage':10,

    #get数据，获取信息
    'eWebInit':1000, #web初始化
    'ePage_k':1001,  #行情page 
    'ePage_cta':1002, #策略管理page
    'ePage_test':1003, #回测page
    'ePage_order':1004, #订单管理
    'ePage_poi':1005, #行情page POI位
    'ePage_log':1010, #策略日志
    #save数据，设置信息
    'eSaveFile':10000, #保存
    'eStartBackTest':11000,#开启回测
}

class msgHandler:
    "消息事件处理器: 数据由 monitorCenter 统一取, 这里只做页面形状组装与协议转换"

    BACKTEST_TIMEOUT = 600  # 隔离回测最长等待秒数, 仅防策略回调异常导致的永久挂起
    LOG_LIMIT = 100        # 日志首次/兜底返回条数
    LOG_MAX = 200          # 单次日志返回上限
    LOG_MSG_MAX = 2000     # 单条日志截断长度

    def __init__(self):
        self.__page = 0
        evtConnect(kEvt_Web, self)
    
    def idTransform(self, id, msg):
        def initWeb():
            info = g_config.info()
            external = g_config.external() 
            user = {
                "userName": info.get("userName", ""),
                "ccxtRetry": info.get("ccxtRetry", 3),
                "console_e": bool(external.get("console", {}).get("enable", 0)),
                "tg_e": bool(external.get("tg", {}).get("enable", 0)),
                "feishu_e": bool(external.get("feishu", {}).get("enable", 0)),
                'page': self.__page
            }
            apiKey = {
                "market": g_config.marketsApi(),
                "newsletter": g_config.newsletterApi(),
                "ai": g_config.aiApi()
            }
            # 返回数据: user配置 + apiKey配置+start文件
            return {"user": user, "apiKey": apiKey} #todo:还有start文件
        async def initMarketTrends():
            args = msg[0] if msg else []
            coin = str(args[0]).strip() if args else ''
            if not coin:
                return (await self._data('coins')).get('coins') or []
            opts = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            return await self._marketPage(coin, opts)
        async def initStartFile():#策略管理页: 已加载策略 + 策略发布的快照
            data = await self._data('strategies', 'poi')
            return rtWeb({'strategies': data.get('strategies') or [], 'poi': data.get('poi')})
        async def initPoi():#行情页: poiSentinel 快照(含各周期位与开始日期)
            data = await self._data('poi')
            return rtWeb({'poi': data.get('poi')})
        def readLog():#策略日志: 增量读取 ctaLogBuffer, 用 afterId 定位, 不推进共享游标
            opts = msg[0] if msg and isinstance(msg[0], dict) else {}
            return self._logPage(opts.get('afterId'), opts.get('limit'))
        async def initBacktesting():
            strategies = (await self._data('strategies')).get('strategies') or []
            return [item['className'] for item in strategies if item.get('active')]
        def initOrders():
            return
        def saveConfig():#保存设置
            g_config.setConfig(msg[0])
            g_config.saveFile()
            #todo:是否重启服务器
            return
        async def startBackTest():#开启回测: id 0=数据隔离, 1=快速回测, 其他=模拟回测取数(symbol)
            args = msg[0][0] if msg and msg[0] else {}
            return await self._runBackTest(args.get('id'), args.get('selectedTask'))
        return switchFn({eMsgId['eWebInit']: initWeb,
                        eMsgId['ePage_k']: initMarketTrends,
                        eMsgId['ePage_cta']:initStartFile,
                        eMsgId['ePage_test']:initBacktesting,
                        eMsgId['ePage_order']:initOrders,
                        eMsgId['ePage_poi']: initPoi,
                        eMsgId['ePage_log']: readLog,
                        eMsgId['eSaveFile']:saveConfig,
                        eMsgId['eStartBackTest']:startBackTest},
                        key=id)

    # 向 monitorCenter 取领域数据: {item: data}, 未就绪/失败的项为 None
    async def _data(self, *items: str, **args) -> dict:
        rt = evtFire(kEvt_Engine, kMonitorTask, 'query', {'items': list(items), 'args': args})
        if inspect.isawaitable(rt):
            rt = await rt
        if not isinstance(rt, dict):
            return {}
        return {name: (record.get('data') if isinstance(record, dict) else None)
                for name, record in rt.items()}

    async def _marketPage(self, coin: str, opts: dict) -> dict:
        page = (await self._data('market', coin=coin, opts=opts)).get('market')
        if not page:
            return self._emptyGrid() if isinstance(opts.get('grid'), dict) else self._emptyPage()
        return rtWeb(page)

    # 策略日志分页: afterId 命中则取其后的新记录, 否则(首次/已淘汰)返回末尾 limit 条
    def _logPage(self, afterId, limit) -> dict:
        buf = g_config.get(kCtaLogType)
        records = list(buf.buffer()) if buf is not None else []
        count = min(limit, self.LOG_MAX) if isinstance(limit, int) and limit > 0 else self.LOG_LIMIT
        afterId = afterId if isinstance(afterId, str) else ''
        start = next((i + 1 for i, record in enumerate(records) if record.get('id') == afterId), None)
        if start is None:
            start = max(len(records) - count, 0)
        items = [self._logItem(record) for record in records[start:start + count]]
        return {'items': items, 'lastId': items[-1]['id'] if items else afterId, 'total': len(records)}

    @classmethod
    def _logItem(cls, record: dict) -> dict:
        data = record.get('data') or {}
        time = record.get('time')
        message = str(data.get('msg', ''))
        return {'id': record.get('id', ''),
                'time': time.strftime('%Y-%m-%d %H:%M:%S') if hasattr(time, 'strftime') else str(time),
                'cat': data.get('cat') or 'log',
                'msg': kLogTimePrefix.sub('', message, count=1)[:cls.LOG_MSG_MAX]}

    async def _runBackTest(self, id, taskName: str | None = None) -> dict:
        if id == 1:  # 快速回测: 全量一次算完
            return self.callTask(taskName, 'startStrategy')
        if id == 0:  # 数据隔离: 定时器逐段揭示K线
            evtFire(kEvt_Engine, taskName, 'beginTest')
            await self._waitBackTest(taskName)
            return self.callTask(taskName, 'getBacktestResult')
        sample = (await self._data('backtestSample', symbol=str(id))).get('backtestSample')
        return rtWeb(sample) if sample else {'error': '回测取数服务未就绪'}

    # 隔离回放由定时器推进, 轮询到结束后再取结果; 上限避免策略回调异常导致请求永久挂起
    async def _waitBackTest(self, taskName: str) -> None:
        deadline = asyncio.get_running_loop().time() + self.BACKTEST_TIMEOUT
        while True:
            state = evtFire(kEvt_Engine, taskName, 'testState')
            if not state:
                raise RuntimeError(f"任务 {taskName} 不支持数据隔离回测")
            if not state.get('testing'):
                return
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError(f"回测超时(>{self.BACKTEST_TIMEOUT}s)")
            await asyncio.sleep(0.1)

    # 调用engine功能
    def callTask(self, taskName, fnName):
        rt = evtFire(kEvt_Engine, taskName, fnName)
        if taskName =='main':
            return rt
        return rtWeb(rt)

    @staticmethod
    def _emptyPage() -> dict:
        return {'kLine': [], 'start': None, 'end': None, 'hasMore': False, 'depth': None, 'liq': None}

    @staticmethod
    def _emptyGrid() -> dict:
        return {'grid': True, 'start': None, 'end': None, 'liq': None, 'depth': None}

    # 处理web id
    def process(self, id, msg):
        print(f"~~~~~~~~~~[消息处理]~~~~~~~~ 消息ID: {id}, 参数: {msg}")
        rt = self.idTransform(id,msg)
        return rt

    #evt消息
    def evtProcess(self, key, *args):
        id = args[0]
        msg = list(args[1:]) if len(args) > 1 else []
        def setPage():
            self.__page = msg[0] if msg else 0
        if id == eMsgId['sPage']:
            setPage()
            return None
        return self.idTransform(id, msg)
