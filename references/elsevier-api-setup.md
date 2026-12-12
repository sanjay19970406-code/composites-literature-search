# 多出版商免费学术 API 申请、用户指定缓存与升级配置指南

本指南面向所在高校或科研机构已订阅 Elsevier（`ScienceDirect` / `Scopus`）、Springer Nature（`SpringerLink` / *Nature*）或 Wiley Online Library 资源的科研人员，说明如何在**零付费、无需联系图书馆或出版商管理员审批**的前提下，分步自助配置五大免费学术接口秘钥与跨项目共享缓存目录，使 `composites-literature-search` 技能同时兼顾文献查全率与配额经济性。

## 一、五类接口分工与四级经济性策略

所有请求均在本机由 Python 标准库脚本直连各出版商官方域名白名单，不经过任何第三方中转，秘钥也绝不回显给 AI 代理或写入研究报告：

| 环境变量名 | 覆盖范围与数据深度 | 免费额度与刷新周期 | 在四级检索漏斗中的核心分工 |
|---|---|---|---|
| `OPENALEX_API_KEY` | 全球学术文献书目、约 65% 还原摘要、OA 直链与参考文献拓扑 | 每日免费 **1.00 美元**额度（UTC 00:00 重置，单篇 DOI 直查免费） | **第一级**：低成本完成全刊逐年底表普查与 OA 标记识别 |
| `ELSEVIER_API_KEY` | Scopus `COMPLETE`（全出版商摘要与全作者）+ ScienceDirect `FULL`（`10.1016/` XML 全文） | **7 天滚动刷新**（Scopus 20,000 次 / 周，ScienceDirect 10,000 次 / 周） | **第二/三/四级**：跨刊查漏、批量补齐第三方摘要，以及提取爱思唯尔正文与引文 |
| `SPRINGER_META_API_KEY` | SpringerLink 与 *Nature* 全平台（含闭源与开源）书目与完整摘要 | **500 次 / 天**，100 次 / 分钟（UTC 00:00 独立重置） | **第二/三级**：优先用日更额度做 Springer 专刊补充检索及 18 DOI 批量补摘要 |
| `SPRINGER_OA_API_KEY` | *npj* 系列、*Nature Communications* 及混合刊中 OA 论文的原生 `JATS` 全文 XML | **500 次 / 天**，100 次 / 分钟（与 Meta Key 独立分开核算） | **第四级**：无损提取开放获取论文的正文、公式源码与结构化参考文献 |
| `TDM_API_TOKEN` | 所在高校已订购的 Wiley 闭源期刊 + 全部 OA 期刊原版 PDF | **无日/月总篇数上限**；突发 3 篇 / 秒，持续 60 次 / 10 分钟 | **第四级**：配合校园网 IP 或学校全局 VPN 自动流式下载 Wiley 原版 PDF |

**经济性与全面性四级联动规则**：
1. 占总文献量 99% 的十万级底表仅由免费的 Crossref 与高额度的 OpenAlex `filter=` 完成，不碰有限额接口。
2. 历史年份底表（`年份 <= 当年 - 2`）在抓全后永久缓存，`当年 - 1` 缓存 30 天，`当年` 与关键词页缓存 7 天，避免隔日或跨项目重扫老卷期。
3. 候选摘要补齐严格遵守**先日更池后周更池、单次 18 DOI 批量 `OR` 合并**（`Springer Meta -> Scopus COMPLETE -> ScienceDirect META_ABS`）。
4. 仅在摘要初筛后通过 `--dois-file` 定向提取入选条目全文，已知非 OA 的闭源 Springer 条目零请求直接列入 `manual_or_external_oa` 手工清单，防止无效试错消耗额度。

## 二、五大免费秘钥自助申领分步教程

除以下五个接口外，完全离校且无校园全局 VPN 时才需向所属高校图书馆咨询可选的 `ELSEVIER_INST_TOKEN`；若使用校内网络或连接学校全局 VPN（注意**仅在浏览器登录 CARSI 网页认证不会为本机 Python 脚本提供校园网出口 IP**），无需任何人工审批即可按以下步骤领齐五把钥匙：

### 1. Elsevier `ELSEVIER_API_KEY`
1. 连接校园网或学校全局 VPN，访问 <https://dev.elsevier.com/>。
2. 点击 `I want an API key` 并使用机构或个人账号登录，点击 `Create API Key`。
3. 填写易于识别的标签名称（如 `LiteratureSearch`）与个人或学校网址（或 `https://localhost`），勾选 `API Service Agreement` 与 `Text and Data Mining (TDM)` 非商业科研条款并提交，复制生成的 32 位十六进制 `API Key`。

### 2. OpenAlex `OPENALEX_API_KEY`
1. 访问 <https://openalex.org/> 免费注册个人账户（无需绑定任何付款方式）。
2. 在账户设置页生成并复制个人 `API Key`。

### 3. Springer Nature 双秘钥（`SPRINGER_META_API_KEY` 与 `SPRINGER_OA_API_KEY`）
1. 访问 <https://dev.springernature.com/> 点击右上角注册账号并填写个人及高校信息。
2. 在接口勾选页面中勾选 **`Meta API`** 与 **`Open Access API`**（不建议勾选商业医药方向的 `LifeScience Meta API`）。
3. 提交并通过邮箱验证后，在控制台应用面板分别复制 `Meta API` 与 `Open Access API` 右侧显示的秘钥字符串（若控制台为两项各自签发独立 Key，请分别记录；若显示同一 Key 则两行填同一串即可）。

### 4. Wiley `TDM_API_TOKEN`
1. 在 <https://orcid.org/> 准备个人免费 ORCID 学者账号。
2. 访问 Wiley 文本与数据挖掘专页 <https://onlinelibrary.wiley.com/library-info/resources/text-and-datamining>，点击右上角通过个人账号或 ORCID 登录。
3. 进入 Wiley / Crossref click-through 授权流程，在线勾选非商业学术科研 TDM 条款并确认接受，复制生成的一串 36 位 UUID 格式令牌。

## 三、安全写入本机 `.env` 文件

所有秘钥统一保存在用户家目录 `.env`（Windows 默认为 `C:\Users\<你的用户名>\.env`，macOS 与 Linux 默认为 `~/.env`），切勿发给 AI 代理或提交到任何 Git 仓库。等号两侧不留空格、不加引号，按已申领项目写入：

### 方式 A：Windows 记事本可视化写入

在 PowerShell 中执行以下命令打开或新建 `.env`：

```powershell
notepad $HOME\.env
```

按实际拿到的接口另起一行粘贴（缺少哪项可暂不填，脚本自动兼容降级）：

```dotenv
ELSEVIER_API_KEY=你的Elsevier_Key
OPENALEX_API_KEY=你的OpenAlex_Key
SPRINGER_META_API_KEY=你的Springer_Meta_Key
SPRINGER_OA_API_KEY=你的Springer_OA_Key
TDM_API_TOKEN=你的Wiley_UUID_Token
```

按 `Ctrl + S` 保存（编码保持 UTF-8，确保文件名保持 `.env` 而非 `.env.txt`）后关闭。

### 方式 B：Windows PowerShell 隐藏输入写入

```powershell
$name = 'ELSEVIER_API_KEY'; $k = Read-Host "Paste $name (hidden)" -AsSecureString; $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($k)).Trim(); Add-Content -Path "$HOME\.env" -Value "$name=$plain" -Encoding UTF8
```

将单引号内的变量名按需替换为 `OPENALEX_API_KEY`、`SPRINGER_META_API_KEY`、`SPRINGER_OA_API_KEY` 或 `TDM_API_TOKEN` 重复执行即可。

### 方式 C：macOS / Linux 终端隐藏输入写入

```bash
printf "Enter ELSEVIER_API_KEY (typing hidden): " && read -rs val && echo && [ ${#val} -ge 16 ] && printf "ELSEVIER_API_KEY=%s\n" "$val" >> "$HOME/.env" && chmod 600 "$HOME/.env" && echo "Saved (length: ${#val})."
```

## 四、首次使用设置缓存存放路径与旧版升级迁移

新版技能不再强制向用户盘符写入硬编码默认目录，而是采用**用户自主选址 + 非云同步建议 + 一次提醒可关闭**机制：

1. **首次运行 `check-env` 检查凭据与安装环境**：
   ```bash
   python -B scripts/elsevier.py check-env
   ```
   脚本只返回布尔状态与本地配置摘要（如是否已设置缓存路径 `cache_configured`）。
2. **由用户选定缓存存放模式（二选一）**：
   - **模式 A（推荐：非云同步全局共享目录）**：指定一个不在 `OneDrive`、`iCloud`、`Dropbox` 或坚果云同步范围内的本地磁盘目录（Windows 参考 `%LOCALAPPDATA%\composites-literature-search\cache`，macOS 参考 `~/Library/Caches/composites-literature-search`，Linux 参考 `~/.cache/composites-literature-search`），跨项目共用底表与全文，避免云盘同步卡顿：
     ```bash
     python -B scripts/elsevier.py cache-config --mode global --path 你的非云同步全局缓存路径
     ```
   - **模式 B（保持按课题目录分开缓存）**：若你希望每个课题目录各自保留独立 `.literature-cache` 且以后无需再提示旧缓存迁移，可执行：
     ```bash
     python -B scripts/elsevier.py cache-config --mode per-project --dismiss-legacy-check
     ```
   - 无论选哪种模式，上述选择都会保存在你个人家目录非入库文件 `~/.composites-literature-search.json` 中，后续也随时可用 `cache-config` 更改，或通过环境变量 `LITERATURE_CACHE_DIR`、`--cache` 参数临时覆盖。
3. **从旧版技能升级时合并既有缓存（可选）**：
   - 仅当从旧版升级或首次配置且尚未关闭检查时，若 `check-env` 检测到课题旧目录遗留了 `.literature-cache` / `.elsevier-cache`、或工作区 `.agents/skills/` / `.gemini/skills/` 下存在版本更低并会遮蔽全局新版的旧技能副本，将在 `upgrade_notices` 中提醒一次。
   - 如需将多处旧课题目录内已抓好的底表与全文合并进共享全局缓存以免重抓浪费配额，可执行（建议先不带 `--delete-source` 试跑确认拷贝文件数，再追加 `--delete-source` 清理旧目录）：
     ```bash
     python -B scripts/elsevier.py migrate-cache --from 旧课题目录/.literature-cache --delete-source
     ```
   - 一旦当前版本升级检查无遗留告警（或执行 `--dismiss-legacy-check` 后），后续每次常规调用 `check-env` 将直接跳过目录扫描，不再打扰。
4. **短名单双向撤稿与勘误自动复核（v3.3.0，免有限额接口配额）**：
   - 执行 `elsevier.py digest` 汇总入选文献正文时，脚本默认免费并发请求 Crossref 单篇端点、Crossref `filter=updates:<DOI>` 反向更新查询及 OpenAlex 单篇 `is_retracted`（缓存 24 小时保鲜）；也可单独调用以下命令复核并同步写回候选清单与后续导出的 Markdown 报告：
     ```bash
     python -B scripts/elsevier.py check-updates --dois-file SHORTLIST.txt --run-dir RUN_DIR --apply-to-run-dir
     ```
   - 提示：从出版商网页挂出撤稿或勘误公告至 Crossref / Retraction Watch / OpenAlex 完成索引通常有数天至数周滞后；且出版商未分配新 DOI 的静默原位微调仍需在最终引用前结合出版商正文页核实。
5. **交付前零泄露验证**：
   ```bash
   python -B scripts/elsevier.py verify-no-leak --paths 你的研究目录 你的缓存目录
   ```

## 五、四级配额保护与断路熔断规则

1. **Springer 日额度双池独立保底**：`springer_meta` 与 `springer_oa` 分别按 UTC 自然日追踪每日 500 次上限，默认保底红线 `--springer-reserve 50`、单轮上限 `--springer-max-calls 150`；触线或收到 `HTTP 429` 时保存缓存并以退出码 `3` 暂停。
2. **Elsevier 周滚动池保底**：默认单轮上限 `--elsevier-max-calls 600`、每周响应头保底红线 `--elsevier-reserve 2000`，触线同样以退出码 `3` 暂停，需用户确认后方可继续或传入 `--allow-below-reserve`。
3. **Wiley 速率与校外 `403` 自动熔断**：连续下载原版 PDF 间隔 `6.5` 秒、限制 10 分钟滑窗不超过 `55` 次请求、对瞬时断流或 `5xx` 自动退避重试最多 `3` 次；一旦在非授权网络对第一篇闭源 Wiley 论文触发 `HTTP 403`，立即熔断跳过后续闭源条目并输出手工链接，避免无效重试。

## 六、Antigravity 客户端免弹窗白名单配置（可选推荐）

由于联网检索、读取家目录 `.env` 与读写共享缓存需在标准沙箱外（`BypassSandbox: true`）运行，可在客户端 **Settings → Permissions → This Computer → Terminal commands** 添加 **Allow** 规则（将 `<你的用户名>` 替换为实际系统用户名，Windows 环境下须保留 `regex:` 前缀；若使用项目级技能目录，请把中间路径改为实际技能绝对路径）：

- **Windows 环境（PowerShell / `cmd`）**：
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
| 首次执行 `search.py` 报错提示 `CACHE_UNCONFIGURED` | 尚未选定缓存路径，且未传入 `--cache` 或 `LITERATURE_CACHE_DIR` | 运行一次 `elsevier.py cache-config --mode global --path <目录>` 或 `--mode per-project` 完成初始化即可 |
| 升级后代理仍按旧版流程跑或找不到新参数 | 项目目录（如 `.agents/skills/`）下留有早期旧版同名技能副本遮蔽全局新版 | 删除或覆盖项目级旧副本，保留单一版本目录，或以 `--scan-legacy` 排查 |
| `Springer Meta search` 报错 `403` | 自定义检索词中手动写入了基础版不支持的 `year:` 语法 | 改用脚本内置的 `datefrom` 与 `dateto` 日期区间语法 |
| `fetch-full` 遇到 Wiley 闭源文章报 `forbidden_403` 并熔断 | 本机当前位于校外非机构 IP 网段，或仅在浏览器登录了 CARSI | 改用校内校园网或开启接管全局流量的学校 VPN 后重跑 `fetch-full`，已下好文章零重复下载 |
| `check-env` 中某项秘钥仍显示 `false` | `.env` 变量名拼写不一致、保存成了 `.env.txt` 或在未放开的沙箱内运行 | 核对家目录真实文件名与变量拼写，并确保 `BypassSandbox: true` 运行 `check-env` |
