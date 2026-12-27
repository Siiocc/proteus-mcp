# proteus-mcp

给 Proteus 8（ISIS 原理图 + VSM 仿真）用的 MCP 服务器。按本机 **Proteus 8.10**（`D:\Proteus 8 Professional`）逆向实现，已注册到 Claude Code（用户级，名字 `proteus`）。

## 能做什么

| 工具 | 作用 | 是否占用屏幕 |
|---|---|---|
| `proteus_new` / `proteus_open` / `proteus_save` | 新建（复制 `templates/blank.pdsprj`）、打开、保存/另存 | 后台 |
| `proteus_build` | **批量搭电路**：普通元件、连线、网络标号全部**离线写入**工程文件后重新加载（几秒钟）；信号源/终端/仪器/探针仍走界面放置。最后返回元件引脚坐标和网表 | 只有信号源/终端/仪器会短暂前台 |
| `proteus_place` | 放一个元件/终端/信号源/仪器/探针，可同时填属性 | 短暂前台 |
| `proteus_wire` / `proteus_label` | 引脚到引脚连线（ISIS 自动走线）/ 从引脚拉短线并加网络标号 | 短暂前台 |
| `proteus_edit` / `proteus_delete` | 按对话框字段名改属性（Part Value、Frequency (Hz)…）/ 删除 | 短暂前台 |
| `proteus_parts` | 列出每个元件的位置、旋转和**每个引脚的绝对坐标** | 后台 |
| `proteus_netlist` | 编译网表，返回每个网络连了哪些引脚，以及悬空引脚 | 后台 |
| `proteus_sim` / `proteus_run` | 仿真 运行/暂停/停止/单步，或跑 N 秒后暂停 | 后台 |
| `proteus_analyser` | 一键逻辑分析仪：启动仿真→按 Capture→等采满→暂停→截图 | 后台 |
| `proteus_screenshot` | 截原理图画布/整窗/仪器弹窗（PrintWindow，不抓桌面） | 后台 |
| `proteus_command` | 按菜单路径执行任意菜单项（`?` 列出全部） | 后台 |
| `proteus_dialogs` / `proteus_status` / `proteus_pick` | 弹窗处理、状态、往元件库挑选器加器件 | 后台 |

坐标单位是 thou（千分之一英寸），y 向上，(0,0) 是图纸中心，和 ISIS 状态栏显示的数字一致。用 100 的倍数，引脚就落在 0.1 英寸网格上。

## 例子（全减器，已实测）

```json
proteus_build(
  parts=[{"item":"DCLOCK","x":-3500,"y":1200,"kind":"generator",
          "fields":{"Generator Name":"A","Frequency (Hz)":"250"}},
         {"item":"74LS86","x":-1600,"y":1600},
         {"item":"LOGIC ANALYSER","x":2700,"y":300,"kind":"instrument"}],
  wires=[[[-3500,1200],[-3100,1200]]],
  labels=[{"target":[-3300,1200],"name":"A"},
          {"target":"U1:A.A","name":"A"},
          {"target":"LOGIC ANALYSER.A0","name":"A"}])
```

`examples/full_subtractor.py` 是完整的一位全减器搭建脚本（3 个时钟 + 7 个门 + 分析仪，29 根线、29 个标号）。从空白工程开始共约 77 秒，其中大部分是 3 个时钟和分析仪的界面放置；7 个门、29 根线、29 个标号离线写入只要几秒。网表和逻辑分析仪波形都正确（以前全走界面要约 4.5 分钟）。

## 原理（为什么这样做）

- 主窗口是原生 Win32：菜单/工具栏命令用 `WM_COMMAND` 直接发，对话框用控件消息填写，全在后台。
- 选元件对话框是 Qt：往关键字框发 `WM_CHAR` + 回车即可。
- 画布读的是真实光标位置，后台消息点不动，所以放置/连线时会**短暂切到前台、移动鼠标**，结束后还原原来的窗口和光标位置。
- 每次画布操作前先"缩放到整页"，坐标映射由状态栏坐标 OCR（rapidocr）标定一次，缓存在 `out/calibration.json`。
- **离线放元件**：同一器件已放过的，复制它的记录改位置/位号/EID；工程里还没有的，先用 pick 嵌入器件，再按 ISIS 的格式从零生成记录（与 ISIS 自己生成的逐字节一致）。位号按 ISIS 规则（U1:A、U1:B…，门数从库文件的 `*PINOUT` 读）。ROOT.CDB 不用改，ISIS 打开时会自己重建。
- **离线连线**（`proteus_mcp/dsnwrite.py`）：每次保存前后逐字节对比 `ROOT.DSN`，得出导线、网络标号、节点记录和元件引脚指针表的格式（模块顶部注释有详细说明）。写入后先关闭工程再重新打开（直接重开同一个工程会让 ISIS 崩溃），原文件备份为 `*.pdsprj.offline.bak`。`proteus_build(offline=False)` 可退回全界面操作。
- 引脚坐标来自解析 `ROOT.DSN`（`proteus_mcp/dsn.py` 顶部注释写了记录格式），元件位号来自 ISIS 自己编译的 SDF 网表（EID 对应）。
- 仿真状态读 Debug 菜单的使能状态；仪器弹窗的波形画在子窗口里，截图时逐个子窗口拼接。

## 已知限制

- 放置信号源/终端/仪器/探针、改属性、带镜像或其他字段的元件时会占用鼠标几秒，期间别动鼠标；普通元件、连线、标号离线写入，不占用。
- 离线元件只支持 `Part Value` / `Part Reference` 两个字段和 0/90/180/270 度旋转。
- `NOR_3`、`OR_3` 等基本门的第一个实例建议用 `offline=False` 放置（离线生成首个实例时遇到过 Proteus 崩溃），之后可以离线复制。
- 离线连线：一个引脚只能接一根线，多个引脚相连请用同名标号；两端都是引脚且不在一条直线上时，会自动生成简单的直角走线；不支持把线接到已有导线中间。
- 只支持单张图纸；放置失败（位置被占、出图纸）会报错，不会静默。
- 逻辑分析仪默认分辨率 0.5 ms，要约 5 秒仿真时间才采满。
- 只在 Proteus 8.10 + 2560×1600、150% 缩放下测过；换版本要重新验证 DSN 格式。
- 依赖：`pip install -r requirements.txt`。

## 手动注册（已注册过可忽略）

```powershell
claude mcp add -s user proteus -- "C:\Program Files\Python312\python.exe" "D:\Documents\NC\proteus-mcp\run_server.py"
```
