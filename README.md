# composites-literature-search

面向复合材料力学与材料计算领域的科研文献检索技能，支持按期刊名录与正式出版年建立完整底表、核查数据库覆盖并导出可追溯来源的中文综述与纳入清单。

在保留纯公开库模式（`Crossref + OpenAlex`）的基础上，本技能现已支持 **五大免费科研 API 四级分流检索 + 用户自主指定共享缓存 + 年份分级保鲜 + 旧版升级平滑迁移**，全部脚本仅依赖 Python 3.7+ 标准库。

## 核心能力与新增特性（v3.3.0）

- **多出版商四级检索漏斗**：
  - **第一级（整刊底表普查）**：通过 `Crossref` 与 `OpenAlex` 全量拉取目标期刊底表，不消耗有限额接口配额。
  - **第二级（服务端补充召回）**：同时支持 `Elsevier Scopus COMPLETE`（跨出版商）与 `Springer Meta v2`（Springer / *Nature* 专库，捕获最新网络首发）。
  - **第三级（日更优先批量补摘要）**：先用 24 小时重置的 `SPRINGER_META_API_KEY` 批量补齐 `10.1007/`、`10.1038/` 候选摘要，再用 7 天滚动池 `Scopus COMPLETE`（18 DOI/批）补齐各出版商第三方摘要，最后回退单篇 `ScienceDirect META_ABS`。
  - **第四级（按前缀精准取全文）**：通过 `fetch-full --dois-file SHORTLIST.txt` 按 DOI 前缀自动路由——`10.1016/` 直取 `ScienceDirect FULL` XML、Springer/*Nature* 开放获取条目直取原生 `JATS` XML、`10.1002/` 与 `10.1111/` 等 Wiley 机构订阅条目自动流式下载原版 PDF（带瞬时断流 3 次重试、10 分钟滑窗守卫与校外 `403` 自动熔断），随后通过 `digest` 统一离线拆解正文片段。
- **双向出版后撤稿与勘误核验（v3.3.0）**：第一/二级采集新增 `is_retracted` 与 Crossref `update-to`/`updated-by`/`relation` 字段追踪（兼容旧版一级缓存哈希，7 天刷新若发现新增撤稿标记立即覆写旧缓存标题与状态）；第四级 `digest` 自动并发对短名单执行免配额双向校验（Crossref 单篇端点 + `filter=updates:<DOI>` 反向勘误/撤稿查询 + OpenAlex `is_retracted` 单篇免费查询），亦可独立调用 `elsevier.py check-updates` 并将结果写回候选表与中文报告警示栏。
- **用户指定非云同步缓存与年份分级保鲜**：首次使用时由用户自主决定采用跨项目全局共享缓存目录或沿用按项目分开缓存（持久化至 `~/.composites-literature-search.json`）；历史封卷年（`年份 <= 当年 - 2`）抓全后永久复用，`当年 - 1` 保鲜 30 天，`当年` 与关键词检索页保鲜 7 天。
- **旧版无感升级检测与合并工具**：提供 `elsevier.py migrate-cache` 一键合并此前遗留在各项目目录的 `.literature-cache`，支持检测云盘同步目录与工作区旧版遮蔽副本；若用户希望继续沿用分开缓存策略，可通过 `--dismiss-legacy-check` 关闭后续提示。

## 目录结构

```text
composites-literature-search/
├── SKILL.md                          # 技能主说明、首次引导规则、凭据铁律与工作流
├── README.md                         # 仓库说明、五接口配置概览与旧版升级指引
├── LICENSE.search4paper              # 上游项目 MIT 许可协议
├── references/
│   ├── journals.json                 # 默认 17 本复合材料力学期刊名录
│   ├── shear-lag.json                # 剪滞专题检索配置示例
│   ├── review-export.md              # 证据复核与结果导出规范
│   └── elsevier-api-setup.md         # 五大免费科研 API 申请、缓存选址与排错详版教程
└── scripts/
    ├── plan.py                       # 生成检索方案 JSON（仅依赖 Python 3.7+ 标准库）
    ├── search.py                     # 多源漏斗采集、年份分级缓存与批量摘要补齐
    ├── elsevier.py                   # 多出版商网关、缓存选址/迁移、配额守卫、全文拉取、拆解与防泄露校验
    ├── publishers.py                 # Springer Nature Meta/OpenAccess 与 Wiley TDM 客户端模块
    └── export_review.py              # 生成复核表、覆盖统计与最终中文清单/报告（带防泄露门禁）
```

## 快速配置：五大免费科研 API 申请概览

您无需付费或联系图书馆管理员，即可按各自需要自助申领以下免费接口秘钥并写入本机家目录 `.env`（详细图文步骤、隐藏输入脚本与排错见 [references/elsevier-api-setup.md](references/elsevier-api-setup.md)）：

1. **Elsevier（`ELSEVIER_API_KEY`）**：在校园网或学校全局 VPN 下访问 <https://dev.elsevier.com/> 创建学术 TDM 密钥（周配额制：Scopus 20,000 次/周、ScienceDirect 10,000 次/周）。
2. **OpenAlex（`OPENALEX_API_KEY`）**：访问 <https://openalex.org/> 免费注册生成密钥（每日约 1.00 美元免费额度，单篇 DOI 直查免费）。
3. **Springer Nature（`SPRINGER_META_API_KEY` + `SPRINGER_OA_API_KEY`）**：访问 <https://dev.springernature.com/> 注册并在表单勾选 `Meta API` 与 `Open Access API`（两项每日各独立享有 500 次/天额度，仅使用基础版支持的 `datefrom`/`dateto` 日期检索）。
4. **Wiley TDM（`TDM_API_TOKEN`）**：备好个人 ORCID 访问 <https://onlinelibrary.wiley.com/library-info/resources/text-and-datamining> 登录后在线勾选非商业科研条款即时领取 UUID 令牌（无日总额上限；搭配校园网或全局 VPN 下载订阅期刊原版 PDF，注意浏览器仅登 CARSI 不对本地脚本出口生效）。

写入本机 `C:\Users\<你的用户名>\.env` 或 `~/.env`（等号两侧无空格、不加引号，切勿发给 AI 对话或提交至任何 Git 仓库）：

```dotenv
ELSEVIER_API_KEY=你的Elsevier_Key
OPENALEX_API_KEY=你的OpenAlex_Key
SPRINGER_META_API_KEY=你的Springer_Meta_Key
SPRINGER_OA_API_KEY=你的Springer_OA_Key
TDM_API_TOKEN=你的Wiley_UUID_Token
```

## 安装与从旧版升级

### 全新安装

1. 将本仓库目录放置于您的技能目录（例如 `~/.gemini/config/skills/composites-literature-search`）。
2. 运行环境与缓存向导检查（只返回布尔值与目录配置，绝不打印秘钥）：
   ```bash
   python -B scripts/elsevier.py check-env
   ```
3. 按需设定缓存路径（建议选择不在 `OneDrive`、`iCloud` 等网盘同步范围内的本地磁盘目录以跨项目共用底表；或选定按项目分开存放）：
   ```bash
   # 选项 A（推荐）：指定非云同步全局共享缓存路径
   python -B scripts/elsevier.py cache-config --mode global --path 你的全局共享缓存目录

   # 选项 B：按项目目录分开保存（每个课题目录独立建 .literature-cache）
   python -B scripts/elsevier.py cache-config --mode per-project --dismiss-legacy-check
   ```

### 旧版用户覆盖升级

1. 覆盖本地技能文件夹后（确认没有在项目目录 `.agents/skills/` 或 `.gemini/skills/` 下残存旧版同名副本造成优先级遮蔽），运行一次检查：
   ```bash
   python -B scripts/elsevier.py check-env --project-dir 你的课题工作区路径
   ```
2. 若检测到以前分散在多个课题下的旧 `.literature-cache` 目录，且你选择启用全局共享缓存，可用以下命令安全合并（先按哈希增量拷贝并校验完整性后再删除旧目录）：
   ```bash
   python -B scripts/elsevier.py migrate-cache --from 旧课题目录A/.literature-cache 旧课题目录B/.literature-cache --delete-source
   ```
3. 若你确需沿用既有分开缓存习惯，执行 `elsevier.py cache-config --mode per-project --dismiss-legacy-check` 后，后续每次启动不再反复提示。

## 使用方式与免弹窗设置

- **Antigravity 客户端**：将技能放好后直接用自然语言提问或输入 `/composites-literature-search` 选用。若需免除联网脚本的权限弹窗，可在 **Settings → Permissions → This Computer → Terminal commands** 添加限定于本技能 4 个主脚本的 `Allow` 正则规则（详见 [references/elsevier-api-setup.md](references/elsevier-api-setup.md) 第六节）。
- **核心脚本命令流**：
  ```bash
  python -B scripts/plan.py --profile shear-lag --sent-at 2026-12-03 --out DRAFT.json
  python -B scripts/search.py --plan PLAN.json --out RUN_DIR
  python -B scripts/elsevier.py fetch-full --dois-file SHORTLIST.txt --run-dir RUN_DIR
  python -B scripts/elsevier.py check-updates --dois-file SHORTLIST.txt --run-dir RUN_DIR --apply-to-run-dir
  python -B scripts/elsevier.py digest --dois-file SHORTLIST.txt --run-dir RUN_DIR --plan PLAN.json --out DIGEST.json
  python -B scripts/elsevier.py verify-no-leak --paths RUN_DIR 你的缓存目录
  ```

## 来源与许可

本技能的按期刊建立书目、保留数据快照与核验覆盖率的工作方式源自 [search4paper](https://github.com/maojianhuan/search4paper)，上游许可协议见本仓库内的 [LICENSE.search4paper](LICENSE.search4paper)（MIT 许可）。
