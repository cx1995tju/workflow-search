# CLI 实现

一个 `search` 进程管理一次会话。文件路径在入口枚举，查询阶段复用这些路径。Python 标准库负责状态与界面，外部程序负责枚举、扫描和模糊匹配。退出后不保留历史、索引或后台服务。

[心智模型](DESIGN.md) 定义用户看到的行为。[安装与依赖](README.md#安装与依赖) 列出运行环境及可选工具。

## 模块与数据流

```text
search.zsh (可选) → search
                     ├─ --print / --print0 → engine → stdout
                     └─ ui → State → Job → engine → rows
                         ↑                          │
                         └────── 更新结果与预览 ─────┘
                         └─ actions → read.lua / pbcopy / zsh / Agent
```

| 文件 | 职责 |
|---|---|
| [search](search) | 解析参数，读取 stdin，切换搜索根目录，选择打印或交互模式 |
| [engine.py](engine.py) | 枚举、Query 解析、属性判断、匹配、去重、扫描上限与子进程取消 |
| [ui.py](ui.py) | curses 绘制、按键、线性历史、异步搜索和阅读返回 |
| [actions.py](actions.py) | 将操作范围交给编辑器、剪贴板、Shell 或 Agent |
| [read.lua](read.lua) | 在阅读进程中定位文件和行，记录最后访问的条目 |
| [search.zsh](search.zsh) | 由父 Shell 接收已转义的参数，用 `print -rz` 放入编辑缓冲区 |

### 选型依据

- **find + Git**。保留熟悉的目录遍历语义，让 Git 判断忽略规则。代价是先遍历再过滤，包含大型忽略目录的项目可能启动较慢。
- **curses + 非交互 fzf**。原型环境限制交互式 fzf 访问 `/dev/tty`。用 curses 统一处理输入、选择、历史和光标，可直接恢复列表，也能在伪终端里测试。fzf 只处理模糊匹配，仍有每次启动及传输候选的成本。
- **会话内存 + 临时文件**。多轮搜索需要恢复结果和选择。只保留当前会话需要的数据，跨进程交接时才写临时文件。没有数据库、长期运行的服务或文件属性缓存。

## 从 Scope 到结果

### 1. 取得文件集合

初始来源按下表顺序决定。默认目录是启动时的工作目录，`-d` 会改变子进程工作目录，因此管道里的相对路径也按该目录解析。

| 来源 | 执行方式 | 边界 |
|---|---|---|
| stdin | 读取路径，按首次出现顺序去重。支持换行或 NUL 分隔 | 直接采用显式路径，不再遍历目录或应用忽略规则 |
| `--git` | `git ls-files -z` | Git 跟踪的文件名 |
| `--lfs` | `git lfs ls-files -n` | LFS 管理的文件名，按行读取 |
| 默认 | `find` 输出 NUL 分隔路径，再调用 `git check-ignore --no-index -z --stdin` | 保留普通文件、目录及软链接。默认排除隐藏项，不沿软链接目录递归 |

默认来源下，`--no-ignore` 跳过 Git 判断。根目录不在 Git 工作区中且存在 `.gitignore` 时，程序会创建临时裸仓库，以搜索目录为工作树执行检查。临时仓库随检查结束清理，搜索目录里不会创建 `.git`。

### 2. 应用 Query

每条记录是 `Row(path, line, text)`。文件记录的行号为 0，内容记录从 1 开始。展示时才把内容格式化为 `path:line: text`，内部保留结构化记录，避免从含冒号的文件名反推位置。

普通 Query 由 `shlex.split` 分词，再拆成 OR 组。组内按 AND 处理，每个条件可以单独取反。File 先执行属性筛选，再匹配路径。多个组的结果按首次出现顺序去重。Regex 模式跳过分词。外部程序通过参数数组启动。

| 匹配对象 | Literal | Regex | Fuzzy |
|---|---|---|---|
| 路径或已有的 Line Set | Python 子串匹配 | 用 NUL 分隔记录，交给 `rg --null-data` | `fzf --filter` 只匹配路径或正文，通过记录编号取回原始行 |
| 从文件展开的 Content | rg 对每个 OR 组预筛一个必要的正向词，Python 复核全部条件 | rg 直接匹配原始表达式 | rg 先取有上限的候选行，再交给 fzf |

例如 `CNP !send | timeout` 会预筛 `CNP` 和 `timeout`，再按组复核。若任一组只有否定条件，预筛要覆盖全部行。文件按批传给 `rg --json`，单批达到 1,000 个路径或路径字节数超过 64 KiB 时提交。

### 3. 管理状态和取消

`State` 保存一层的 Scope、Target、模式、Query、结果、选择、列表位置和截断信息。历史由节点列表和当前位置组成。切换节点直接复用已存结果。文件后来发生变化时，历史行号和文本可能过时。

交互 UI 在主线程处理按键，单个工作线程处理枚举和匹配。编辑文件 Query 时等待约 40 ms，编辑内容 Query 时等待约 100 ms。新输入会取消旧任务，终止活跃的搜索子进程，丢弃已过期的结果。当前任务完成后统一更新列表。

- 修改 File Query 复用路径集合。属性条件按需调用 `os.stat`，可能在多次输入中重复读取。
- 从 File Set 进行 Literal 或 Regex 内容查询时，更换关键词需要重新扫描候选文件。
- 交互式 Content Fuzzy 在当前历史节点保留一份有限的候选行，后续输入复用它。对已有 Line Set 使用 `/` 只筛选已有行。
- `R` 刷新初始来源并重建历史。退出程序后没有跨会话 Resume。

## 外部操作

| 操作 | 数据传递 | 生命周期 |
|---|---|---|
| Read | 暂停 curses，写入路径、行号和起始索引。Neovim 用 `read.lua` 打开目标，切换条目时写回索引 | 编辑器退出后恢复列表位置，删除临时文件。普通 `qall` 会保护未保存修改 |
| Copy | 以换行连接文本或路径，送入 `pbcopy` 的 stdin | 保留当前会话 |
| Shell | 对路径或文本逐项转义。zsh 函数经 `SEARCH_ZLE_OUT` 接收文本，未加载函数时打印到 stdout | 退出搜索后回填，等待用户决定是否执行 |
| AI | 启动 `SEARCH_AGENT`，环境变量 `SEARCH_CONTEXT` 指向结果文件。支持用 `{file}` 向启动器传递文件名 | 只提供上下文，不自动提问。启动的进程退出时删除文件，异步启动器需在退出前读取 |

## 性能与完整性

内容搜索优先保障交互响应。下列数值对应 [engine.py](engine.py) 中的常量。

| 限制 | 当前值 | 生效阶段 |
|---|---:|---|
| 单文件 | 10 MiB | 扫描前跳过更大的文件 |
| 单行 | 4 KiB | 按 UTF-8 字节数判断，超长行跳过 |
| Literal / Regex | 10,000 行 | 保留命中结果 |
| Fuzzy | 100,000 行 | 在模糊匹配前限制候选数量 |
| 文本总量 | 32 MiB | 单次扫描保留的行文本，不含路径、对象开销、子进程及其他历史节点 |

状态栏的 `Partial` 表示已知有截断、跳过或读取失败。派生节点继承这一标记，打印模式通过 stderr 提示。候选截断发生在 Fuzzy 排序之前，范围之外的条目可能更匹配。需要更完整的结果时，先用路径和文件属性缩小集合，再进入 Content。工具以可读取的文本为主，不能依靠零命中判断二进制文件或其他编码的内容。

### Benchmark

基线为提交 `136255a`，macOS 27.0.1 arm64，Python 3.13.3，fzf 0.60.2。下表测量已有候选集上的单次 File Fuzzy 查询，包含 Python 筛选、启动 fzf、传输候选和取回结果。每组预热一次，计时七次取中位数。**不含**目录枚举、读取文件属性、输入防抖和界面绘制。

| Query | 命中比例 | 1 万条 | 10 万条 |
|---|---:|---:|---:|
| `nwr` | 100% | 15.0 ms | 106.3 ms |
| `ext:org rdma` | 100% | 18.4 ms | 144.1 ms |
| `foo` | 0% | 8.0 ms | 42.2 ms |

在仓库根目录运行以下命令可复测。合成路径无需写入磁盘。

```sh
python3 -B - <<'PY'
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from engine import Job, Row, search

opt = SimpleNamespace(case='smart')
for n in (10_000, 100_000):
    scope = tuple(Row(f'notes/{i}/rdma_network.org') for i in range(n))
    for query in ('nwr', 'ext:org rdma', 'foo'):
        def run():
            return search(Job(), opt, scope, 'File', 'Fuzzy', query)
        hits = len(run())
        samples = []
        for _ in range(7):
            start = perf_counter()
            run()
            samples.append((perf_counter() - start) * 1000)
        print(n, query, hits, round(median(samples), 1))
PY
```

功能回归使用 [test_search.py](test_search.py)。在仓库根目录执行 `python3 -B -m unittest -v test_search`。测试覆盖临时文件、管道、忽略规则、转换与截断，并在伪终端中检查按键、zsh 回填和 Neovim 阅读返回。AI 使用本地替身，测试不会向外部服务发送结果。
