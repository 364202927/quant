import sys,os,pprint,json,threading
from server.utils import kLog,kInfo,kError,kWarn,kEvt_Notify,kCatLog,kCatSignal,kCatOrder,kCatError
from server.utils.fileConfig import g_config,kLogBufType,kCtaLogType
from server.utils.common import str2time,evtFire

_logLock = threading.RLock()

#所有级别统一用触发时间做前缀; 如需改回 类+调用位置 前缀, 恢复下方注释块
#bufTypes: 写入哪些buffer; 系统日志只写logBuffer, 策略日志只写ctaLogBuffer
#cat: 策略日志分类(普通/信号/订单/错误), web 按它筛选与着色; 系统日志不分类
#notify: 为True时把本次消息经 kEvt_Notify 推给全部已激活的第三方通知
def _logBase(tag: str, *args, bufTypes: tuple[str, ...] = (kLogBufType,), notify: bool = False,
             cat: str | None = None) -> None:
    des = '[' + str2time('strNow') + ']' 
    # if tag == kLog:
    #     try:
    #         frame = sys._getframe(2)
    #         fileName = os.path.splitext(os.path.basename(frame.f_code.co_filename))[0]
    #         funcName = frame.f_code.co_name
    #         lineNo = frame.f_lineno
    #         des = f"[{fileName}.{funcName}:{lineNo}]"
    #     except (ValueError, AttributeError):
    #         des = "[Unknown_Location]"
    message = ''.join(map(str, args))
    fullMessage = des + message
    with _logLock:
        # print("~~~~log~~~~~~",g_config.external('console')['enable'])
        for bufType in bufTypes:
            g_config.get(bufType).push(msg=fullMessage, tags=tag, cat=cat)
        # 在锁内派发, 保证多线程写日志时通知顺序与buffer一致
        if notify:
            evtFire(kEvt_Notify, tag, fullMessage)
        toConsole = g_config.external('console')['enable'] == False
    # print 必须在锁外: 终端被选中/管道阻塞时 print 会一直阻塞, 持锁阻塞会把所有写日志的线程一起拖死
    if toConsole:
        print(fullMessage, flush=True)

def log(*msgs, notify: bool = False) -> None:
    _logBase(kLog, *msgs, notify=notify)
def info(*msgs, notify: bool = False) -> None:
    _logBase(kInfo, *msgs, notify=notify)
def warn(*msgs, notify: bool = False) -> None:
    _logBase(kWarn, *msgs, notify=notify)
def err(*msgs, notify: bool = False) -> None:
    _logBase(kError, *msgs, notify=notify)
def logFormat(value, notify: bool = False) -> None:
    _logBase(kLog, "\n", pprint.pformat(value), notify=notify)
def logJson(value, notify: bool = False) -> None:
    _logBase(kLog, "\n", json.dumps(value, indent=4, ensure_ascii=False), notify=notify)

# 策略专用日志: 只进ctaLogBuffer; both=True 同时写logBuffer, 给需要系统可见的场景用
def _ctaBufs(both: bool) -> tuple[str, ...]:
    return (kCtaLogType, kLogBufType) if both else (kCtaLogType,)
def _ctaBase(tag: str, cat: str, *msgs, both: bool, notify: bool) -> None:
    _logBase(tag, *msgs, bufTypes=_ctaBufs(both), notify=notify, cat=cat)
def ctaLog(*msgs, both: bool = False, notify: bool = False) -> None:
    '普通策略日志(默认白色)'
    _ctaBase(kLog, kCatLog, *msgs, both=both, notify=notify)
def ctaSignal(*msgs, both: bool = False, notify: bool = False) -> None:
    '信号日志: 剧本/就位/触发/结构位等'
    _ctaBase(kLog, kCatSignal, *msgs, both=both, notify=notify)
def ctaOrder(*msgs, both: bool = False, notify: bool = False) -> None:
    '订单日志: 开仓/平仓/止盈等成交与仓位动作'
    _ctaBase(kLog, kCatOrder, *msgs, both=both, notify=notify)
def ctaErr(*msgs, both: bool = False, notify: bool = False) -> None:
    '错误日志: 原 ctaWarn + ctaErr 统一归入错误'
    _ctaBase(kError, kCatError, *msgs, both=both, notify=notify)
