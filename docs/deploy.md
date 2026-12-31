# 其它运行方式

不想在本机常驻时的几种部署方式。

> 本文是 [README](../README.md) 的补充。

## 其它运行方式（Docker / 云函数 / GitHub Actions）

### 升级与回退

1. 记录当前程序版本、启动参数、时区、配置与数据目录。暂停外部定时触发，等待执行中的签到、兑换和通知结束。Windows 看门狗部署可在项目根目录放置 `STOP` 暂停后续拉起，再停止已有服务。
2. 升级前保留旧程序、原配置及其完整数据目录的同一时点副本。Docker 同时保留原镜像和状态卷副本。已支持 `backup` 的版本可以额外创建私密备份并执行 `backup-check`。备份包含凭证，单独保管。详见[本机备份与隔离恢复](configuration.md#本机备份与隔离恢复)。
3. 在隔离目录中核对新版本。检查启动执行、启动补跑和自动兑换开关后启动服务，刷新旧标签页，查看「本机诊断」、账号预览、任务进度与待核对订单。首次加载可能写入账号 ID、计划 ID、凭证配对信息和新版访问密码哈希。
4. 需要回退时，先停止新版本，保留运行期间新增的记录和凭证。将旧程序指向升级前保存的同代数据，检查密码、当天签到进度和平台订单。旧程序可能无法读取新密码或识别新兑换记录。重新开放自动执行前，确认每项计划只有一个派发来源。

Windows 看门狗会通过项目虚拟环境读取 `config.yaml` 的 `storage.data_dir`，从对应目录的 `runtime.json` 核对配置路径、实际端口与进程号。项目虚拟环境尚未建立时使用默认 `data/`。配置文件修改后下次巡检会重新读取目录。项目根目录的 `STOP` 用于暂停自动拉起，控制台「停止」按钮用于结束当前签到轮次。

### Docker 部署（推荐）

适合部署在服务器或 NAS 上，无需手动安装 Python 和 uv。

#### 1. 获取项目文件

```bash
git clone <你的仓库地址>
cd MiyoQian
```

#### 2. 构建并启动

```bash
# 进入 docker 目录
cd docker
docker compose up -d --build
```

首次部署时，在 `docker` 目录运行以下命令，按提示输入两次控制台访问密码。已有密码可直接登录，重新运行命令会重置访问密码。

```bash
docker compose exec miyouqian python main.py --config /app/state/config.yaml web-password
```

在宿主机打开 **http://127.0.0.1:5890**。容器内服务监听 `0.0.0.0`，Compose 将 5890 端口发布到宿主机回环地址。旧版从局域网直连的部署在重建前需核对端口映射。需要远程访问时可在宿主机配置 HTTPS 反向代理，启用 `web.secure_cookie`。

部署在 NAS 上、希望局域网内其他设备直接访问时，把 `ports` 改成 `"5890:5890"`，并在 `config.yaml` 里设置 `web.host: 0.0.0.0`。容器内绑定 `0.0.0.0` 时默认强制要求密码；如果这套只在家里局域网用、不想每次输密码，可以设 `web.auth: false`（此时能访问该端口的人都能操作控制台）。

#### 本地验证码识别（容器内浏览器）

镜像内置 Debian 的 `chromium` 与中文字体，验证码识别不需要宿主机装浏览器。容器里没有 setuid 沙箱，`Browser` 检测不到可用沙箱时会自动追加 `--no-sandbox --disable-dev-shm-usage`；容器本身已 `cap_drop: ALL` 且非 root，可以接受这一折中。宿主机（Windows / 正常 Linux）仍然保留沙箱。

可用 `MYQ_CHROME_NO_SANDBOX=1`（或 `0`）显式覆盖这个判断。

模型与现场截图默认写到仓库的 `data/`，容器根文件系统只读，所以镜像把 `MYQ_MODELS_DIR` 指向 `/app/state/models`。首次遇到验证码会下载约 186MB 的 SigLIP2 视觉模型到卷里的 `siglip2/` 子目录（不可用时依次回退 43MB 的专用分类模型与 85MB 的通用模型），之后复用卷里的文件。

容器默认用镜像内的 `myq` 系统用户运行。若把 `/app/state` 绑定到宿主机目录，需要让该目录可被容器用户写入，或用 `user: "<uid>:<gid>"` 指定与宿主机目录属主一致的 UID（例如 NAS 上的 `1000:1000`）。

#### 构建网络受限时

Dockerfile 使用 BuildKit，默认基础镜像为 `python:3.11-slim-bookworm`。可通过 `--build-arg PYTHON_IMAGE=...` 指定可用的同版本镜像。在线构建由 pip 安装固定版本的 uv，再按 `uv.lock` 同步运行依赖。

如果构建器无法访问 Python 包源，先在有网络的目标架构 Linux Python 3.11 环境准备独立目录。下面的命令从项目根目录执行，需要已安装 uv。请把 `../myq-wheels` 用作这次构建的专用目录。

```bash
uv export --frozen --no-dev --no-emit-project -o ../myq-requirements.txt
python -m pip download --only-binary=:all: --require-hashes -r ../myq-requirements.txt -d ../myq-wheels
python -m pip download --only-binary=:all: --no-deps uv==0.7.3 -d ../myq-wheels
docker build --network=none --build-context wheels=../myq-wheels -f docker/Dockerfile -t myq-local:offline .
```

基础镜像仍需提前缓存或能从镜像仓库获取。`--network=none` 限制构建步骤的网络。离线构建按锁文件哈希安装运行依赖，uv 安装包由准备目录的一方核验。若要沿用 Compose 的服务设置，在 `docker` 目录执行 `docker compose config --images` 查看实际镜像名，把构建出的镜像标记为该名字，再执行 `docker compose up -d --no-build`。

#### 3. 常用命令

```bash
cd docker

# 查看日志
docker compose logs -f

# 停止并删除容器
docker compose down

# 代码更新后重新构建
docker compose up -d --build
```

#### 4. 数据持久化

`docker-compose.yml` 默认使用 Docker 命名卷保存容器专用数据，不再和项目根目录的 `config.yaml`、`data/`、`logs/` 共用：

| Docker 卷 | 容器路径 | 说明 |
| --- | --- | --- |
| `docker_miyouqian_state` | `/app/state` | Docker 专用配置、登录凭证和运行日志 |

同一 Compose 项目重建时复用命名卷。`docker compose down -v` 会删除卷及其中的备份。在宿主机的 `docker` 目录执行 `docker compose exec miyouqian python main.py --config /app/state/config.yaml backup`，备份会写入容器的 `/app/state/.myq-backups/`，长期保留时另存到卷外。若设置 `MIYOUQIAN_CONFIG_PATH`，将路径放在可写的持久卷内，并同步调整管理命令中的 `--config`。

#### 容器注意事项

- 登录控制台后，在账号卡内完成米游社登录并保存账号。
- 镜像内置 Chromium 与中文字体，本地验证码识别可在容器内直接使用；模型与现场截图写入 `/app/state/models`，不占用只读根文件系统。容器健康检查反映 HTTP 服务可达性，业务结果和调度状态在「本机诊断」查看。
- 容器内时区默认为 `Asia/Shanghai`，如需修改可在 `docker-compose.yml` 中调整 `TZ` 环境变量
- 如需修改容器内监听端口，同时修改 `docker-compose.yml` 的 `ports` 和 Docker 启动命令中的 `--port`

### GitHub Actions 定时签到（无需服务器）

适合不想长期运行电脑、服务器或 NAS 的用户。Actions 会按 `.github/workflows/checkin.yml` 里的时间自动执行一次 `python main.py run`。

> ⚠️ 想用 Actions 的话，**不要直接 Fork**，请点 **Use this template** → **Create a new repository**
> 创建到你自己的账号下，否则运行时长会算到上游仓库，可能连累它被封禁。
>
> （本仓库本身就是上游的 fork，**fork 上的 Actions 默认是关闭的**；要用得自己去 `Actions`
> 页面手动启用，时长算在你自己的额度里。）

> ⚠️ GitHub Actions 只负责定时触发一次性签到，不会启动 Web 控制台。首次扫码登录和配置调整建议先在本地或 Docker 环境完成。

#### 1. 本地生成配置和凭证

先按「本地部署」或「Docker 部署」完成一次扫码登录，并确认手动执行签到正常。完成后项目目录里会有：

| 文件 | 说明 |
| --- | --- |
| `config.yaml` | 私密运行配置，可能含渠道密钥，放入 `MIYOUQIAN_CONFIG` Secret |
| `data/credentials.yaml` | 登录凭证（含账号信息），不要提交仓库 |

#### 2. 创建项目并启用 Actions

点仓库右上角的 `Use this template` → `Create a new repository`，把项目创建到你自己的 GitHub 账号下。

进入你创建的新仓库后，打开 `Actions` 页面。如果页面提示 workflow 被禁用，点一下启用。

开启 Actions 后，无论有没有配置 Secrets 都会每天执行一次。**不要在原项目仓库里配置你的账号凭证**，也不要把凭证发给项目作者。

#### 3. 添加 GitHub Secrets

进入你创建的新仓库：`Settings` → `Secrets and variables` → `Actions` → `New repository secret`。

添加两个 Secret：

| Secret 名称 | 内容 |
| --- | --- |
| `MIYOUQIAN_CONFIG` | 复制 `config.yaml` 的完整内容 |
| `MIYOUQIAN_CREDENTIALS` | 复制 `data/credentials.yaml` 的完整内容 |

粘贴时保留 YAML 原本的换行和缩进。凭证过期、账号变化或推送配置变化后，重新复制最新文件内容覆盖对应 Secret 即可。

#### 4. 修改定时执行时间

默认每天北京时间 `09:20` 执行：

```yaml
schedule:
  - cron: "20 9 * * *"
    timezone: "Asia/Shanghai"
```

如果想改成每天北京时间 `18:30`，改为：

```yaml
schedule:
  - cron: "30 18 * * *"
    timezone: "Asia/Shanghai"
```

`cron` 的 5 个字段分别是：

```text
分钟 小时 日期 月份 星期
```

不建议设置在整点，例如 `0 9 * * *`，整点附近 GitHub Actions 排队更容易延迟。定时任务只会在默认分支上的 workflow 生效。

#### 5. 手动执行一次

进入你创建的仓库的 `Actions` 页面，选择 `米游签定时签到`，点击 `Run workflow` → `Run workflow`。

执行结束后查看「输出任务摘要」。作业根据本轮结构化记录显示业务终态、账号统计和通知回执计数。若执行步骤失败，作业保留失败状态。配置解析失败、账号选择错误或任务尚未建立轮次时，摘要会提示记录不可用。

#### Actions 注意事项

- 不要把 `config.yaml`、`data/credentials.yaml`、Actions 日志截图公开给别人
- 不要在原项目仓库提交 Issue、PR 或评论时粘贴任何账号凭证
- GitHub Actions 的定时任务可能会因平台负载延迟几分钟
- 公开仓库如果长期没有活动，GitHub 可能会自动停用定时 workflow
- `config.yaml` 里的 `schedule` 配置不会影响 Actions 定时，Actions 的执行时间以 `.github/workflows/checkin.yml` 为准
- 托管作业在临时工作区使用 `data/credentials.yaml`、`data/run_history.json` 和 `logs/`。这次运行的凭证更新与历史仅保存在作业工作区，跨次使用需要更新相应 Secret。
- 多账号场景下账号之间会随机等 1~2 小时（防风控），所以 workflow 的超时设成了 350 分钟；只跑一个账号可以把 `timeout-minutes` 改小

---

### 云函数部署
云函数由平台触发一次 CLI 签到。`index.main_handler` 将非零业务退出码转换为函数异常。平台可能对失败调用自动重试，配置触发器时需核对重试策略和账号间隔。

### 1.配置项目
参考 [快速开始](../README.md#快速开始)

使用 **Python 3.11** 运行时。将环境变量 `MIYOUQIAN_CONFIG` 设为函数内配置文件的路径，例如 `/mnt/myq/config.yaml`。在可写目录放置主配置与配套的 `data/credentials.yaml`。配置锁、恢复记录、凭证、历史和日志均需要写权限。临时目录随实例回收，长期保留历史需要持久卷。Actions 同名 Secret 保存的是 YAML 内容。

### 2.打包项目

在与目标平台架构匹配的 Linux Python 3.11 构建环境中，从项目根目录执行以下命令。输出路径应使用新的文件名，避免旧压缩包中的文件被保留。

```bash
package_dir=$(mktemp -d)
python -m pip install -r requirements.txt -t "$package_dir"
cp index.py "$package_dir/"
cp -R miyouqian "$package_dir/"
python -m zipfile -c myq-function.zip "$package_dir"/*
```

核对 ZIP 根目录包含 `index.py`、`miyouqian/` 和依赖。主配置、凭证、日志及私密备份应独立存储。上传前确认平台的依赖包体积上限和函数最长执行时间。默认多账号间隔为 60 至 120 分钟，600 秒超时只适用于可在该时间内结束的任务。

### 3.上传项目并配置自动运行
这里以腾讯云为例（阿里云等其它云服务提供商也有类似服务，方法类似）
#### 3.1 登录并创建云函数
打开 [腾讯云函数](https://console.cloud.tencent.com/scf/list)，登录后依次点击

>新建 > 从头开始 
> 
>函数类型:事件函数
> 
>**运行环境：Python 3.11**
> 
>时区:Asia/Shanghai
>
>提交方法：本地上传zip包
> 
>**执行方法：index.main_handler**
>
> 函数代码:上传[第二步](#2打包项目)压缩的压缩包
> 
> 高级设置：
> 
> 初始化超时时间:30
> 
> 执行超时时间:600

勾选同意协议后完成创建
#### 3.2 配置触发器
创建完成后点击你刚刚创建的云函数，选择触发管理>创建触发器
>触发周期：自定义触发周期（推荐）
> 
> Cron表达式:
> 
> 注：这里的Cron表达式和上文中的规则不一样，这里需要7个字段，分别是 
> 
> 秒 分钟 小时 日 月 星期 年
> 
> 示例：
> 
> 每天早上7点30触发：0 30 7 * * * *
> 
> 详细参照[定时触发器说明](https://cloud.tencent.com/document/product/583/9708)

---

### 日常维护（Actions 部署）

- **凭证过期**：本地重跑一次 `uv run python main.py`，重新扫码登录所有账号（会更新
  `data/credentials.yaml`），再把新内容覆盖到 GitHub Secret 的 `MIYOUQIAN_CREDENTIALS`。
- **只跑某个账号**：Actions 页面 → Run workflow → `account` 填账号名，留空 = 全部。
- **只跑游戏签到 / 只跑米游币**：Run workflow → `执行模式` 下拉里选。
- **出问题先看**作业失败步骤及脱敏统计。需要逐项排查时，在本机控制台查看对应账号的预览与运行历史。
  大部分「登录失效 / Cookie 过期」重新扫一次码就好；米游社规则变化时可能要等上游更新。
