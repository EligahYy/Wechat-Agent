# 半托头程CRM 日常使用 SOP

适用于云端共用版 `v2.1` 与本地单机版 `v1.0.1`（Mac 单机环境安装见 [Mac 单机部署 (`MAC_SETUP.md`)](MAC_SETUP.md)，云主机部署见 [云端部署文档 (`CLOUD_SETUP.md`)](CLOUD_SETUP.md)）。

## 一、管理员初始化 SOP（仅首次）

1. 登录后台打开左侧 **「应用后台管理」**。
2. **配置模型与自动整理**：点击「配置云端模型」填入 `https://api.deepseek.com/v1`、模型 `deepseek-flash` 与密钥；在同卡片右侧开启 **AI 自动整理** 并选择间隔（推荐 `60分钟`）。
3. **创建成员账号**：在「团队成员账号」点击「创建账号」，填写登录名、姓名、初始密码，勾选负责区域（`欧区 EU` / `美区 GLO`）。

## 二、成员接入与隐私保护 SOP

1. **准备桌面微信**：Mac 安装官网版微信（`4.1.7+ ~ 4.2.x+`），登录工作微信，在微信「设置 -> 通用」取消勾选「有更新时自动升级微信」。
2. **（可选）首次安装前预填私人黑名单防首采**：若工作微信里有绝不希望首次扫描上传的亲友，可在运行安装命令前先写入本机 `~/.wechat-agent-collector/local_blacklist.txt`（每行一个 `name:微信备注名`、`wxid_xxx` 或 `xxx@chatroom`），采集器首次同步前会自动上报生效。
3. **首次从 0 到 1 绑定采集器（全程无需关闭 SIP）**：
   - 登录网页工作台 -> 进入 **「设置 -> 我的工作微信采集状态」** -> 点击 **「一键复制安装命令」**；
   - 打开 Mac「终端」粘贴回车：
     - 全新无环境 Mac 会自动拉取独立 Python 3.12 与云端预编译 `wx-cli` 组件；
     - 若提示隐私权限，在自动打开的「系统设置 -> 隐私与安全性 -> 完全磁盘访问权限」勾选当前终端应用，按 `Command+Q` 彻底退出并重开终端后再次粘贴同一条命令继续；
     - 若本机首次接入尚未提取微信数据库密钥（Apple Silicon `arm64`），脚本自动进入 `[2.5/4]` 免关 SIP 自举：自动检查/引导安装命令行调试工具 `lldb` -> 输入 `y` 确认一次性本机 ad-hoc 重签名（保留微信聊天数据）-> 自动重开微信捕获并本地校验密钥写入 `wx-cli`（全程密钥不打印、不上传）；
   - 在弹出的微信账号列表中选择工作微信完成绑定；安装完成后 Mac 右上角出现 **`🟢 头程采集`** 状态栏图标（默认不占底部 Dock 栏），可随时点 **「立即同步最新消息」**、**「暂停同步 1 小时」** 或图形化切换绑定工作号。
4. **拉黑私人好友与误删恢复**：统一在 **「联系人身份」** 勾选或点击行内 **「永久移除」**（输入 `确认永久移除`），系统立即物理清除已同步私聊并加入同步黑名单；误拉黑可在 **「设置 -> 我的同步黑名单」** 点 `移出` 恢复。
5. **选错私人微信号自救**：点击「设置」页 **「选错微信号？解绑并清除该号上云数据」**，一键清空该微信号上传数据后重新复制命令绑定工作号。

## 三、每日跟进 SOP

### 1. 处理「跟进待办」
每天按 5 个页签顺序清零当日动作：
- **`待响应`**：商家发来新询价尚未报价，或需催物流服务商核价（`催服务商`）。
- **`破冰与触达`**：新入库商家首轮摸底，或价卡更新波次触达。
- **`报价攻坚`**：已报具体单价，跟进比价反馈或时效顾虑。
- **`核单与老客`**：口头拍板盯建 `EU-FH` / `FH` 平台单，或老客复购跟进。
- **`全部`**：全量待办视图（含已顺延排期项）。

**单条待办动作**：
- 同一家公司若有多个并行询盘批次，会在同一公司卡片下列出多条待办，逐条独立点击 **`完成`**（可顺手补一句沟通结论同步写入流水）、**`记结果`**、**`明天 / 下周`** 顺延或 **`忽略`**，互不干扰。
- 商家回复“最近没货/先加着”时，点 **`等价卡`** 移入待价卡池；有新价卡时点右上角 **`价卡更新推进`** 批量下发触达待办，微信发出价卡后系统自动核销闭环。

### 2. 维护「公司档案」
- **多沟通人归并**：同一家客户老板、物流、财务分别加了微信或同在专群时，打开公司详情点 **`合并公司`**（或「店铺与沟通人 -> 关联微信」）归并到同一档案，记忆账本与待办自动整合。
- **备货服务商与五大区块长期记忆账本**：档案头部展示 **「常用」主力画像** 与 **「最新」批次**；下方「备货记录表」记录每票 **服务商**、渠道、货量与单价，并自动汇总进右上角 **`记忆账本`**（常备货品与货量规律、合作与报价服务商记录、曾走渠道与分航线价格底账、常用提货信息、报关与作业硬约束），支持一键复制摘要。
- **误建档案删除**：
  - 删除 `跨区线索` 或仅需删掉当前大区误建档案时，弹窗默认选 **「仅移除本区档案（保留商家身份）」**，不会影响另一大区正在跟进的正式档案；
  - 确认对方整体是货代同行或无关人员时，再选「标为服务商/同行」或「标为非业务」彻底防重建。

### 3. 核对「联系人身份」与同步黑名单
- **身份标注与 AI 批量识别**：默认显示「我的微信」联系人，可切「本区全部」。首次推送满 12 秒静默后系统自动运行 AI 身份识别与 0→1 全历史建档；日常也可点击右上角 **「AI 识别未定身份」** 批量归类，或在 **「疑似非商家」** 标签页复核被误标为商家的货代同行/内部同事（一键改标 `平台` / `服务商` / `非业务` 加锁）。
- **永久移除权限与管理员分组视图**：普通成员仅可永久移除本人已绑微信采集的联系人；已绑微信的管理员在移除本人微信联系人时默认选 `仅从我本人微信移除`，也可切 `全局永久移除`。管理员在「设置」页可查看 `全局黑名单` 及按成员账号分组的个人黑名单概况（其他成员个人条目在服务端强制脱敏且不可代恢复）。

## 四、Mac 采集器日常运维命令 SOP

以下命令均在 Mac「终端 (Terminal)」直接粘贴执行：

### 1. 安装或覆盖重装（含首采前预填私人黑名单）

如需在首次同步前预填亲友备注名（可选）：

```zsh
mkdir -p ~/.wechat-agent-collector
cat >> ~/.wechat-agent-collector/local_blacklist.txt << 'EOF'
name:家人备注名
EOF
```

随后登录网页工作台进入 **「设置 -> 我的工作微信采集状态」**，点击 **「一键复制安装命令」** 粘贴到终端回车（覆盖重装会自动停掉旧采集进程并重新绑定）。

### 2. 查看状态、立即同步、临时暂停与恢复（不断后台服务）

```zsh
~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json status
~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json trigger-sync
~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json pause --minutes 60
~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json resume
tail -n 50 ~/.wechat-agent-collector/logs/collector.out.log
```

### 3. 停用采集器（关闭后台同步与开机自启，保留本机绑定配置）

```zsh
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || launchctl unload -w ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || true
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist 2>/dev/null || launchctl unload -w ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist 2>/dev/null || true
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist 2>/dev/null || launchctl unload -w ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist 2>/dev/null || true
~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json stop-managed --include-menubar 2>/dev/null || true
```

### 4. 启用采集器（恢复已停用的后台同步与开机自启）

```zsh
[[ -f ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist ]] && launchctl load -w ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist
launchctl load -w ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist
[[ -f ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist ]] && launchctl load -w ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist
```

### 5. 打开右上角状态栏图标 / 在底部 Dock 栏显示采集助手

采集助手默认常驻 Mac **右上角菜单栏**（`🟢 头程采集`）且不占底部 Dock 栏。若误点「退出状态栏图标」想重新打开右上角图标：

```zsh
launchctl load -w ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || true
launchctl kickstart -k "gui/$(id -u)/com.temucrm.wechat-collector-menubar"
```

若希望**同时在 Mac 底部 Dock 栏显示采集助手图标**（`--show-dock`）：

```zsh
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || launchctl unload ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || true
~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json stop-managed --include-menubar 2>/dev/null || true
launchctl load -w ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist 2>/dev/null || true
nohup ~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json menubar --show-dock >/dev/null 2>&1 &
```

### 6. 彻底停掉并卸载本机采集器

- **方式 A：仅卸载本机采集器（保留云端已同步的历史客户与聊天记录）**
  新版采集器可直接执行：
  ```zsh
  ~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json uninstall
  ```
  兼容任意历史版本的通用卸载步骤：
  ```zsh
  launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || launchctl unload -w ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || true
  launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist 2>/dev/null || launchctl unload -w ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist 2>/dev/null || true
  launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist 2>/dev/null || launchctl unload -w ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist 2>/dev/null || true
  ~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json stop-managed --include-menubar 2>/dev/null || true
  rm -f ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist ~/Library/LaunchAgents/com.temucrm.wechat-collector.plist ~/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist
  rm -rf ~/.wechat-agent-collector
  ```

- **方式 B：卸载本机采集器并同时清空该微信号在云端的上传数据**（如选错私人微信或员工离职退机）：
  保持联网状态下执行：
  ```zsh
  ~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json uninstall --purge-cloud
  ```
  （旧版采集器可先执行 `~/.wechat-agent-collector/venv/bin/wechat-collector --config ~/.wechat-agent-collector/config.json unbind --purge`，再按上方通用卸载步骤删除 LaunchAgents 文件与 `~/.wechat-agent-collector` 目录。）

### 7. 免关闭 SIP 探测或手动重新提取微信数据库密钥（排障专用）

当桌面微信重装覆盖升级后出现无法解密本地库时，**切勿关闭 macOS SIP（无需 `csrutil disable`，也不要运行 `sudo wx-cli key scan`）**，直接在终端执行以下命令即可自动重签并提取密钥：

```zsh
~/.wechat-agent-collector/venv/bin/python ~/.wechat-agent-collector/runtime/scripts/wx_key_macos_42.py \
  --probe-ready \
  --wx-cli-bin ~/.wechat-agent-collector/runtime/.local/tools/wx-cli/prebuilt/bin/wx-cli

~/.wechat-agent-collector/venv/bin/python ~/.wechat-agent-collector/runtime/scripts/wx_key_macos_42.py \
  --auto-extract-key \
  --wx-cli-bin ~/.wechat-agent-collector/runtime/.local/tools/wx-cli/prebuilt/bin/wx-cli \
  --timeout 180
```
