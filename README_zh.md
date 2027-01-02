<p align="center">
  <h1 align="center">bashtool</h1>
</p>

<p align="center">
  <a href="https://pypi.org/project/bashtool/"><img src="https://img.shields.io/pypi/v/bashtool?color=green" alt="PyPI"></a>
  <a href="https://test.pypi.org/project/bashtool/"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Fbashtool%2Fjson&query=%24.info.version&label=TestPyPI&color=blue" alt="TestPyPI"></a>
  <a href="https://github.com/Oaklight/bashtool/releases/latest"><img src="https://img.shields.io/github/v/release/Oaklight/bashtool?color=green" alt="Release"></a>
  <a href="https://github.com/Oaklight/bashtool/actions/workflows/ci.yml"><img src="https://github.com/Oaklight/bashtool/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://hub.docker.com/r/oaklight/bashtool"><img src="https://img.shields.io/docker/v/oaklight/bashtool?label=docker&color=green" alt="Docker"></a>
</p>

<p align="center">
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="MIT"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/runtime%20deps-zero-brightgreen.svg" alt="零运行时依赖">
</p>

<p align="center">
  <a href="README_en.md">English</a> | 中文
</p>

**一次 `execute()` 调用——为 LLM Agent 提供安全的 shell 执行。**

bashtool 是一个独立库，为 LLM Agent 提供统一的 shell 命令执行接口。**零运行时依赖**（纯标准库），装到哪里都能用，不会迫使你的项目升级任何依赖。

每次调用都会经过拒绝列表校验、在独立进程组中执行（超时时杀掉整棵进程树）、截断超长输出防止内存爆炸，并返回结构化结果。

## 它做什么

`BashTool.execute()` 通过 `subprocess` 执行 shell 命令，并提供：

- **安全拒绝列表**——20+ 条模式在子进程创建前拦截危险命令（破坏性 `rm`、`eval`/`exec`、fork 炸弹、`git push --force` 等）。`rm` 标志会被归一化，因此 `rm -rf /x`、`rm -r -f /x`、`rm --recursive --force /x` 视为相同；包装链（`sudo -u …`、`env -i`、`nice -n`、`timeout 5`、`xargs`、`busybox`）、`find -exec` 负载、`sh -c`/`bash -lc` 负载、`$(…)`/反引号替换以及 `;`、`&`、`|`、换行符之间的每个片段都会作为独立命令检查（引号内的分隔符视为文本）；分组（`( … )`、`{ …; }`、`!`）和复合关键字会被先剥离，GNU 长选项按唯一前缀匹配（`rm --rec -f`）。`rm` 目标按结构判定，而非绝对路径形态：根目录、系统目录名、不可重装的目录树（`/usr/bin`、`/lib*`、`/boot`、`/dev`、`/var/lib` …）、`$HOME`、`~`、`.`、`..` 以及这些路径的 shell 展开或斜杠变形（`//etc`、`./`、`/et?`、`/{etc,usr}`）会被拦截，而应用子目录（`rm -rf /tmp/build`、`/srv/app/cache`、`/etc/nginx/cache`）和单引号内的危险文本（`echo 'rm -rf /'`）会被放行。受保护目录的相对写法（`rm -rf usr/lib`）不会被解析，因为拒绝列表不知道工作目录。
- **输出截断**——stdout/stderr 限制 64 KB，防止内存耗尽
- **后台任务**——`execute(..., background=True)` 与 `execute_command(..., background=True)` 立即返回任务句柄。可用 `job(job_id, cursor=..., wait=...)` 增量读取 stdout/stderr，或用 `job(job_id, action="cancel")` 终止整个进程组。每个任务每个输出流最多保留 1 MiB（丢弃的字节数通过 `lost_bytes` 报告）；每次轮询每个流最多返回 64 KiB
- **非交互 stdin**——子进程的 stdin 为 `/dev/null`，不会消费调用方的 stdin（服务端使用 MCP stdio 传输时尤其重要）
- **超时**——可配置的正数 wall-clock 超时，杀掉整棵进程树（shell *及其* 启动的所有子进程，含 SIGTERM 宽限期）并抛出 `CommandTimeoutError`。通过 `setsid` 脱离会话的子进程不在进程组内，不会被杀死；其部分输出仍会随异常返回
- **工作目录**——可选 `cwd` 参数，带存在性校验
- **命令位置锚定**——`mkfs`、`dd`、`su`、`chmod`、`chown`、`shutdown`/`reboot`/`halt`/`poweroff`、`kill`、`git push --force` 等模式只匹配实际调用的命令，因此 `echo 'reboot'`、`git commit -m 'mkfs /dev/sda1'` 会被放行；设备重定向和管道到 shell 的检查只在引号外生效

## 为什么

LLM Agent 需要执行 shell 命令，但直接用 `subprocess` 并不安全：一次幻觉产生的 `rm -rf /` 或 `curl | bash` 就可能毁掉宿主机。每个项目各自手写校验既繁琐又容易腐化。

- **拒绝列表优先。** 20+ 条规则在子进程创建前拦截危险命令——递归删除受保护目录、提权、fork 炸弹、管道到 shell 等。
- **结构化 `rm` 分析。** 仅拦截对根目录、系统目录（`/etc`、`/usr/bin`、`/lib*`、`/boot` …）、`$HOME`/`~`、`.`/`..` 及其通配横扫的 `rm -rf`。应用子目录（`/tmp/build`、`/srv/app/cache`、`/etc/nginx/cache`）正常放行。
- **感知 shell 语法。** 包装链（`sudo -u`、`env -i`、`nice`、`timeout`、`xargs`、`busybox`）、`find -exec` 负载、`sh -c` 负载、`$(…)` 替换，以及 `;`、`&`、`|`、`&&`、`||` 之间的每个片段都会被检查；引号内的分隔符视为文本。
- **进程组超时。** 命令在独立 session 中运行；超时时整棵树（shell + 子进程）会被 SIGTERM 优雅杀掉，并抛出携带部分输出的 `CommandTimeoutError`。
- **零运行时依赖。** 只用标准库——无需额外安装，没有 lockfile 冲突。

## 安装

```sh
pip install bashtool                  # 仅核心（零依赖）
pip install bashtool[server]          # + OpenAPI/MCP 暴露（toolregistry-server）
pip install bashtool[server_openapi]  # + FastAPI 网关
pip install bashtool[server_mcp]      # + MCP 传输
```

[toolregistry-hub](https://github.com/Oaklight/toolregistry-hub) 通过可选 extra 依赖已发布的 `bashtool` 包（Hub 在边界处附加工具元数据；包本身保持无依赖）。可选的 `server.py` 仅供独立 `bashtool-server` 入口使用，Hub 不会导入。

## 快速开始

```python
from bashtool import BashTool

result = BashTool.execute("ls -la")
print(result["stdout"])
# {"stdout": "...", "stderr": "", "exit_code": 0, "timed_out": False}
```

指定超时和工作目录：

```python
result = BashTool.execute("echo hello", timeout=30, cwd="/tmp")
```

以异常形式处理超时（部分输出在异常对象上）：

```python
from bashtool import BashTool, CommandTimeoutError

try:
    result = BashTool.execute("sleep 10", timeout=1)
except CommandTimeoutError as exc:
    print(exc.stdout, exc.exit_code, exc.to_dict())
```

仅校验不执行：

```python
from bashtool import validate_command

validate_command("ls -la")           # 通过
validate_command("rm -rf /")         # 抛出 ValueError
```

在需要时绕过拒绝列表（已审计的操作员场景）：

```sh
BASHTOOL_UNSAFE=1 python your_script.py
```

### 实例级 unsafe 控制

默认 `BashTool` 会强制走 deny-list。你可以按实例或按环境禁用它：

```python
from bashtool import BashTool

BashTool().execute("rm -rf /")              # 拦截（默认：env 未设 → 强制校验）
BashTool(unsafe=True).execute("rm -rf /")   # 放行（实例覆盖）
BashTool(unsafe=False).execute("rm -rf /")  # 拦截（即使 env 设为 unsafe）
```

或通过环境变量（整进程生效，适用于已审计的操作员场景）：

```sh
BASHTOOL_UNSAFE=1 python your_script.py   # 该进程禁用 deny-list
```

解析顺序：显式 `unsafe` 参数优先；当 `unsafe=None`（默认）时查 `BASHTOOL_UNSAFE` 环境变量（`"1"`/`"true"`/其他 truthy → unsafe；`""`/`"0"`/`"false"`/未设 → 安全）。`unsafe=None` + env 未设 → 强制校验。

## API

### `BashTool(unsafe=None, *, allow_shell=True, allow_unsafe_shell=True, allowed_commands=None)`

创建工具实例。

- `unsafe`：`None`（默认）——遵循 `BASHTOOL_UNSAFE`；`True` ——该实例禁用
  deny-list；`False` ——即使 env 为 unsafe 也强制校验。
- `allow_shell`：为 `False` 时，原始 shell 调用（`execute`）抛出
  `CommandNotAllowedError`；结构化 `execute_command` 仍可用。
- `allow_unsafe_shell`：为 `False` 时，任何会在 unsafe 模式下运行的调用
  都抛出 `CommandNotAllowedError`。
- `allowed_commands`：`execute_command` 的可执行文件白名单；默认为
  `DEFAULT_ALLOWED_COMMANDS`。

这些是调用时能力门控：工具仍保持注册和暴露，被拒绝的调用会带原因抛出
`CommandNotAllowedError`。

```python
tool = BashTool(unsafe=True)  # 在 toolregistry-hub 中通过 tools.yaml kwargs: {unsafe: true} 传入
structured = BashTool(allow_shell=False, allowed_commands=["git", "rg"])
```

### `BashTool.execute(command, timeout=120, cwd=None, background=False) -> dict`

执行 shell 命令并返回结果。

- **command** (`str`): Shell 命令字符串。
- **timeout** (`int`): 正数的超时秒数，默认 120。零、负数或非数字会在进程启动前抛 `ValueError`。
- **cwd** (`str | None`): 工作目录，默认当前进程目录。
- **background** (`bool`): 为 `True` 时异步启动并立即返回 `{"job_id": "...", "running": True}`，通过 `job()` 轮询或取消。

返回含 `stdout`、`stderr`、`exit_code`、`timed_out` 的 `dict`（正常返回时 `timed_out` 恒为 `False`——超时会抛异常）；`background=True` 时返回任务句柄字典。

若命中危险模式或 `timeout` 非正数抛 `ValueError`，`cwd` 不存在抛 `FileNotFoundError`，后台任务数量超限抛 `RuntimeError`，前台超时抛 `CommandTimeoutError`（后台超时通过 `job()` 报告）。超时异常携带超时前已写入的部分 `stdout`/`stderr`，以及 `exit_code == -1` 和 `to_dict()`（供需要旧返回形态的调用方使用）：

```python
try:
    result = BashTool.execute("sleep 10", timeout=1)
except CommandTimeoutError as exc:
    print(exc.stdout, exc.exit_code, exc.to_dict())
```

### `BashTool.execute_command(argv, timeout=120, cwd=None, background=False) -> dict`

结构化 argv 层：检查可执行文件 basename 是否在白名单内，并检查拼接后的
命令是否通过 deny-list（unsafe 模式除外），然后以
`subprocess.Popen(argv, shell=False)` 执行。返回与 `execute` 相同结构的结果
字典；`background=True` 时返回任务句柄字典。

`argv[0]` 不在白名单抛 `CommandNotAllowedError`，传入字符串或非字符串参数
抛 `TypeError`，空序列、命中拒绝模式或 `timeout` 非正数抛 `ValueError`，
`cwd` 不存在抛 `FileNotFoundError`，后台任务数量超限抛 `RuntimeError`，
前台超时抛 `CommandTimeoutError`。

```python
tool = BashTool(allowed_commands=["echo", "printf"])
tool.execute_command(["echo", "a; echo b"])  # 字面量；不经过 shell
```

两层都在读取时持续排空 stdout/stderr，每个流最多保留 `MAX_OUTPUT_BYTES + 1`
字节，因此命令输出数 MB 也不会耗尽内存。

### 后台执行

```python
from bashtool import BashTool

tool = BashTool()
handle = tool.execute("make build", background=True)
# handle == {"job_id": "...", "running": True}

out, cursor = "", None
while True:
    result = tool.job(handle["job_id"], cursor=cursor, wait=10)
    out += result["stdout"]
    cursor = result["cursor"]
    if not result["running"] and not result["stdout"] and not result["stderr"]:
        break

# 或者终止整个进程组：
# tool.job(handle["job_id"], action="cancel")
```

实例上启动的任务属于该实例；通过类级调用 `BashTool.execute(..., background=True)` 启动的任务用 `BashTool.job(...)` 控制。

### `BashTool.job(job_id, action="poll", cursor=None, wait=0) -> dict`

轮询或取消通过 `background=True` 启动的后台任务。

- **job_id** (`str`): `background=True` 返回的句柄。
- **action** (`str`): `"poll"`（默认）返回新的 stdout/stderr；`"cancel"` 终止整个进程组并返回最终快照。
- **cursor** (`str | None`): 上一次轮询返回的游标；首次轮询省略。传入格式错误或超出已产生输出的游标会抛 `ValueError`。
- **wait** (`float`): 等待新输出或任务结束的秒数（上限 30）。负数或非有限值抛 `ValueError`。

返回含 `job_id`、`stdout`、`stderr`、`cursor`、`running` 的 `dict`；结束后还包含 `exit_code`（超时或取消为 `-1`），适用时包含 `timed_out` 或 `cancelled`。单次轮询每个流最多返回 `MAX_OUTPUT_BYTES`（64 KiB），因此 `running` 变为 `False` 后仍应使用上次游标继续轮询，直到 `stdout` 与 `stderr` 都为空以排空剩余缓冲输出。每个任务每个流最多保留 1 MiB；发生丢弃时 `lost_bytes` 报告跳过的字节数。每个 `BashTool` 实例最多同时运行 16 个任务、保留 32 个已完成任务（最旧的先淘汰）。

未知、过期或属于其他实例的 `job_id` 抛 `JobNotFoundError`；无效的 `action`、`cursor` 或 `wait` 抛 `ValueError`。

### `JobNotFoundError`

`job()` 遇到未知、过期或属于其他工具实例的 `job_id` 时抛出，继承 `KeyError`。

### `CommandTimeoutError`

继承 `TimeoutError`；字段：`command`、`timeout`、`stdout`、`stderr`、`exit_code`（`-1`）、`timed_out`（`True`）及 `to_dict()`。

### `CommandNotAllowedError`

被 `allow_shell=False`、`allow_unsafe_shell=False` 或 `execute_command`
白名单拒绝时抛出，继承 `PermissionError`。

### `DEFAULT_ALLOWED_COMMANDS`

`execute_command` 默认接受的可执行文件名集合（`frozenset[str]`）。

### `validate_command(command) -> None`

对照拒绝列表检查命令，命中则抛 `ValueError`。

### `truncate(text, max_bytes=65536) -> str`

将文本截断至最多 `max_bytes` UTF-8 字节，截断时追加 `[output truncated]` 标记。

### `DANGER_PATTERNS`

拒绝列表本身，类型为 `list[tuple[re.Pattern[str], str]]`，可导入扩展或检查。

## 拦截模式

| 类别 | 示例 |
|------|------|
| 破坏性文件操作 | `rm -rf /`、`rm -rf /etc`、`rm -rf //etc`、`rm -rf /usr/lib`、`rm -rf $HOME`、`rm -rf /*`、`mkfs`、`dd if=`、`> /dev/sd*` |
| 提权 | `sudo`、`su -`、`chmod -R 777 /`、`chown -R` |
| 代码注入 | `eval`、`exec` 作为被调用命令（非 `find -exec` 或 `grep` 模式） |
| Fork 炸弹 | `:(){ :\|:& };:` |
| Git 破坏性操作 | `git push --force`、`git reset --hard`、`git clean -f` |
| 系统控制 | `shutdown`、`reboot`、`halt`、`kill -9 1` |
| 管道到 shell | `curl ... \| bash`、`wget ... \| sh` |

## 服务端（OpenAPI / MCP）

无需 toolregistry-hub 即可独立暴露：

```sh
pip install bashtool[server]
bashtool-server --help
bashtool-server gateway --host 0.0.0.0 --port 8000       # 单进程提供 OpenAPI + MCP + SSE
bashtool-server openapi --host 0.0.0.0 --port 8000       # 仅 REST
bashtool-server mcp --transport sse --unsafe             # MCP via SSE，且禁用 deny-list
bashtool-server gateway --no-shell --allowed-command echo # 仅保留结构化层
bashtool-server gateway --no-unsafe-shell                 # 拒绝 unsafe 模式调用
```

命令行来自 `toolregistry-server`：`openapi`、`mcp`、`gateway`、`local-hub`、
`hub-shim` 与 `keys` 均可用，包括网关认证（`--tokens`、`--keys-db`）与管理面板
（`gateway --admin --admin-token-file`）。bashtool 能力开关由 `openapi`、`mcp`
和 `gateway` 接受。

或以编程方式：

```python
from bashtool.server import create_registry, BashToolApp

registry = create_registry(
    unsafe=True,
    allow_shell=False,
    allow_unsafe_shell=False,
    allowed_commands=["echo", "git"],
)
app = BashToolApp(unsafe=True, allow_shell=False)
app.serve_openapi(host="127.0.0.1", port=8000)
```

服务端在 `bash` 命名空间下注册三个面向 Agent 的工具：`bash-execute`、`bash-execute_command` 和 `bash-job`（轮询/取消），均带 `defer=True`、`locality="local"` 与 `search_hint` 发现元数据，并带有 `destructive`、`privileged` 标签，因此 `remote` profile 会将其过滤掉。

核心保持 `dependencies=[]`；服务端依赖仅在 `bashtool[server]` 下。

### Docker

Docker Hub 镜像：[`oaklight/bashtool`](https://hub.docker.com/r/oaklight/bashtool)。

镜像建立在 `oaklight/toolregistry-server` 之上，只安装 `bashtool`。`docker/`
目录包含 `Dockerfile`、运行单网关进程的 `compose.yaml` 以及 `.env.sample`：

```sh
cd docker
cp .env.sample .env   # 设置 API_BEARER_TOKEN
docker compose up -d
```

入口路径、直接 `docker run` 命令和安全说明见
[docker/README_zh.md](docker/README_zh.md)。

## 开发

```sh
pip install -e ".[dev]"
pytest tests/ -q                 # 362 项测试；未安装 server 依赖时服务端测试跳过
pip install -e ".[server]"       # 启用服务端测试
```

通过 `release.yml` 工作流按标签 (`v*`) 发布：校验版本、打标签、构建、发布到 PyPI、发布 Docker Hub 镜像、创建 GitHub Release。触发版本与 `__version__` 不一致时，工作流会取消本次运行。

## 更新日志

见 [CHANGELOG.md](CHANGELOG.md)——包含从 toolregistry-hub 继承的历史及本包的独立发布记录。

## 许可证

MIT。bashtool 不收集遥测数据。
