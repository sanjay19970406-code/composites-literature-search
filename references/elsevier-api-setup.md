# Elsevier API 申请与本地 `.env` 安全配置教程（校园网订阅适用）

本指南面向所在高校或科研机构已订阅 Elsevier（`ScienceDirect` / `Scopus`）资源、并可连接 **校园网或校外 VPN** 的用户。按以下步骤申请个人学术检索 `API Key` 并保存至本机 `.env` 文件后，`composites-literature-search` 技能即可自动继承学校订阅权限，实现跨刊闭源摘要防漏检、正式印刷卷期校核与高相关全文精读。

## 一、适用前提与工作原理

配置完成后，检索请求仅在用户本机通过 Python 标准库脚本直连 `https://api.elsevier.com/content/`，不经过任何第三方中转，秘钥也绝不展示给 AI 代理或写入研究报告。

1. **校园网 IP 自动继承订阅权限**：在高校校园网（或已拨通学校 VPN）环境下，使用个人申请的免费 Elsevier `API Key`，即可直接调用机构已购年份与刊种的 `ScienceDirect` 摘要及全文接口（`view=META_ABS` / `view=FULL`）与 `Scopus` 搜索接口。
2. **黑盒隔离原则**：所有秘钥均保存在用户家目录 `.env`（Windows 默认为 `C:\Users\<你的用户名>\.env`，macOS/Linux 默认为 `~/.env`），切勿将秘钥粘贴在聊天框、检索方案、Git 仓库或分析报告中。

## 二、登录 Elsevier 开发者门户并创建 API Key

请先确认电脑已连接 **校园网或学校 VPN**，再按以下步骤操作（通常 2 分钟内完成）：

1. 打开浏览器访问 Elsevier 开发者官网：<https://dev.elsevier.com/>。
2. 点击页面中的 **`I want an API key`**（或右上角登录入口），使用个人常用邮箱或学校邮箱登录已有 Elsevier / ScienceDirect 账号；若尚未注册，请按提示完成注册并验证邮箱。
3. 登录后点击 **`Create API Key`**，按如下建议填写表单：
   - **Label（标签名称）**：填写便于识别的名称，例如 `LiteratureSearch` 或 `PyCReview`。
   - **Website URL（关联网址）**：如有个人科研主页可如实填写；若无个人主页，可填写所在高校主页地址或 `https://localhost`。
   - **服务条款**：勾选阅读并同意 `API Service Agreement` 与 `Text and Data Mining (TDM)` 学术非商业使用条款。
4. 点击提交后，系统会立即生成一串 **32 位十六进制字符** 的 `API Key`（例如 `a1b2c3d4...` 形式，此处仅作格式示意）。建议保持该网页开启，待确认写入 `.env` 成功后再关闭。

## 三、将秘钥安全保存至本地 `.env`

请选择以下任意一种最顺手的方式，将 `ELSEVIER_API_KEY` 写入本机 `.env` 文件。注意等号两侧 **不要留空格**、秘钥两端 **不要加引号**，也不要把网页旁的标签文字一起复制进去。

### 方式 A：Windows 记事本可视化保存（最稳妥、避免粘贴异常）

在 Windows PowerShell 中运行以下命令直接用记事本打开或新建 `.env`：

```powershell
notepad $HOME\.env
```

如果弹窗提示是否创建新文件，点击确定，在文件末尾另起一行粘贴（将示例占位替换为实际拿到的 32 位秘钥）：

```dotenv
ELSEVIER_API_KEY=你的32位API_KEY
```

随后按 `Ctrl + S` 保存（编码选择 UTF-8，确保文件名保持 `.env` 而非 `.env.txt`）并关闭记事本。

### 方式 B：Windows PowerShell 终端隐藏输入保存

若希望全程不在屏幕回显秘钥字符，可在 PowerShell 中运行下列命令，按提示粘贴后回车（输入过程屏幕上不会显示任何字符，并在保存前自动校验是否粘成了空值或超短字符）：

```powershell
$k = Read-Host "Paste ELSEVIER_API_KEY (hidden)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($k)
$plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr).Trim()
if ($plain.Length -lt 16) { Write-Warning "秘钥长度过短（当前仅 $($plain.Length) 位），请核对是否粘贴完整后重试。" } else { Add-Content -Path "$HOME\.env" -Value "ELSEVIER_API_KEY=$plain" -Encoding UTF8; Write-Host "Saved successfully (length: $($plain.Length))." }
```

### 方式 C：macOS / Linux 终端隐藏输入保存

```bash
printf "Enter ELSEVIER_API_KEY (typing hidden): " && read -rs val && echo && [ ${#val} -ge 16 ] && printf "ELSEVIER_API_KEY=%s\n" "$val" >> "$HOME/.env" && chmod 600 "$HOME/.env" && echo "Saved (length: ${#val})." || echo "Invalid or too short key; nothing saved."
```

### 可选补充凭据说明

- **校外无 VPN 时使用机构令牌（`ELSEVIER_INST_TOKEN`）**：若平时在校园网内或使用校外 VPN，一般**无须申请**该项；只有必须脱离校园网且学校图书馆提供机构令牌时，才按同样格式另起一行追加 `ELSEVIER_INST_TOKEN=你的机构令牌`。
- **OpenAlex 免费加速秘钥（`OPENALEX_API_KEY`）**：若后续需消除免费公开库 OpenAlex 的高并发 `429` 限流，可在 <https://openalex.org/> 申请免费秘钥并在 `.env` 中追加 `OPENALEX_API_KEY=你的OpenAlex秘钥`；未配置时脚本照常运行。

## 四、零泄露验证与配额账本检查

完成保存后，在终端切换至技能目录并执行以下两条命令，确认秘钥已生效且无泄密风险（两条命令均只输出布尔值与扫描计数，不会打印任何秘钥文本）：

```bash
python -B scripts/elsevier.py check-env
```

预期返回应当看到 `{"elsevier_api_key": true, "elsevier_inst_token": false, ...}`（仅当需要校外直连时才会用到 `elsevier_inst_token`）。若已开始运行检索，可随时离线查看本地缓存记录的每周配额余量：

```bash
python -B scripts/elsevier.py quota-status --cache 你的缓存目录/.literature-cache
```

每次交付检索清单前，建议顺手执行一次安全扫描验证研究目录与缓存均未混入秘钥：

```bash
python -B scripts/elsevier.py verify-no-leak --paths 你的研究目录 你的缓存目录
```

## 五、每周额度保护与断点确认规则

为防止宽泛关键词一次性刷光您账号的每周 API 配额，技能内置了 **四级漏斗 + 双层熔断保护**：

1. **共享持久化缓存**：默认复用上级目录 `.literature-cache/elsevier/`，已正式编卷的文献摘要与正文永久缓存、跨专题零次扣费复用；`Scopus` 搜索页与在印无卷号稿件有效期为 `7` 天。
2. **默认配额守卫**：每轮在线检索最多发出 `600` 次实时 Elsevier 请求（`--elsevier-max-calls`），每周配额响应头 `X-RateLimit-Remaining` 低于或等于 `2,000` 次保底线（`--elsevier-reserve`）时触发保护。
3. **退出码 `3` 断点暂停与确认续传**：触发单次上限或每周保底线时，脚本先保存全部已取回缓存并干净退出（退出码 `3`），打印本次已用次数、本周剩余额度、配额重置时间以及预估尚需次数。确认继续后，按原目录再跑一次即可零重复扣费续传；若明确允许动用每周保底额度，请附带 `--allow-below-reserve` 并按需要下调 `--elsevier-reserve`。

## 六、Antigravity 客户端免弹窗白名单配置（可选推荐）

由于联网检索与读取家目录 `.env` 需要在标准沙箱外（`BypassSandbox: true`）执行，Antigravity 默认会在每次运行 Python 脚本时请求人工确认。可在客户端添加一条限定于本技能脚本目录的放行规则，实现安全自动执行（仅放行本技能的 4 个标准库脚本，不放开全局任意 `python` 命令）：

1. 打开 Antigravity 客户端 **Settings → Permissions → This Computer → Terminal commands**（若当前工作区在 **Settings → Projects** 中启用了独立项目权限，请确认其处于 **Inherit Global** 或在项目级同步添加）。
2. 点击 **Add**，左侧选择 **Allow**，按操作系统填入以下 **1 条 `regex:` 规则**（将 `<你的用户名>` 替换为实际系统用户名；若技能安装在项目级 `.agents/skills/` 等其他位置，将中间路径替换为实际目录即可）：

   - **Windows 环境（PowerShell / `cmd`）**：Windows Shell 下普通文本规则要求整行逐字完全一致，必须使用 `regex:` 正则前缀并兼容盘符剥离与斜杠归一化：
     ```text
     regex:python -B (?:[A-Za-z]:)?[\\/]Users[\\/]<你的用户名>[\\/]\.gemini[\\/]config[\\/]skills[\\/]composites-literature-search[\\/]scripts[\\/](?:elsevier|search|plan|export_review)\.py(?: .*)?
     ```
   - **macOS / Linux 环境**：
     ```text
     regex:python -B /(?:Users|home)/<你的用户名>/\.gemini/config/skills/composites-literature-search/scripts/(?:elsevier|search|plan|export_review)\.py(?: .*)?
     ```

## 七、常见问题排查

| 现象 | 常见原因 | 排查建议 |
|---|---|---|
| 本机终端 `check-env` 为 `true`，但代理运行时报 `false` | 代理在隔离家目录的标准沙箱（`BypassSandbox: false`）内执行了检测 | 更新至最新版 `SKILL.md`，确保 `check-env` 与在线检索步骤以 `BypassSandbox: true` 运行 |
| 已添加 `Terminal commands` 放行规则，运行脚本仍每次弹窗 | Windows 下填入了不带 `regex:` 的普通文本前缀，或项目级设置覆盖了全局规则 | 改用第六节的 `regex:` 整行正则规则，并确认项目权限处于 `Inherit Global` 且无更高优先级的 `Ask` 通配项 |
| 本机终端运行 `check-env` 也返回 `elsevier_api_key: false` | `.env` 路径不在当前用户家目录，或变量名拼写有误、保存成了 `.env.txt` | 在 PowerShell 运行 `Test-Path $HOME\.env` 核查真实文件名，确保键名严格为 `ELSEVIER_API_KEY=` |
| `ScienceDirect` 仅返回题名或报 `401/403` | 当前网络脱离了学校校园网或未启用校外 VPN，或目标刊不在学校订阅年份内 | 确认已连入校园网或开启学校 VPN；如确需校外直连，向高校图书馆咨询是否提供 `InstToken` |
| `Scopus` 与 `ScienceDirect` 都报权限不足 | 新建 Key 尚未完全同步，或填写表单时未勾选学术/TDM 条款 | 等待数分钟后重试，或在开发者后台核对 Key 状态是否为 Active |
