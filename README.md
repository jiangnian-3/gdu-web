# gdu-web

Termux 上给 gdu 做的网页前端，磁盘占用分析 + 清理。

界面参考 SD Maid SE（SE2）的 Analyzer：文件夹列表按大小倒序，每行左侧图标、中间两行（名字 / 大小+项目数）、右侧“目录 / 文件”，背景浅绿色条宽度 = 该项大小 / 父目录总大小。交互跟文件管理器一致，但它不是 app，只是个网页。

## 原理

- 扫描引擎只用 gdu，不自己写 Python walk。
- 后端 Python + Flask，调 `gdu -o scan.json` 导出 JSON，解析后建 SQLite 索引，接口只返回一层子项。
- 删除只为清理：先移进 `~/.trash/`，前端二次确认；禁止删 Termux 的 `usr` 及以下，和任何不在 `/data/data/com.termux/files` 下的路径。

## 跑起来（Termux）

```bash
pkg install -y gdu python
bash ~/gdu-web/start.sh
```

然后手机 Firefox 打开：

```
http://127.0.0.1:8001
```

## 文件

- `app.py`：Flask 后端，接口 `/api/scan`、`/api/tree?path=`、`/api/delete`
- `static/index.html`：单页前端，列表 / treemap 可切换
- `start.sh`：一键启动，绑 127.0.0.1:8001

## 注意

- gdu 5.36.1 还没有 `--web`（网页版是 5.37 才加），所以才要这个前端。
- 55 万文件也不一次渲染进 DOM，列表分页 / 虚拟滚动。
