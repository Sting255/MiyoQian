<h1>米游签</h1>

<div align="center">
  <h1 align="center">
    <img src="./miyouqian/webui/assets/myq_logo.png" width="180" alt="米游签" style="border-radius:10px">
  </h1>
  <p>带 Web 控制台的米游社每日签到工具：扫码登录、游戏社区签到、云游戏签到、米游币任务、商品兑换、每日自动执行、结果推送。</p>
  <p>
    <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&style=flat-square">
    <img alt="Platform" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-1E9BFA?style=flat-square">
    <img alt="Encoding" src="https://img.shields.io/badge/encoding-UTF--8-2EA44F?style=flat-square">
    <a href="https://github.com/Sting255/MiyoQian/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/Sting255/MiyoQian?style=flat-square"></a>
  </p>
  <p><sub>个人修改版，来源于 <a href="https://github.com/Marchen-orz/MiyoQian">Marchen-orz/MiyoQian</a></sub></p>
</div>

> [!IMPORTANT]
> **本仓库是 [Marchen-orz/MiyoQian](https://github.com/Marchen-orz/MiyoQian) 的衍生版本（个人修改版），不是原创项目。**
>
> - 原项目作者：**[@Marchen-orz](https://github.com/Marchen-orz)** —— 主要功能都是他写的，也由他在维护。
> - **原项目地址：<https://github.com/Marchen-orz/MiyoQian>**
>   想用原版、想提 Issue / PR、想给 Star，**都请去原仓库**。
> - 本仓库只是在他的基础上按个人需要做了一些改动，并会持续跟踪他的更新。

## 目录

- [这是什么](#这是什么)
- [功能](#功能)
- [快速开始](#快速开始)
- [保持运行](#保持运行)
- [Web 控制台](#web-控制台)
- [常用配置](#常用配置)
- [命令行](#命令行)
- [常见问题](#常见问题)
- [其它运行方式](#其它运行方式)
- [关于原项目](#关于原项目)

## 这是什么

用米游社 APP 登录一次（扫码或手机号+短信），之后在本地网页控制台里管理账号、勾任务、设每天自动执行，跑完把结果推给你。

<img src="./docs/assets/home.png" alt="demo" style="max-width:100%;border-radius:10px">

这份个人修改版比原版多出来的主要是这四样：

- **本地验证码识别** —— 本机 Chrome + 极验专用分类模型，不用付费打码服务；失败时可看脱敏诊断（网页上有「环境自检」）
- **出口 IP 防护** —— IP 在境外时暂停签到，避免异地登录风控
- **账号间隔可调** —— 多账号之间随机等多久，直接在网页上改
- **一批修复** —— 推送（兑换消息转义、崩溃/跳过/停止都可见、校验业务返回码、正文长度上限）、调度（配置写错不再静默失效）、抢购（同商品同时间的多账号各跑一条、不再兑换错商品）

## 功能

| 功能 | 说明 |
| --- | --- |
| 扫码 / 短信登录 | 米游社 APP 扫码，或手机号 + 短信验证码 |
| 多账号 | 每个账号可以单独配任务、单独设间隔 |
| 游戏社区签到 | 原神、星穹铁道、绝区零等 |
| 云游戏签到 | 云原神、云绝区零（需要单独配 token） |
| 米游币任务 | 目前实际只有「社区签到」有效 |
| 商品兑换 | 到点自动抢，抢到就停 |
| 每日自动执行 | 固定时间 + 随机波动，避免天天卡整点 |
| 结果推送 | pushplus / QQ / Telegram / 钉钉 / 飞书 / 邮件 |
| IP 防护 / 本地验证码 | 见上面「这是什么」 |

支持的游戏（`games.enabled` 里填这些名字）：

| 游戏 | 配置名 |
| --- | --- |
| 原神 | `genshin` |
| 崩坏：星穹铁道 | `starrail` |
| 绝区零 | `zzz` |
| 崩坏3 | `honkai3rd` |
| 未定事件簿 | `tears` |
| 崩坏学园2 | `honkai2` |

默认启用原神、星穹铁道、绝区零。

## 快速开始

**1. 装 uv 和依赖**（需要 Python 3.11）

```powershell
# Windows
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```
```bash
# Linux / macOS
curl -LsSf https://astral.sh/uv/install.sh | sh
```

重新打开终端，进项目目录：

```bash
uv venv --python 3.11
uv sync
```

**2. 启动 Web 控制台**

```powershell
uv run python main.py
```

终端会打印地址，默认 **http://127.0.0.1:5890**（端口不可用时会自动换，以终端打印的为准）。实际端口看日志或 `data/runtime.json` 里的 `port`。

**3. 登录账号**：在「账号」区点 **添加** → 点 **登录** → 选扫码（米游社 APP：我的 → 左上角扫一扫）或短信验证码。登录成功后卡片会显示 UID。

**4. 跑一次**：在「任务配置」里勾选要跑的（第一次建议**只开游戏社区签到**），点右上角 **立即执行**，右侧看日志。提示「今日已签到」就正常。

**5. 开自动执行**：展开「每日调度」→ 勾选 **启用每日自动执行** → 设置时间和随机波动分钟（例如 `09:00` + `30`，表示 09:00~09:30 之间随机挑一刻跑）。

> 账号凭证保存在 `data/credentials.yaml`。运行中的 `config.yaml` 也可能含推送令牌、Webhook、邮件授权码或访问密码信息。请将这两个文件都保存在私有位置；分享配置格式时使用仓库的 `config.example.yaml`。

## 保持运行

关掉终端、关机或休眠，自动任务就不会跑，所以要让进程常驻。

**Windows**：仓库带了两个脚本，用计划任务在登录时启动（**注册需要管理员权限**）：

```powershell
$action   = New-ScheduledTaskAction -Execute 'wscript.exe' `
            -Argument ('//B //Nologo "' + (Resolve-Path .\scripts\start-miyoqian-hidden.vbs).Path + '"')
$atLogon  = New-ScheduledTaskTrigger -AtLogOn
# 每 5 分钟再触发一次：看门狗万一死了能被拉回来。
# 脚本自带幂等守卫（已在跑就直接退出；端口已被服务占用就只监视不重启），
# 所以重复触发不会打断正在跑的签到。
$every5m  = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
            -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -DontStopOnIdleEnd -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
Register-ScheduledTask -TaskName 'MiyoQianWebUI' -Action $action -Trigger @($atLogon, $every5m) -Settings $settings
```

之后用这两条启动 / 停止（启动不需要管理员权限）：

```powershell
Start-ScheduledTask -TaskName MiyoQianWebUI
Stop-ScheduledTask  -TaskName MiyoQianWebUI
```

需要临时维护、明确禁止自动拉起时，在项目根目录新建一个名为 `STOP` 的空文件。看门狗启动和每次巡检都会检查它，存在时直接退出，不再启动服务；维护完成后删除 `STOP` 再启动即可。这个开关不能代替停止当前正在运行的服务。

> ⚠️ 三个坑，照抄时注意：
> 1. **动作别直接写 `powershell.exe`** —— 它会弹控制台窗口，`-WindowStyle Hidden` 也挡不住；所以这里走 `wscript.exe` + `.vbs`。
> 2. **`-DontStopOnIdleEnd` 不能省** —— 默认设置会在"空闲结束"时停止任务，并**连带杀掉整个进程树**（服务凭空消失且日志无报错）。
> 3. **重复触发必须配合幂等守卫** —— 任务的动作是 `wscript`，启动完就退出、任务算"已完成"，所以每 5 分钟都会再跑一次；如果启动脚本不做"已在跑就退出"的判断，就会每 5 分钟重启一次服务，**打断正在跑的签到**。本仓库的 `start-miyoqian.ps1` 已经带了这个守卫。

**Linux / macOS**：用 `systemd --user` 或 `nohup` + cron 常驻即可，`scripts/start.sh` 会处理依赖。

## Web 控制台

| 区域 | 用途 |
| --- | --- |
| 顶部状态 | 账号数、调度状态、下次执行时间、最近结果 |
| 账号 | 添加、登录、管理凭证和独立任务，预览后只执行该账号，或预览并复制规则给另一账号；「角色签到」可按游戏勾选这个账号要签到的角色（例如崩坏3 只签其中一个） |
| 任务配置 | 游戏社区签到、云游戏签到、米游币任务（所有账号的默认值） |
| 设备指纹 | 查看和更换机型、设备 ID、设备 FP（换了立即生效，不用重启） |
| 每日调度 | 服务时区、下一次执行窗口、启动补跑策略和账号间隔 |
| 推送通道 | 测试单个或全部启用渠道，查看投递记录，按渠道重发明确失败的摘要 |
| 验证码识别 | 选本地识别或打码狗；「环境自检」验证本机环境 |
| IP 防护 | 开关、间隔，以及「立即检测出口 IP」 |
| 兑换 | 商品详情、价格与收取目标确认、自动兑换计划、待核对订单 |
| 运行历史 | 按日期、执行时账号名和状态筛选，查看角色结果，补跑当天符合条件的失败角色 |
| 本机诊断 | 查看调度活动、最近业务结果和通知统计，预览并下载脱敏 JSON，重新打开设置引导 |
| 日志 | 本次启动后的运行记录（历史在 `logs/miyouqian.log`） |

顶部「停止」按钮可以中断正在跑的任务：账号间等待和等 IP 恢复会立刻中断；正在跑某个账号时会等它当前任务结束再停，不会硬杀进程。停止后仍会推一条结果，日志会记录收到了网页停止请求。

多账号时可以在推送通道里勾「每跑完一个账号就推送一次」，不用等全部跑完（账号间隔可能长达 1~2 小时）。注意它和「只在失败时推送」是同一个开关在管：开了 `error_only` 之后，逐账号的**成功**推送也会被跳过。

## 常用配置

改 `config.yaml`（或在网页上改）。最常用的几个：

| 想改什么 | 键 | 默认 |
| --- | --- | --- |
| 总开关 | `enable` | `true` |
| 任务开关 | `features.game_checkin` / `cloud_game_checkin` / `bbs_tasks` | 开 / 关 / 关 |
| 跑哪些游戏 | `games.enabled` | 原神、星铁、绝区零 |
| 每天几点跑 | `schedule.time` + `schedule.jitter_minutes` | `"09:00"` / 45 |
| 账号之间等多久 | `account_gap.min_minutes` / `max_minutes` | 60 / 120 |
| 网页端口 / 密码 | `web.port` / `web.password` | 5890 / 空 |
| 推送 | `push.channels` | 未配置 |
| 验证码 | `captcha.channels` | 都关 |
| IP 防护 | `ip_guard.enable` | 开 |
| 商品兑换 | `shop_exchange` | 关 |

> `schedule.time` 记得加引号写成 `"09:00"`；不加引号 YAML 会当成数字 `540`（程序能认出来，但写清楚更好）。

**完整的配置项、每个键的含义、验证码与 IP 防护的细节，都在 [docs/configuration.md](docs/configuration.md)。**

### 本地验证码

默认本地识别流程是「SigLIP2 零样本匹配 + 本机 Chrome 点击」，不是第三方付费打码。首次使用需联网下载约 186MB 的 SigLIP2 视觉模型到 `data/models/siglip2/`，1971 个 ImageNet 物体标签的文本向量与标签表随仓库附带；主识别不可用或没有过阈值的格子时，依次回退「标准图标模板 + 极验专用 ResNet18 分类」（约 43MB）和通用 CLIP 模型（约 85MB）。自定义 `model_path` 时保留原 CLIP 加载方式。

- 每题只提交一次，失败交给外层重新获取，不反复点击旧图片。
- 自动识别无法保证每次通过，米游币社区任务比游戏签到更容易触发风控。
- 排查时看 `logs/miyouqian.log` 和最新的 `data/captcha_debug/session-*/diagnostics.jsonl`；记录耗时、选格、回调和脱敏网络状态，不包含 Cookie、`gt/challenge/validate` 或 URL 查询参数。
- 这些运行目录都已加入 `.gitignore`，不要手动上传日志、现场图、`data/` 或 `config.yaml`。

主识别模型与参数来自 [Dremous/geetest-v3-grid](https://github.com/Dremous/geetest-v3-grid) 的公开评测（SigLIP2 fp16 视觉塔、dot、T=200、绝对阈值 0.0020）；回退链的模型与标准模板来自 [Yiffyi/resnet-geetest-v3-nine-pic](https://huggingface.co/Yiffyi/resnet-geetest-v3-nine-pic) 及其配套数据集。只使用图像识别资源，不引入接口逆向或服务依赖。

## 命令行

```text
uv run python main.py [-c 配置文件] <子命令> [参数]
```

| 子命令 | 作用 |
| --- | --- |
| `init` | 生成默认配置（`--force` 覆盖） |
| `login` | 扫码登录并写凭证（`--account 名字`、`--timeout 秒`、`--no-image`） |
| `run` | 跑签到任务（见下表） |
| `serve` | 启动常驻控制台（`--host` / `--port` 覆盖配置） |
| `show` | 打印当前配置摘要 |
| `web-password` | 在服务所在机器设置或重置控制台访问密码 |
| `backup` | 在配置旁创建包含凭证的本机私密备份，输出编号 |
| `backup-check 编号` | 只读检查备份并显示恢复范围与待核对兑换数量 |
| `restore-copy 编号` | 在独立目录生成恢复副本，关闭启动执行、补跑、定时签到及自动兑换 |

备份包含账号凭证和渠道密钥。对外排查问题使用「本机诊断」下载的 JSON。恢复和版本回退步骤见[配置说明](docs/configuration.md#本机备份与隔离恢复)和[部署说明](docs/deploy.md#升级与回退)。

`run` 的参数：`--account 名字`（只跑一个账号）、`--games-only`（只跑游戏+云游戏）、`--bbs-only`（只跑米游币，与前者互斥）、`--game 游戏名`（可重复传）。

```powershell
uv run python main.py init
uv run python main.py login --account main
uv run python main.py run
uv run python main.py run --games-only
uv run python main.py serve --port 5891
```

`run` **按结果返回退出码**（成功 `0`、失败 `1`），cron / 计划任务 / CI 可以直接用它判断要不要告警。

## 常见问题

- **凭证存在哪？** `data/credentials.yaml`，不在 `config.yaml` 里 —— 别外传。
- **Web 控制台打不开？** 看终端打印的实际地址；端口不可用会自动换。要是日志报 `[WinError 10013]`，那是**端口被系统保留**（开了 Hyper-V / WSL 常见，重启后保留区间还会变），见 [docs/faq.md](docs/faq.md#web-控制台打不开怎么办)。
- **自动调度没执行？** 程序必须一直运行（见[保持运行](#保持运行)），并且「每日调度」里要勾选启用。
- **遇到验证码？** 见 [docs/configuration.md](docs/configuration.md) 里的验证码一节（本地识别免费，打码狗付费，二选一）。
- **米游币任务失败，游戏签到正常？** 先看日志里「耗时」那几行：单个请求要是卡到 100 秒以上才返回，多半是网络层在等不可达的 IPv6 地址（米游社域名把 AAAA 记录排在 A 记录前面），不是风控。v0.1.2 起签到请求默认走 IPv4，这种情况应该不再出现；确认一下用的版本。验证码识别失败则另当别论，见 [docs/captcha-troubleshooting.md](docs/captcha-troubleshooting.md)。
- 更多问答见 **[docs/faq.md](docs/faq.md)**。

## 其它运行方式

不想在本机常驻的话：

| 方式 | 说明 |
| --- | --- |
| [Docker](docs/deploy.md#docker-部署) | 服务器 / NAS 上跑，不用装 Python |
| [云函数](docs/deploy.md#云函数部署) | 腾讯云函数定时触发 |
| [GitHub Actions](docs/deploy.md#github-actions-定时签到) | 不用自己的机器，按 cron 定时跑一次 |

商品兑换的完整说明（计划字段、使用流程、常见问题）在 **[docs/exchange.md](docs/exchange.md)**；
推送各渠道的字段在 **[docs/push.md](docs/push.md)**。

## 关于原项目

- **跟上原项目的更新**（本仓库配了 `upstream` 远端）：

  ```bash
  git fetch upstream                          # 拉原作者的最新提交
  git log --oneline master..upstream/master   # 他有哪些改动是你还没有的（为空 = 已同步）
  git merge upstream/master                   # 合并进来
  ```

- **原作者的交流群**：群号 **1028766934**（这是**他的群，不是本仓库的**；本仓库改出来的问题请走 [Issues](https://github.com/Sting255/MiyoQian/issues)，别去麻烦群里的作者）。

  <p align="center"><img src="./docs/assets/QQ_qrcode.jpg" alt="米游签官方交流群" width="260"></p>

- **原项目的下一步计划**：路线图在上游仓库，本 fork 不承诺跟进。

### 致谢

- 原项目：[Marchen-orz/MiyoQian](https://github.com/Marchen-orz/MiyoQian) —— 本仓库是它的衍生版，主要功能都出自原作者
- 部分思路参考：[Womsxd/MihoyoBBSTools](https://github.com/Womsxd/MihoyoBBSTools)、[jiarui666/mihoyo_qr_login](https://github.com/jiarui666/mihoyo_qr_login)

### 免责声明

本项目仅供学习和个人使用，请勿用于商业用途或违反米哈游、米游社相关用户协议的场景。

使用本项目产生的账号风险、数据丢失、任务失败、风控限制或其他后果均由使用者自行承担。请妥善保管账号凭证，不要将配置文件、日志文件或二维码图片公开分享。

如果你不同意以上内容，请不要使用本项目。
