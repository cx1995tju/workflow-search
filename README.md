# search

在终端中搜索文件或文本行，把命中结果用作下一轮的搜索范围。打开 Neovim 连续阅读后，可以回到原来的结果列表。

- [DESIGN.md](DESIGN.md) 说明 Scope → Target、Query、集合转换、线性历史和阅读返回。
- [ARCHITECTURE.md](ARCHITECTURE.md) 说明模块分工、依赖选择、执行流程、性能边界和可复现的基准测试。

## 安装与依赖

复制整个仓库，保留 `search` 的可执行权限。没有 pip 依赖。当前验证平台为 macOS 和 zsh。

| 功能 | 依赖 |
|---|---|
| CLI 和交互界面 | Python 3.9+，含标准库 `curses` 和 `fcntl`。交互模式需要终端 |
| 默认文件枚举与忽略规则 | `find`、Git |
| 模糊匹配 | `fzf`，仅使用 `--filter` |
| 正则匹配、扫描文件内容 | ripgrep 的 `rg` |
| 可选输入与操作 | `--lfs` 需要 Git LFS，阅读需要 Neovim，复制需要 `pbcopy`，AI 需要配置的 Agent |
| 命令行回填 | zsh 和 `search.zsh` |

在仓库目录运行以下命令。加载脚本只影响当前 zsh。如需每次启动时加载，可在 `~/.zshrc` 中用绝对路径引用 `search.zsh`。

```zsh
source ./search.zsh
search -h
search 'engine ext:py'
search -d ~/MyWiki -c '"receive CNP" !test'
search -c -r 'timeout|retry'
find . -type f -size +10M -print0 | search -0
```

也可从仓库目录直接执行 `./search`。独立运行时 `!` 输出转义后的参数。使用 `--print` 或 `--print0` 可跳过界面，分别以换行或 NUL 分隔结果。打印模式下命中、无结果、错误分别返回 0、1、2。结果被截断时还会向 stderr 输出 `Partial`。

## 试一次连续搜索

1. 用 `search -d ~/MyWiki 'ext:org'` 查找笔记。按 `Esc` 进入 Normal，用 `s` 手选几项。
2. 按 `c` 在这些文件中查正文，输入 `CNP`。按 `Enter` 用 Neovim 阅读，`]q`、`[q` 切换结果，`q` 返回最后阅读的位置。
3. 按 `Esc /` 在已有匹配行中继续筛选。按 `Esc H` 回到上一步，`L` 恢复下一步。
4. 在 Content 结果中按 `Esc c` 得到去重的所属文件。再按 `Esc c` 可查这些文件的全部正文。要恢复原先的行集合，用 `H`。

## Query

默认从当前目录递归枚举，匹配相对路径。File 默认 Fuzzy，Content 默认 Literal。默认 Smart Case，可用 `-i` 或 `-s` 覆盖。含空格、重定向符号、通配符的 Query 在 Shell 里应整体加单引号。

| 输入 | 含义 |
|---|---|
| `rdma cnp` | AND |
| `rdma \| roce` | OR，分隔符两边留空格 |
| `rdma !test` | 排除 test |
| `"receive CNP"` | 将含空格的文本作为一个匹配项 |
| `name:notes path:network ext:org` | 文件名、相对路径子串或 glob、扩展名 |
| `type:f`、`type:d`、`type:l` | 普通文件、目录、软链接 |
| `size:>1M mtime:<7d atime:>=2h` | 大小、修改时间、访问时间，时间按当前时刻回溯 |

NOT 优先于 AND，AND 优先于 OR。只在 File 模式解析属性条件。Regex 使用整个输入作为 rg 正则，若要限定文件范围，先筛选文件，再转换或收敛。时间单位为 s、m、h、d、w，缺省为天。大小单位为 B、K、M、G，按 1024 进位。

## 操作速查

| 键 | 用途 |
|---|---|
| `Esc` / `i` | Normal / Insert。修改 Query 清除上一轮选择 |
| `Ctrl-R` / `Ctrl-U` | 切换匹配模式 / 清空输入 |
| `Ctrl-J/K`、方向键 | 移动结果光标。Normal 也支持 `j/k`、`gg/G` |
| `s` | Normal 下选择或取消当前项并下移。集合操作优先使用选中项，无选择则使用当前全部命中 |
| `S` | Normal 下全选当前结果，已全选时清空。部分选中时补齐全选 |
| `/` / `c` | 同类型收敛 / 切换类型。创建新节点并进入 Insert |
| `H/L` | 线性历史。回退后新建节点会替换前进分支 |
| `R` | 重新枚举初始范围，以当前 Query 重新开始，清空历史 |
| `p`、`Ctrl-N/P` | 切换预览、上下滚动。窄于 72 列自动隐藏预览 |
| `Enter` | Neovim 阅读。手选时只在已选项间导航 |
| `y` | 用 pbcopy 复制路径或行文本 |
| `!` | 将绝对路径或行文本转义后放回 zsh，等待用户编辑 |
| `a` | 以当前搜索根目录启动 Agent，提供临时结果文件 |
| `gh` / `?` | Normal 下打开当前搜索速查 / 完整按键和查询语法，任意键返回搜索 |
| `q` / `Esc` | Normal 下退出。两种模式均可用 Ctrl-C 退出 |

## 范围及边界

- 默认 `find` 枚举文件、目录和软链接，再用 `git check-ignore --no-index` 应用忽略规则。目录不会在内容搜索阶段再次展开。外部管道按明确指定的路径处理，可用 `find ... -print0` 保留特殊文件名。
- `--hidden` 包含隐藏项，`--no-ignore` 跳过 ignore 检查，`-L` 跟随软链接目录，`--max-depth N` 限制深度。`--git` 和 `--lfs` 可分别选择 Git 跟踪文件及 Git LFS 文件。File Set 只在开始和刷新时枚举。属性按需读取。
- Content 使用 rg 扫描文本，跳过超过 10 MiB 的文件和超过 4 KiB 的行。Literal 和 Regex 上限 10,000 行，Fuzzy 最多取 100,000 行候选。每次扫描最多保留 32 MiB 行文本，实际进程内存还包括路径、历史和工具开销。状态栏出现 Partial 时，后续操作只能使用已取得的结果。
- 界面由 Python 标准库 curses 绘制，fzf 在非交互模式匹配。搜索任务只在当前会话内运行，离开后不保留缓存或历史。Command 行显示主要执行命令，批量路径缩写为 `<File Set>`。

## 配置阅读器与 Agent

- `SEARCH_NVIM` 指定阅读命令。缺省优先使用 `~/usr/nvim/bin/nvim`，再尝试 PATH 中的 nvim。`read.lua` 仅加载在本次阅读进程，`q` 正常退出，不强制丢弃修改。
- `SEARCH_AGENT` 缺省为 `codex`。按 `a` 后，结果存放在临时文件中，子进程环境变量 `SEARCH_CONTEXT` 指向该文件。可以告诉 Agent「读取 $SEARCH_CONTEXT 指向的文件，再分析这些结果」。工具不自动发送问题。若启动器接受文件路径参数，可在配置中用 `{file}` 作为路径占位符。Agent 进程退出后清理文件。

## 验证

在本目录执行 `python3 -B -m unittest -v test_search`。使用临时数据、独立伪终端、无个人配置的 Neovim、zsh 和本地 Agent 替身。测试不调用真实 AI 服务，不写入系统剪贴板。
