import time
from server.core.launcher import launcher
# from server.utils.common import publicIp
# import webbrowser

def main():
    # print("当前ip地址:", publicIp())
    startTime = time.time()
    print(f"系统启动时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(startTime))}")
    try:
        # 启动
        launch = launcher()
        # # 测试任务
        # launch.addProject(projectName='demo')
        # launch.run()
        # *优先使用start文件启动
        launch.start()
    finally:
        stopTime = time.time()
        h, rem = divmod(int(stopTime - startTime), 3600)
        m, s = divmod(rem, 60)
        cost = "".join(f"{v}{u}" for v, u in ((h, "小时"), (m, "分"), (s, "秒")) if v or u == "秒")
        print(f"系统运行时间{cost},stop:{time.strftime('%Y-%m-%d', time.localtime(stopTime))}")

if __name__ == "__main__":
    main()
