"""扭矩配方换版漏通知 —— Flask 返检 / 复核系统。

进程模型：``python -m app.server`` 在同一个进程内运行
  * Flask HTTP 服务（返检页 / 配方发布 / 复核控制台）
  * 基于 inotify 的原检验守护线程（监视 data/inbox 测量样例）
  * 复核扫描线程（由 Flask API 在本进程内启动，只读取启动时刻之前的历史记录）
三者共享 RecipeStore 与 RecordLog，因此“在原进程里启动复核”与
“复核暂停期间照常验件”都是进程内的真实并发行为。
"""

__version__ = "1.0.0"
