"""pixiv 原图下载器入口。

真实逻辑在 pixiv_dl 包里：
    config.py   路径和运行参数
    api.py      pixiv API 访问、时间分段、重试
    storage.py  SQLite 去重和断点进度
    applog.py   落盘日志
    worker.py   下载任务
    ui.py       tkinter 界面
"""
from pixiv_dl.ui import main

if __name__ == "__main__":
    main()
