# 朋友测试的本地诊断

正常通过启动入口运行时，后台自动记录到当前用户目录`data/voice_diagnostics/run-*/events.jsonl`。每次启动独立文件，不修改旧记录、不自动上传或删除；不为诊断调用付费服务。`--check`仍只读，不启用日志。

采用[CPython标准库QueueHandler/QueueListener](https://docs.python.org/3.12/library/logging.handlers.html#queuehandler)的队列写盘，没有新依赖或音频回调。日志包括启动版本/源码指纹、状态与阶段变化、30秒心跳、每轮耗时/PCM字节/打断/播放结果/费用回执的安全字段，以及异常类型、代码文件和行号。API状态码保留，消息正文、异常原文和局部变量不写入新日志。

实时窗口和首次配置窗口都有“导出诊断日志”。根目录“导出诊断日志.cmd”独立运行：使用已有Python导出，Python不可用时仅导出安装日志的网络/依赖/权限/哈希/磁盘异常类别，不下载运行时、不开麦、不请求API。默认保存桌面；已有同名文件不覆写。自定义用户目录可用：

```powershell
powershell.exe -NoProfile -File installers/Export-JarvisLogs.ps1 -UserData "D:\JarvisUser"
```

诊断ZIP按白名单重新投影最近20份各类记录，包含`summary.json`和events/launches/voice/bootstrap下的JSON。保留已观察的失败状态，不将失败改成功。启动器保留的原始stdout/stderr不进入共享ZIP；原生崩溃以启动器实际退出码及最后落盘事件为证，不声称Python异常钩子能捕获所有原生故障。

默认共享包不包含API Key/DPAPI、聊天正文、记忆数据库、录音、截图、设备自定义名称、请求/响应体或浏览URL；不会自动发送。请测试者自己确认并转发ZIP，附大概发生时间、复现操作、预期和实际表现。回答内容或记忆理解问题还需要其自愿提供具体对话例子；指标无法还原已排除的内容。

正在写入的最后一行、损坏JSON、越界链接或大文件可能跳过，summary中报告损坏/大小跳过数。原件仍在本机；单份JSON/日志读取上限16MiB、安装日志8MiB。当前导出是截取已落盘记录，不等同于进程内存快照。写盘失败时界面给出诊断不可写提示，原聊天不因可选字段投影异常停止；它不改变账本、UNKNOWN或云端重试门禁。
