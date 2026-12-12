---
name: composites-literature-search
description: 按期刊与正式出版年检索复合材料力学文献，核查覆盖和原文证据并导出中文清单。适用于用户提出的理论、建模、表征、试验或损伤等专题，包括剪滞、断裂、界面和层合板力学。
---

# 复合材料力学文献检索

在 Antigravity 中可通过自然语言提出研究问题。在 App 或 CLI 可输入 `/composites-literature-search` 主动选用本技能。使用当前工作区可用的终端、浏览与文件工具，按用户授权读取来源并保存结果。

沿用按期刊建立书目、保留快照和核验覆盖的工作方式。项目来源与许可见 [search4paper](https://github.com/maojianhuan/search4paper) 和[上游 MIT 许可](LICENSE.search4paper)。

## 首次安装、缓存路径选定与升级核验

1. **安装或首次启动预检（不啰嗦、不重复打扰）**：
   - 开始检索前先以 `BypassSandbox: true` 调用 `python -B <SKILL_DIR>/scripts/elsevier.py check-env --project-dir <WORKSPACE_DIR>`（`<SKILL_DIR>` 与 `<WORKSPACE_DIR>` 须展开为实际绝对路径字面量，下同）。
   - 该命令根据用户家目录轻量配置 `~/.composites-literature-search.json` 判断状态：若当前版本已完成过首次配置且用户无待处理升级提醒，脚本会跳过全盘扫描（仅返回布尔状态与既定缓存目录）以加快启动。
2. **首次询问缓存存放目录（不替用户自作主张）**：
   - 当返回 `cache_configured: false` 时，先询问用户希望将文献缓存保存在何处：建议用户指定一个**不处于 OneDrive / iCloud / Dropbox / 坚果云等云同步目录内的本机共享路径**（脚本返回的 `suggested_cache_dir` 可作参考，用于跨项目永久复用历史底表与全文，避免云同步盘频繁读写海量小文件）；若用户更偏好按课题目录隔离保存（各项目 `.literature-cache`），也可按用户选择记录。
   - 若同时返回了 `upgrade_notices`（例如检测到旧版遗留在项目目录的分散 `.literature-cache`、缓存位于云盘目录下，或工作区存在旧版重复技能副本阻塞新版加载），应与缓存位置询问**合并成同一次简明提示**。
3. **落盘用户选择与关闭后续旧缓存检查**：
   - 用户选定全球共享路径后，运行 `python -B <SKILL_DIR>/scripts/elsevier.py cache-config --mode global --path <用户指定路径>`（`BypassSandbox: true`）；若用户同意把旧目录里抓好的底表合并入共享库，再运行 `python -B <SKILL_DIR>/scripts/elsevier.py migrate-cache --from <旧缓存目录> --delete-source`。
   - 若用户明确表示保留各项目分开缓存的既有策略且无需提醒合并，运行 `python -B <SKILL_DIR>/scripts/elsevier.py cache-config --mode per-project --dismiss-legacy-check`（`BypassSandbox: true`），此后启动不再检查旧版分散缓存。

## 编制方案并确认

1. 从当次指令提取研究问题、期刊、年份和材料或方法限定。通常只需用户提供专题。仅在歧义会改变纳入范围时再询问，例如用户是否只研究连续纤维。
2. 默认期刊为[复合材料力学期刊名录](references/journals.json)中的 17 本。向用户展示实际刊名或可辨识简称，询问是否采用该范围。用户点名的期刊优先，按简称、正式刊名或 ISSN 对应。增加期刊时核实正式刊名和 ISSN，放入当次方案。名录本身不代表某年某学科的分区结论。
3. 默认年份为**发出本次检索指令的当年及前三个自然年**，按上海当地日期确定当年。例如 2026 年发起时为 2023、2024、2025、2026。以出版社正式卷期或归档出版年为准，在线优先日期另列。向用户展示具体起止年份并询问是否采用。一个自然年尚未结束时，注明本次检索日期。
4. 按问题拟定中英文别名、拼写与连字符变体、材料词、方法或机理扩展词、容易混淆的用法和可观察的纳入证据。试验专题可用试样、试验方法、测量对象和指标组织词表。缩写常有多义，解释筛选条件。剪滞专题可采用[剪滞配置](references/shear-lag.json)，其他专题从本次问题编写同结构 JSON。新专题无需修改脚本。
5. **正式检索前只展示一次完整方案并请求确认。** 展示专题解释、具体年份和年界、实际期刊、主要检索词和组合、纳入与排除条件、数据来源与补查方法。把未指定的两项默认范围合并成一次询问。已指定的范围直接列入方案。收到用户同意后将本次方案的 `confirmed` 设为 `true`。若用户已明确要求按完整方案直接执行，展示后即可开始。调整年份、期刊或实质性纳入条件时，先更新方案并向用户确认。不要把未回复当作同意。

## 凭据安全、年份分级缓存与四级配额分流策略

1. **黑盒隔离与多出版商专用铁律**：
   - 支持的五类学术秘钥 `ELSEVIER_API_KEY`（及可选 `ELSEVIER_INST_TOKEN`）、`OPENALEX_API_KEY`、`TDM_API_TOKEN`、`SPRINGER_META_API_KEY`、`SPRINGER_OA_API_KEY`（及可选覆盖环境变量 `LITERATURE_CACHE_DIR`）仅由本地 Python 脚本在内存读取并使用，且严格绑定各自官方文献接口白名单（Elsevier `api.elsevier.com`、Springer Nature `api.springernature.com`、Wiley TDM `api.wiley.com` 及 `*.wiley.com` 预签名下载域，重定向离域时自动剥离鉴权头）。
   - **代理严禁读取 `~/.env`**，严禁执行 `cat`、`Get-Content`、`printenv` 或任何可能回显秘钥字符或长度的命令，严禁通过命令行明文参数传递秘钥，严禁将 `api_key` 参数写入缓存或查询日志。
   - 若用户尚未配置所需的免费 API 秘钥，先询问用户是继续无秘钥公开检索，还是参照[多出版商 API 与缓存配置教程](references/elsevier-api-setup.md)自行申领后隐藏写入 `~/.env`。
2. **年份分级保鲜机制（兼顾全面性与配额经济性）**：
   - 第一级单刊单年底表按出版年距今跨度动态分级保鲜：`年份 <= 当年 - 2` 的历史封卷年份在抓取状态为 `complete` 后**永久有效**（跨项目、隔月检索零重复请求）；`年份 == 当年 - 1` 过渡年有效期 30 天；`年份 >= 当年` 活跃年有效期 7 天；跨刊关键词索引查询有效期 7 天。单篇已编卷文献元数据、ScienceDirect 全文、Springer `JATS` 全文与已校验 `%PDF-` 头的 Wiley 原版 PDF 永久缓存复用。
3. **四级配额漏斗与双池断点确认机制**：
   - **第一级（整刊底表普查）**：仅调用无日限额的 Crossref 与高额度的 OpenAlex `filter=` 模式建立全刊逐年底表，不消耗 Springer、Scopus、ScienceDirect 或 Wiley 配额。
   - **第二级（服务端摘要检索）**：若检索清单包含 Springer 或 *Nature* 期刊且配置了 `SPRINGER_META_API_KEY`，先对该子集执行 Springer Meta v2 检索（补足最新网络首发文章时滞，默认单轮上限 `--springer-max-calls 150`、每日 500 次池保底 `--springer-reserve 50`）；同时以 `ELSEVIER_API_KEY` 执行跨刊 Scopus 检索（默认 `--scopus-view auto` 优先采用 `view=COMPLETE`）。
   - **第三级（日更优先、批量优先摘要补齐）**：先用 24 小时自动重置的 `SPRINGER_META_API_KEY` 按每批 18 个 DOI 补齐 `10.1007/`、`10.1038/`、`10.1186/` 候选缺失摘要与作者；再用 7 天滚动池的 Scopus `COMPLETE` 按每批 18 个 DOI 批量补齐其余出版商候选；最后仅对极少数尚未入库 Scopus 的 `10.1016/` 在印稿回退单篇 ScienceDirect `META_ABS`。
   - **第四级（入选文献按前缀精准拉全文）**：仅在摘要初筛缩窄出高相关候选后通过 `--dois-file` 定向调用 `elsevier.py fetch-full`，自动将 `10.1016/` 路由至 ScienceDirect `FULL` XML，将 Springer 或 *Nature* 开放获取 DOI 路由至 `SPRINGER_OA_API_KEY` 拉取原生 `JATS` XML（已知非 OA 闭源条目零请求直接列入待手动下载清单），将 `10.1002/`、`10.1111/` 等 Wiley DOI 路由至 `TDM_API_TOKEN` 流式保存原版 PDF（内置 6.5 秒节流间隔、10 分钟 55 次窗口守卫、最多 3 次瞬时网络异常退避重试，以及校外首篇闭源 `403` 自动熔断保护）。
   - **触发熔断暂停（退出码 `3` 且输出 `QUOTA_PAUSED` JSON）时必须立即停止**：向用户汇报本轮已调用次数、当日或本周剩余额度、重置时间以及预估待补次数，待用户确认后再续传或附带 `--allow-below-reserve` 续跑。
4. **终端沙箱分工与固定前缀调用规范**：
   - **沙箱模式显式分工**：标准沙箱无法读写家目录 `~/.env`、配置文件及外部共享缓存目录，且无外部网络权限。凡涉及读取 `~/.env`、读写全局共享缓存目录或请求外部文献接口的命令（`elsevier.py check-env`、`elsevier.py cache-config`、`elsevier.py migrate-cache`、`elsevier.py quota-status`、`elsevier.py estimate`、`elsevier.py check-updates`、`search.py`、`elsevier.py backfill-scopus`、`elsevier.py backfill-abstracts`、`elsevier.py fetch-meta`、`elsevier.py fetch-full`、`elsevier.py digest`、`elsevier.py verify-no-leak`），调用终端工具时应设置 `BypassSandbox: true`。纯工作区内文件生成与报告导出步骤（`plan.py`、`export_review.py`）保持在标准沙箱内（`BypassSandbox: false`）运行；完成导出后须以 `BypassSandbox: true` 运行一次 `elsevier.py verify-no-leak` 执行全部五类秘钥零泄露校验。
   - **固定字面量命令前缀**：记当前已加载 `SKILL.md` 所在的真实绝对目录为 `<SKILL_DIR>`，生成命令时必须直接展开为系统技能列表中的实际绝对路径字面量（Windows 下保留原生反斜杠分隔符，macOS/Linux 使用正斜杠，严禁保留 `<SKILL_DIR>` 占位符或改用相对路径）。每次终端调用只允许执行单条独立命令，严禁在命令前拼接 `cd`、`Set-Location` 或使用 `~`、`$HOME`、`$env:`、`$(...)` 等变量与子命令展开，确保命中客户端命令白名单匹配。所有脚本调用必须严格以以下四条固定字面量前缀之一开头，其余输入与输出路径全部通过 `--plan`、`--out`、`--cache`、`--run-dir`、`--dois-file`、`--paths` 等参数传入完整绝对路径：
     - `python -B <SKILL_DIR>/scripts/elsevier.py`
     - `python -B <SKILL_DIR>/scripts/search.py`
     - `python -B <SKILL_DIR>/scripts/plan.py`
     - `python -B <SKILL_DIR>/scripts/export_review.py`

## 建立书目与寻找候选

调用脚本时将 `<SKILL_DIR>` 和输出路径全部解析为完整绝对路径字面量。使用 Python 3.7 或更新版本，在当前研究项目或本次对话目录为每次检索建立独立文件夹。研究方案、书目快照、证据和报告写在研究目录内，底层多源 API 缓存写入用户确认过的缓存目录。脚本只使用 Python 标准库。

- 用 [plan.py](scripts/plan.py) 生成未确认的方案。例如 `python -B <SKILL_DIR>/scripts/plan.py --profile shear-lag --sent-at 2026-12-03 --out DRAFT.json`（`BypassSandbox: false`）。其他主题用 `--terms-file TERMS.json`，其中填写 `topic`、`direct_terms`、`material_terms`、`expansion_terms`、`inclusion_rule`、`exclusion_rule`。按需传入 `--years`、`--journals`、`--extra-journals`。将实际发令日期代入 `--sent-at`。
- 第一阶段采集与自动摘要补齐：确认后用 [search.py](scripts/search.py) 执行 `python -B <SKILL_DIR>/scripts/search.py --plan PLAN.json --out RUN_DIR`（`BypassSandbox: true`，自动读取用户已配置的全局共享或按项目缓存）。脚本先按年份分级 TTL 读取或抓取 Crossref 与 OpenAlex 书目（支持旧版一级缓存哈希兼容，并在各源中采集 `is_retracted` 与 `update-to`/`updated-by`/`relation` 字段，凡 7 天刷新发现撤稿或勘误信号即覆写旧缓存标题与状态），再按配置自动串联 Springer Meta v2 专刊检索与 Scopus `COMPLETE` 跨刊检索，并按 `Springer Meta -> Scopus COMPLETE -> ScienceDirect META_ABS` 顺序批量补齐候选摘要与正式卷期。对既有检索目录，也可执行 `python -B <SKILL_DIR>/scripts/elsevier.py backfill-abstracts --run-dir RUN_DIR`（兼容别名 `backfill-scopus`）原位补齐。
- 第二阶段多出版商按需取全文、双向撤稿复核与结构化拆解：对经过摘要初筛后的高相关入选及 `待核实` 条目，用 `python -B <SKILL_DIR>/scripts/elsevier.py fetch-full --dois-file SHORTLIST.txt --run-dir RUN_DIR`（`BypassSandbox: true`；传入 `--dois-file` 或 `--dois` 时严格仅拉取所列 DOI，仅借助 `--run-dir` 读取 `is_oa` 等元数据）按前缀自动分流拉取 ScienceDirect `FULL` XML、Springer OpenAccess `JATS` XML 与机构订阅的 Wiley `TDM` 全文 PDF；随后执行 `python -B <SKILL_DIR>/scripts/elsevier.py digest --dois-file SHORTLIST.txt --run-dir RUN_DIR --plan PLAN.json --out DIGEST.json`（`BypassSandbox: true`）汇总三类缓存的正文方法证据片段与本地 PDF 路径，并在汇总期间自动免费并发核验 Crossref 单篇端点、Crossref `filter=updates:<DOI>` 反向查询及 OpenAlex `is_retracted` 最新状态（亦可单独执行 `python -B <SKILL_DIR>/scripts/elsevier.py check-updates --dois-file SHORTLIST.txt --run-dir RUN_DIR --apply-to-run-dir` 写回候选表；出版商官网发布公告至索引同步通常有数日至数周滞后，且不分配新勘误 DOI 的静默原位微调仍需结合出版商主页人工核对）。
- 闭源非爱思唯尔与非 Wiley 条目的独立补查：对 `fetch-full` 返回清单中标记为 `manual_or_external_oa` 的闭源 Springer 或学会期刊文献，优先利用 OpenAlex 已识别的 `open_access_url`（如 `arXiv` 预印本）、出版商卷期页及引文线索做独立补查，或在校园网浏览器按需手动下载 PDF。新发现要保存真实查询或引文路径、发现页面和书目信息，按[证据复核与导出说明](references/review-export.md)并入候选。
- 网上先行与正式卷期跨年时按正式年份处理；已分配 `volume` 的条目可依据 `coverDate` 或 `printDate` 确认正式卷期年，无 `volume` 的在印稿件保留待核实。期刊目录、相邻年份或正文未覆盖的部分如实记录。

## 证据复核与交付

逐篇说明研究对象、采用的方法及其与问题的关系，并保存支持判断的短摘录或可复核的定位和来源链接。题名、索引词、引言提及或文末引用可作线索。判定为直接应用时需要摘要明确说明实际使用，或正文的方法、公式、图表、试验段等证据。遇到仅有摘要且不足以判断时保留待核实。文献类型随用户方案处理。

用 [export_review.py](scripts/export_review.py) 从本次候选生成复核表，填写判定、依据和正式年份，之后按[导出说明](references/review-export.md)生成对应版本（导出前自动执行全秘钥零泄露校验）。新增检索分目录，修订同一报告保留旧版。仅在用户要求保存 PDF 时，将所需且有权获取的文件保存到研究目录，记录来源；常规交付保留 DOI、出版商或开放全文链接。交付前可运行 `python -B <SKILL_DIR>/scripts/elsevier.py verify-no-leak --paths RUN_DIR <CACHE_DIR>`（`BypassSandbox: true`）确认输出与缓存目录零泄露。

在对话中返回已确认论文数、待核实数、代表文献及其入选依据、逐刊覆盖情况、各接口配额调用与剩余状态以及具体缺口，附本地结果链接。研究目录保留中文 Markdown 报告、纳入清单 CSV、所有候选和逐条判定、确认过的检索方案、查询与覆盖记录、数据快照或其可追溯位置。区分已核查后零篇与数据不足以判断的期刊。不得用旧报告的论文数替代本次结果。
