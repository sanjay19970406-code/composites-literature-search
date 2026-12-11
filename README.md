# composites-literature-search

面向复合材料力学领域的文献检索技能，支持按期刊名录与正式出版年检索文献、核查数据库覆盖与原文证据，并导出中文核查报告与纳入清单，适用于理论、建模、表征、试验与损伤等专题。

同时，将其安装到本地后也可通过修改使其适配任意领域的文献检索。

除纯公开库模式（`Crossref + OpenAlex`）外，本技能已集成 **Elsevier API 黑盒增强与配额守卫机制**：在校园网或机构订阅环境下，支持通过 `Scopus` 跨刊全字段防漏检、通过 `ScienceDirect Article Retrieval` 定向补全闭源摘要与正式卷期、按需取回高相关全文并在本地离线拆解证据片段；全部脚本仅依赖 Python 3.7+ 标准库。

## 目录结构

```text
composites-literature-search/
├── SKILL.md                          # 技能主说明、凭据安全铁律与检索工作流
├── README.md                         # 仓库说明与校园网 Elsevier API 配置指引
├── LICENSE.search4paper              # 上游项目 MIT 许可协议
├── references/
│   ├── journals.json                 # 默认 17 本复合材料力学期刊名录
│   ├── shear-lag.json                # 剪滞专题检索配置示例
│   ├── review-export.md              # 证据复核与结果导出规范
│   └── elsevier-api-setup.md         # 校园网 Elsevier API 申请与 .env 安全配置详版教程
└── scripts/
    ├── plan.py                       # 生成检索方案 JSON（仅依赖 Python 3.7+ 标准库）
    ├── search.py                     # Crossref + OpenAlex + Scopus + ScienceDirect META_ABS 漏斗采集
    ├── elsevier.py                   # 黑盒 Elsevier 网关、配额守卫、全文拉取、离线摘录与防泄露校验
    └── export_review.py              # 生成复核表、覆盖统计与最终中文清单/报告（带防泄露门禁）
```

## 校园网订阅用户：一步步申请并配置 Elsevier API

如果您所在的高校或科研机构已订阅 Elsevier（`ScienceDirect` / `Scopus`）资源，并可连接 **校园网或校外 VPN**，按以下五步操作即可自动启用闭源摘要补全与全文精读（详尽排错与 macOS/Linux 指令见 [references/elsevier-api-setup.md](references/elsevier-api-setup.md)）：

1. **连接校园网并登录开发者门户**：先确保电脑处于校园网环境或已拨通学校 VPN，随后用浏览器访问 <https://dev.elsevier.com/>，点击 `I want an API key` 并使用学校邮箱或个人 ScienceDirect 账号登录。
2. **创建学术用途 API Key**：点击 `Create API Key`，标签填写如 `LiteratureSearch`，网址可填个人主页或学校主页（或 `https://localhost`），勾选 `API Service Agreement` 与 `Text and Data Mining (TDM)` 学术条款并提交，获得一串 32 位十六进制 `API Key`。
3. **安全写入本地 `.env`（避免泄密与粘贴错误）**：秘钥必须保存在本机用户家目录 `.env`（Windows 路径为 `C:\Users\<用户名>\.env`，macOS/Linux 为 `~/.env`），切勿发给 AI 对话或提交至任何 Git 仓库。
   - **推荐方式（Windows 记事本打开写入）**：在 PowerShell 运行 `notepad $HOME\.env`，另起一行写入 `ELSEVIER_API_KEY=你的32位API_KEY`（等号两侧无空格、不加引号），UTF-8 保存即可。
   - **隐藏输入方式（Windows PowerShell 不回显）**：
     ```powershell
     $k = Read-Host "Paste ELSEVIER_API_KEY (hidden)" -AsSecureString
     $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($k)
     $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr).Trim()
     if ($plain.Length -lt 16) { Write-Warning "秘钥长度过短（当前仅 $($plain.Length) 位），请核对后再试。" } else { Add-Content -Path "$HOME\.env" -Value "ELSEVIER_API_KEY=$plain" -Encoding UTF8; Write-Host "Saved (length: $($plain.Length))." }
     ```
   - **macOS / Linux 隐藏输入**：
     ```bash
     printf "Enter ELSEVIER_API_KEY (typing hidden): " && read -rs val && echo && [ ${#val} -ge 16 ] && printf "ELSEVIER_API_KEY=%s\n" "$val" >> "$HOME/.env" && chmod 600 "$HOME/.env" && echo "Saved (length: ${#val})."
     ```
4. **验证生效且零泄露**：在技能目录运行以下检查（只输出布尔状态，绝不打印秘钥文本）：
   ```bash
   python -B scripts/elsevier.py check-env
   ```
   若返回 `{"elsevier_api_key": true, ...}` 即配置成功。只有在完全离校且无法使用校园 VPN 时，才需向高校图书馆咨询申请可选的 `ELSEVIER_INST_TOKEN`。若需缓解免费库 OpenAlex 的并发限流，也可按同样格式在 `.env` 选配免费的 `OPENALEX_API_KEY`。
5. **黑盒安全与配额保护说明**：脚本仅允许访问 `https://api.elsevier.com/content/` 下的只读文献接口（跨域名重定向自动剥离认证头）；单次默认请求上限 `600` 次、每周配额 `X-RateLimit-Remaining` 保底红线 `2,000` 次、已编卷文献共享缓存永久复用。触发配额守卫时脚本自动保留缓存并以退出码 `3` 暂停，经您确认后再按原目录续传。

## 使用方式

### 作为 Antigravity 技能使用

将本仓库目录放置于 Antigravity 技能目录（例如 `~/.gemini/config/skills/composites-literature-search`）后，即可在对话中直接提出复合材料力学检索需求，或在 App / CLI 中通过 `/composites-literature-search` 主动调用本技能。

由于读取家目录 `~/.env` 与访问外部文献接口需要在标准沙箱外（`BypassSandbox: true`）执行，如需免除每次调用脚本时的权限确认弹窗，可在 Antigravity 客户端 **Settings → Permissions → This Computer → Terminal commands** 中添加一条限定于本技能脚本目录的 `Allow` 规则（以 Windows 全局目录为例，将 `<用户名>` 替换为实际系统用户名，macOS/Linux 及排障说明详见 [references/elsevier-api-setup.md](references/elsevier-api-setup.md) 第六节）：

```text
regex:python -B (?:[A-Za-z]:)?[\\/]Users[\\/]<用户名>[\\/]\.gemini[\\/]config[\\/]skills[\\/]composites-literature-search[\\/]scripts[\\/](?:elsevier|search|plan|export_review)\.py(?: .*)?
```

### 脚本工作流（Python 3.7+，纯标准库）

1. **检查可用凭据（只返回布尔值）**：
   ```bash
   python -B scripts/elsevier.py check-env
   ```
2. **生成检索方案**：使用 `scripts/plan.py` 生成待确认的方案文件（剪滞专题可指定 `--profile shear-lag`，其他专题可通过 `--terms-file` 传入词表与纳入/排除规则）：
   ```bash
   python -B scripts/plan.py --profile shear-lag --sent-at 2026-12-03 --out DRAFT.json
   ```
3. **第一阶段采集与候选补全**：确认方案（将 `confirmed` 设为 `true`）后，运行 `scripts/search.py` 抓齐 `Crossref + OpenAlex` 书目；若存在 `ELSEVIER_API_KEY`，自动串联 `Scopus` 全刊查漏与 `10.1016/` 候选 `META_ABS` 摘要/正式卷期补全（无秘钥时自动退回纯公开库模式）：
   ```bash
   python -B scripts/search.py --plan PLAN.json --out RUN_DIR
   ```
4. **第二阶段高相关全文与离线拆解**：对初筛后高相关或待核实的 `10.1016/` 文献清单（`SHORTLIST.txt`），先取回全文再离线提取方法与验证证据段：
   ```bash
   python -B scripts/elsevier.py fetch-full --cache .literature-cache --dois-file SHORTLIST.txt
   python -B scripts/elsevier.py digest --cache .literature-cache --dois-file SHORTLIST.txt --plan PLAN.json --out DIGEST.txt
   ```
5. **证据复核、清单导出与防泄露自检**：完成逐篇审读后使用 `scripts/export_review.py` 导出中文 Markdown 报告与 CSV 清单（内置防泄露门禁），并可额外执行扫描确认研究与缓存目录零秘钥残留：
   ```bash
   python -B scripts/elsevier.py verify-no-leak --paths RUN_DIR .literature-cache
   ```

## 来源与许可

本技能的按期刊建立书目、保留数据快照与核验覆盖率的工作方式源自 [search4paper](https://github.com/maojianhuan/search4paper)，上游许可协议见本仓库内的 [LICENSE.search4paper](LICENSE.search4paper)（MIT 许可）。
