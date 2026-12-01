# agq

Check model quotas, reset times, and AI Credits for your signed-in Google Antigravity CLI account. `agq` is an independent tool that reads the official `agy` commands. [Model quota command](https://antigravity.google/docs/cli/commands/usage) · [AI Credits command](https://antigravity.google/docs/cli/commands/credits)

`agq` 在终端展示当前 Antigravity 账号的模型剩余额度、重置倒计时和 AI Credits 余额。登录由官方 `agy` 管理，`agq` 读取 CLI 的查询结果。

## Install / 安装

1. Install the official Antigravity CLI, run `agy`, and sign in. Verify that `/usage` works in the CLI. [Antigravity CLI setup](https://antigravity.google/docs/getting-started?tab=cli)
2. With Python 3.9+ and pipx installed, run this from the project directory. [pipx](https://pipx.pypa.io/stable/)

   ```sh
   pipx install .
   agq
   ```

先安装并登录官方 `agy`，确认在其中可以执行 `/usage`。然后进入本仓库目录运行上述命令。下载了 wheel 的用户可以将 `.` 换成 `.whl` 文件路径。`agq` 的运行只依赖 Python 标准库和 `agy`。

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
- **Windows** defaults to print mode. Native Windows querying has yet to be verified.
- `agq` passes the current environment to `agy`. Use `--proxy URL` to set a proxy for the child process or `--direct` to clear its proxy environment variables.

此版本使用当前 `agy` 登录的单个账号。macOS 已实测，Linux 使用同一套终端查询逻辑，Windows 使用非交互模式且尚未实测。遇到登录或配额错误时，可以在官方 `agy` 中手动运行 `/usage` 核对。

## License / 许可证

MIT. See [LICENSE](LICENSE).
