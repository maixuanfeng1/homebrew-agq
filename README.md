# agq

Check model quotas, reset times, and AI Credits for your signed-in Google Antigravity CLI account. `agq` is an independent tool that reads the official `agy` commands. [Model quota command](https://antigravity.google/docs/cli/commands/usage) · [AI Credits command](https://antigravity.google/docs/cli/commands/credits)

`agq` 在终端展示当前 Antigravity 账号的模型剩余额度、重置倒计时和 AI Credits 余额。登录由官方 `agy` 管理，`agq` 读取 CLI 的查询结果。

## Install / 安装

### Homebrew

```sh
brew install maixuanfeng1/agq/agq
```

Homebrew installs `agq` and its Python dependency. Install the official Antigravity CLI and sign in once before your first quota check, then run `agq`. [Antigravity CLI setup](https://antigravity.google/docs/getting-started?tab=cli)

Homebrew 会安装 `agq` 和所需的 Python。首次查询前，先安装并登录官方 `agy`，之后运行 `agq` 即可。

### From a downloaded wheel / 从安装包安装

The Python package supports Python 3.9+. Download the wheel from [GitHub Releases](https://github.com/maixuanfeng1/homebrew-agq/releases) and run this in the directory containing it. pipx creates an isolated environment for `agq` and exposes the command through its app directory. [pipx setup](https://pipx.pypa.io/stable/how-to/install-pipx.html)

Python 安装包支持 Python 3.9 及以上版本。从 [GitHub Releases](https://github.com/maixuanfeng1/homebrew-agq/releases) 下载 wheel 文件后，在对应目录执行下面的命令。pipx 会为 `agq` 创建独立环境，并把命令放到 pipx 的应用目录。

```sh
pipx install ./agq_cli-0.1.1-py3-none-any.whl
```

If you already use a Python virtual environment, you can install the wheel there with pip. 如果已在使用 Python 虚拟环境，可以用 pip 安装。

```sh
python -m pip install ./agq_cli-0.1.1-py3-none-any.whl
```

### From source / 从源码安装

Run this in the project directory. 在仓库目录执行下面的命令。

```sh
pipx install .
```

## Usage / 用法

```sh
agq                       # Quota dashboard / 额度总览
agq --watch 300           # Refresh every five minutes / 每五分钟刷新
agq --json --no-credits   # Machine-readable quota only / 仅输出配额 JSON
agq --print-mode          # Query via agy print mode / 使用非交互模式
```

`--watch` defaults to 300 seconds with a minimum of 60 seconds. Combined with `--json`, it emits one JSON object per successful refresh. The `credits` field is `null` when skipped or unavailable. JSON can include the signed-in account identifier.

`--watch` 默认每 300 秒刷新，最小间隔 60 秒。与 `--json` 一起使用时，每次成功查询输出一行 JSON。跳过 Credits 或无法获取余额时，其值为 `null`。分享输出前可以删除账号标识。

## Platform and network / 平台与网络

- **macOS and Linux** use the official interactive quota panel by default. Terminal panel parsing has been tested with `agy 1.5.21` on macOS. Use `--print-mode` to query the official headless output.
- **Windows** defaults to print mode. Native Windows querying has yet to be verified. Print mode requires `agy` to return a JSON result for its built-in command.
- `agq` passes the current environment to `agy`. Use `--proxy URL` to set a proxy for the child process (prefer environment variables like `HTTPS_PROXY` if your proxy URL includes credentials, so they stay out of process arguments; existing `NO_PROXY` still applies) or `--direct` to clear its HTTP, HTTPS, general, gRPC, and SOCKS proxy environment variables.

此版本使用当前 `agy` 登录的单个账号。macOS 已实测，Linux 使用同一套终端查询逻辑，Windows 使用非交互模式且尚未实测。遇到登录或配额错误时，可以在官方 `agy` 中手动运行 `/usage` 核对。

## License / 许可证

MIT. See [LICENSE](LICENSE).
