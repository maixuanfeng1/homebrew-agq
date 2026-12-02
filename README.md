# agq

Check model quotas, reset times, and AI Credits for your Google Antigravity CLI accounts — with automatic English/Chinese UI detection and optional multi-account support. `agq` is an independent tool that reads the official `agy` commands. [Model quota command](https://antigravity.google/docs/cli/commands/usage) · [AI Credits command](https://antigravity.google/docs/cli/commands/credits)

`agq` 在终端展示 Google Antigravity 账号的模型剩余额度、重置倒计时和 AI Credits 余额，支持根据系统语言自动切换中英文界面，并支持单账号与隔离多账号同屏并发查询。登录完全由官方 `agy` 管理，`agq` 仅读取官方 CLI 查询结果。

## Install / 安装

### Homebrew

```sh
brew install maixuanfeng1/agq/agq
```

Homebrew installs `agq` and its Python dependency. Install the official Antigravity CLI and sign in once before your first quota check, then run `agq`. [Antigravity CLI setup](https://antigravity.google/docs/getting-started?tab=cli)

Homebrew 会安装 `agq` 和所需的 Python。首次查询前，先安装并登录官方 `agy`，之后运行 `agq` 即可。

### From source / 从源码安装

Run this in the project directory. 在仓库目录执行下面的命令。

```sh
pipx install .
```

Or install into an existing Python virtual environment (Python 3.9+): 或在现有 Python 虚拟环境中安装（需要 Python 3.9+）：

```sh
python -m pip install .
```

## Usage / 用法

```sh
agq                       # Quota dashboard (auto-detects locale & isolated profiles) / 实时额度总览
agq -P work               # Query one named profile / 只查询指定账号
agq --system              # Query only the default system agy account / 仅查本机默认 agy 账号
agq --lang zh             # Force Chinese UI (auto | en | zh) / 强制中文输出
agq --lang en             # Force English UI / 强制英文输出
agq --watch 300           # Refresh every five minutes / 每五分钟刷新
agq --json --no-credits   # Machine-readable quota only / 仅输出配额 JSON
agq --print-mode          # Query via agy print mode / 使用非交互模式
```

`--watch` defaults to 300 seconds (minimum 60s, maximum 86400s). Combined with `--json`, it emits one ASCII-safe JSON object per refresh (including an `error` field if a single-account refresh fails). Single-account JSON uses `{"usage": ..., "credits": ...}`; multi-account JSON emits `{"accounts": [...]}`.

`--watch` 默认每 300 秒刷新（最小 60 秒，最大 86400 秒）。与 `--json` 一起使用时，每次刷新输出一行 ASCII 安全 JSON（单账号单次失败也会输出包含 `error` 字段的 JSON 记录）。单账号输出 `{"usage": ..., "credits": ...}`，多账号输出 `{"accounts": [...]}`。

Watch mode reports configuration errors each refresh and resumes when the original targets are available again. Restart it to switch accounts after a configuration change.

监控期间如果无法读取配置，会在刷新时报告错误，原查询账号恢复后会继续查询。修改配置后若要切换账号，请重新启动监控。

### Update notifications / 更新提醒

When you run the terminal dashboard, `agq` checks GitHub for a newer stable release in the background. When it finds one, it shows the release link and a Homebrew upgrade command once per run. Upgrades are manual. Successful checks are cached for 24 hours. Set `AGQ_NO_UPDATE_CHECK=1` to disable the check. JSON mode and redirected output skip it automatically.

在终端查询时，`agq` 会在后台检查 GitHub 上是否有更新的正式版。发现新版时，每次运行最多提示一次，并显示发布页和 Homebrew 升级命令。升级由用户手动执行。检查成功后缓存 24 小时。设置 `AGQ_NO_UPDATE_CHECK=1` 可关闭检查，JSON 模式和重定向输出时会自动跳过。

## Language detection / 语言自动切换

`agq` automatically chooses Chinese (`zh`) or English (`en`) in this order:

`agq` 按以下优先级自动选择中文或英文界面：

1. `--lang zh` / `--lang en`
2. `AGQ_LANG` environment variable / 环境变量
3. `LC_ALL` (takes strict POSIX precedence when set), then `LC_MESSAGES`, `LANGUAGE`, `LANG`
4. OS locale (macOS `AppleLanguages`, Python locale, Windows UI language) / 系统首选语言（兼容 macOS 终端未设置中文 `LANG` 或为 `C.UTF-8` 的情况以及 Windows 系统语言）

## Multi-account profiles / 多账号支持

With no extra setup (and no T3 Code isolated profiles present), `agq` queries your default signed-in `agy` account. When isolated accounts are available, `agq` queries them in parallel and shows them on one screen:

在没有自定义多账号配置或 T3 Code 隔离实例时，`agq` 直接查询本机默认 `agy` 账号；当检测到隔离多账号时，会自动并发查询并同屏展示：

- **Custom profiles file / 自定义配置文件**: create `~/.config/agq/profiles.json` (or set `AGQ_CONFIG`). Relative paths are resolved relative to the config file's directory:

```json
{
  "profiles": [
    {
      "name": "work",
      "token_file": "tokens/work-oauth-token"
    },
    {
      "name": "personal",
      "gemini_home": "~/.config/agq/homes/personal"
    }
  ]
}
```

- **T3 Code isolated instances / T3 Code 隔离实例自动发现**: if you run multiple Antigravity provider instances in T3 Code with file token storage (`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`), `agq` automatically discovers enabled instances from `~/.t3/userdata/settings.json` that have isolated OAuth token files. For each isolated query, `agq` reads the source token file (also reading its `id_token_email` for display), copies it into a temporary private staging directory (`0700` dir / `0600` file on POSIX; user-private `%LOCALAPPDATA%\agq\tmp` with restricted ACL on Windows), and deletes the temporary directory immediately after the query without modifying your live T3 Code data. Set `AGQ_NO_T3=1` or pass `--system` to opt out.

  如果你在 T3 Code 中为多个 Antigravity 实例开启了文件凭证隔离（`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`），`agq` 会自动读取 `~/.t3/userdata/settings.json` 发现已启用的隔离实例；查询时会只读复制源 OAuth 凭证（并读取 `id_token_email` 用于展示）到一个临时私有目录（POSIX 为 `0700`/`0600` 权限，Windows 使用当前用户私有目录并收紧 ACL），查询结束立即删除，不修改 T3 Code 正在运行的目录。可通过 `AGQ_NO_T3=1` 或 `--system` 关闭。

  T3 credential paths must stay within the instance layout. Windows requires a verified private ACL before copying a credential into staging.

  T3 凭证路径必须位于实例规定的目录内。Windows 会先验证临时目录的私有 ACL，再复制凭证。

## Platform and network / 平台与网络

- **macOS and Linux** use the official interactive quota panel by default. Terminal panel parsing has been tested with `agy 1.5.21` on macOS. Use `--print-mode` to query the official headless output.
- **Windows** defaults to print mode. Native Windows querying has yet to be verified. Print mode requires `agy` to return a JSON result for its built-in command.
- `agq` passes the current environment to `agy`. Use `--proxy URL` to set a proxy for `agy` and the update check. `--direct` clears the HTTP, HTTPS, general, gRPC, and SOCKS proxy environment variables for `agy` and makes the update check connect directly. If your proxy URL contains credentials, prefer setting `HTTPS_PROXY` in the environment instead of `--proxy` so credentials do not appear in process arguments.

## License / 许可证

MIT. See [LICENSE](LICENSE).
