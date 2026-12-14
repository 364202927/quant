# 时间单位转换(秒)
eTimeTs = {
    's': 1,
    'm': 60,
    'h': 3600,
    'd': 86400,
    'D': 86400,
}

# pd采样(pandas 3 偏移符: 大写H/M已移除, 月用ME)
eSampleTs = {
    "15m": "15min",
    "30m": "30min",
    "1h": "h",
    "4h": "4h",
    "1D": "D",
    "1W": "W",
    "1M": "ME",
}

# 事件
kEvt_Time = 'evtTime'           # 任务时间设定
kEvt_GetTime = 'evtGetTime'     # 任务时间触发
kEvt_Web = 'evtWeb'             #发送和网络通讯相关的参数
kEvt_Market = 'evtMarket'       #交易所相关
kEvt_Engine = 'evtEngine'       #调用task的方法
kEvt_Notify = 'evtNotify'       #日志通知: logger notify=True 时发到notifyMgr

#log
kLog,kError,kInfo,kWarn = 'log','err','info','warn'
# 策略日志分类: 普通/信号/订单/错误, web 按此筛选与着色
kCatLog,kCatSignal,kCatOrder,kCatError = 'log','signal','order','error'

# 导出常用工具函数和类
from server.utils.recordBuffer import recordBuffer
from server.utils.fileConfig import g_config
from server.utils.pdData import pdData
from server.utils.science import inRange, binanceTimestamp, time2ID,division
from server.utils.decoratorTool import singleton, extInterface
from server.utils.logger import log,info,warn,err,logJson,logFormat,ctaLog,ctaSignal,ctaOrder,ctaErr
from server.utils.common import (
    generateId,
    spot,
    swapU,
    swapC,
    futureU,
    futureC,
    require,
    path2File,
    readFile,
    writeFile,
    switch,
    switchFn,
    switchV,
    evtConnect,
    evtFire,
    evtReturn,
    evtFireAsync,
    evtFireAll,
    # evtQuery,
    split_by,
    slit,
    str2ms,
    reviseTime,
    diff_Pdtime,
    aContainB,
    joinPath,
    getRootName,
    getFileExtension,
    trySwitchFn,
    timeFrame2Float,
    sec2min,
    listFind,
    dictFind,
    utc_now,
    tryCatch,
    tryCall,
    str2time,
    openWeb,
    rtWeb,
    debouncedSaver,
    threadCall,
    spawnTask,
    kQueueMinSec,
    kOpenMarket,
)

__all__ = [
    # common
    'generateId',
    'log',
    'info',
    'warn',
    'err',
    'logFormat',
    'logJson',
    'ctaLog',
    'ctaSignal',
    'ctaOrder',
    'ctaErr',
    'kCatLog',
    'kCatSignal',
    'kCatOrder',
    'kCatError',
    'spot',
    'swapU',
    'swapC',
    'futureU',
    'futureC',
    'require',
    'path2File',
    'readFile',
    'writeFile',
    'switch',
    'switchFn',
    'switchV',
    'evtConnect',
    'evtFire',
    'evtFireAsync',
    'evtFireAll',
    # 'evtQuery',
    'slit',
    'str2ms',
    'reviseTime',
    'diff_Pdtime',
    'aContainB',
    'joinPath',
    'getRootName',
    'getFileExtension',
    'trySwitchFn',
    'timeFrame2Float',
    'sec2min',
    'tryCatch',
    'tryCall',
    'str2time',
    'listFind',
    'dictFind',
    'recordBuffer',
    'openWeb',
    'rtWeb',
    'debouncedSaver',
    'threadCall',
    'spawnTask',
    'kQueueMinSec',
    'kOpenMarket',
    # fileConfig
    'g_config',
    # pdData
    'pdData',
    # science
    'inRange',
    'binanceTimestamp',
    'time2ID',
    'division',
    # decoratorTool
    'singleton',
    'extInterface',
    # enumeration
    'eTimeTs',
    'kEvt_GetTime',
    'kEvt_Time',
    'kEvt_Web',
    'kEvt_Market',
    'kEvt_Engine',
    'kEvt_Notify',
    'eSampleTs',
]
