---
name: composites-literature-search
description: 按期刊与正式出版年检索复合材料力学文献，核查覆盖和原文证据并导出中文清单。适用于用户提出的理论、建模、表征、试验或损伤等专题，包括剪滞、断裂、界面和层合板力学。
---

# 复合材料力学文献检索

在 Antigravity 中可通过自然语言提出研究问题。在 App 或 CLI 可输入 `/composites-literature-search` 主动选用本技能。使用当前工作区可用的终端、浏览与文件工具，按用户授权读取来源并保存结果。

沿用按期刊建立书目、保留快照和核验覆盖的工作方式。项目来源与许可见 [search4paper](https://github.com/maojianhuan/search4paper) 和[上游 MIT 许可](LICENSE.search4paper)。

## 编制方案并确认

1. 从当次指令提取研究问题、期刊、年份和材料或方法限定。通常只需用户提供专题。仅在歧义会改变纳入范围时再询问，例如用户是否只研究连续纤维。
2. 默认期刊为[复合材料力学期刊名录](references/journals.json)中的 17 本。向用户展示实际刊名或可辨识简称，询问是否采用该范围。用户点名的期刊优先，按简称、正式刊名或 ISSN 对应。增加期刊时核实正式刊名和 ISSN，放入当次方案。名录本身不代表某年某学科的分区结论。
3. 默认年份为**发出本次检索指令的当年及前三个自然年**，按上海当地日期确定当年。例如 2026 年发起时为 2023、2024、2025、2026。以出版社正式卷期或归档出版年为准，在线优先日期另列。向用户展示具体起止年份并询问是否采用。一个自然年尚未结束时，注明本次检索日期。
4. 按问题拟定中英文别名、拼写与连字符变体、材料词、方法或机理扩展词、容易混淆的用法和可观察的纳入证据。试验专题可用试样、试验方法、测量对象和指标组织词表。缩写常有多义，解释筛选条件。剪滞专题可采用[剪滞配置](references/shear-lag.json)，其他专题从本次问题编写同结构 JSON。新专题无需修改脚本。
5. **正式检索前只展示一次完整方案并请求确认。** 展示专题解释、具体年份和年界、实际期刊、主要检索词和组合、纳入与排除条件、数据来源与补查方法。把未指定的两项默认范围合并成一次询问。已指定的范围直接列入方案。收到用户同意后将本次方案的 `confirmed` 设为 `true`。若用户已明确要求按完整方案直接执行，展示后即可开始。调整年份、期刊或实质性纳入条件时，先更新方案并向用户确认。不要把未回复当作同意。

## 凭据安全与 Elsevier 配额策略

1. **黑盒隔离与文献专用铁律**：
   - `ELSEVIER_API_KEY`（及可选 `ELSEVIER_INST_TOKEN`、`OPENALEX_API_KEY`）仅由本地 Python 脚本在内存读取并使用，且只允许访问 `https://api.elsevier.com/content/` 下的文献检索与文章获取接口。
   - **代理严禁读取 `~/.env`**，严禁执行 `cat`/`Get-Content`/`printenv` 或任何可能回显秘钥字符或长度的命令，严禁通过命令行明文参数传递秘钥。
   - 检查凭据是否就绪时只允许以 `BypassSandbox: true` 调用 `python -B <SKILL_DIR>/scripts/elsevier.py check-env`（`<SKILL_DIR>` 须替换为本技能实际绝对目录字面量，下同），脚本仅返回布尔值；若缺少秘钥，先询问用户是继续无密钥公开检索，还是由用户参照[Elsevier API 申请与本地配置教程](references/elsevier-api-setup.md)自行申请并隐藏写入 `~/.env`。
2. **四级配额漏斗与断点确认机制**：
   - 共享缓存默认保存在研究目录上级的 `.literature-cache/elsevier/`，已正式编卷的文献摘要与正文永久缓存复用（零重复扣费），在印稿（无卷号）、勘误标记与 Scopus 检索页采用 7 天有效期。
   - 默认每轮在线调用上限 `--elsevier-max-calls 600`、每周配额保底红线 `--elsevier-reserve 2000`、单条 Scopus 查询上限 `--scopus-max-results 200`。
   - **触发熔断暂停（退出码 `3` 且输出 `QUOTA_PAUSED` JSON）时必须立即停止**：向用户汇报本轮已调用次数、每周剩余额度、上海时区配额重置时间以及预估待补次数。单次上限暂停需待用户确认后再按相同命令（或增大 `--elsevier-max-calls`）续传；每周保底红线暂停则必须待用户明确同意动用保底额度后，方可附带 `--allow-below-reserve` 与调整后的 `--elsevier-reserve` 续跑。
3. **终端沙箱分工与固定前缀调用规范**：
   - **沙箱模式显式分工**：标准沙箱无法读取用户家目录 `~/.env` 且无外部网络权限（`elsevier.py` 在沙箱内捕获权限异常后会静默返回 `false`）。凡涉及读取 `~/.env` 或请求外部文献接口的命令（`elsevier.py check-env`、`search.py`、`elsevier.py fetch-meta`、`elsevier.py fetch-full`、`elsevier.py verify-no-leak`），调用终端工具时必须直接设置 `BypassSandbox: true`，不得先在沙箱内试跑。纯本地且无需读取秘钥的步骤（`plan.py`、`elsevier.py quota-status`、`elsevier.py estimate`、`elsevier.py digest`、`export_review.py`）保持在标准沙箱内（`BypassSandbox: false`）自动运行；完成导出后须以 `BypassSandbox: true` 运行一次 `elsevier.py verify-no-leak` 执行真实秘钥零泄露校验。
   - **固定字面量命令前缀**：记当前已加载 `SKILL.md` 所在的真实绝对目录为 `<SKILL_DIR>`，生成命令时必须直接展开为系统技能列表中的实际绝对路径字面量（Windows 下保留原生反斜杠分隔符，macOS/Linux 使用正斜杠，严禁保留 `<SKILL_DIR>` 占位符或改用相对路径）。每次终端调用只允许执行单条独立命令，严禁在命令前拼接 `cd ... ;`、`Set-Location` 或使用 `~`、`$HOME`、`$env:...`、`$(...)` 等变量与子命令展开，确保命中客户端命令白名单匹配。所有脚本调用必须严格以以下四条固定字面量前缀之一开头，其余输入与输出路径全部通过 `--plan`、`--out`、`--cache`、`--run-dir`、`--dois-file`、`--paths` 等参数传入完整绝对路径：
     - `python -B <SKILL_DIR>/scripts/elsevier.py`（Windows 下展开为 `<SKILL_DIR>\scripts\elsevier.py`，下同）
     - `python -B <SKILL_DIR>/scripts/search.py`
     - `python -B <SKILL_DIR>/scripts/plan.py`
     - `python -B <SKILL_DIR>/scripts/export_review.py`

## 建立书目与寻找候选

调用脚本时将 `<SKILL_DIR>` 和输出路径全部解析为完整绝对路径字面量。使用 Python 3.7 或更新版本，在当前研究项目或本次对话目录为每次检索建立独立文件夹。将方案、书目、证据、缓存和报告写在研究目录内。脚本只使用 Python 标准库。

- 用 [plan.py](scripts/plan.py) 生成未确认的方案。例如 `python -B <SKILL_DIR>/scripts/plan.py --profile shear-lag --sent-at 2026-12-03 --out DRAFT.json`（`BypassSandbox: false`）。其他主题用 `--terms-file TERMS.json`，其中填写 `topic`、`direct_terms`、`material_terms`、`expansion_terms`、`inclusion_rule`、`exclusion_rule`。按需传入 `--years`、`--journals`、`--extra-journals`。将实际发令日期代入 `--sent-at`，尤其在续办旧任务时。若项目不允许先落盘，可先在对话中展示方案。
- 第一阶段采集：确认后用 [search.py](scripts/search.py) 执行 `python -B <SKILL_DIR>/scripts/search.py --plan PLAN.json --out RUN_DIR`（`BypassSandbox: true`）。脚本逐刊获取 Crossref 与 OpenAlex 书目（若 `.env` 存在可选 `OPENALEX_API_KEY` 会自动静默使用），并在配置了 `ELSEVIER_API_KEY` 时自动串联第 1 级 Scopus 跨刊全字段检索（覆盖方案全部期刊查漏）与第 2 级 ScienceDirect `META_ABS` 候选定向补摘要及正式卷期校核（仅限 `10.1016/` 缺失摘要或待核实卷期文献），随后按 DOI 或来源标识去重并保留查询快照。
- 第二阶段按需取全文与离线拆解：对经过摘要初筛后的高相关 `10.1016/` 候选及 `待核实` 条目，再用 `python -B <SKILL_DIR>/scripts/elsevier.py fetch-full --cache CACHE_DIR --dois-file SHORTLIST.txt`（`BypassSandbox: true`）定向取回全文（切勿对全部底库或明显离题排除项批量拉全文），随后在沙箱内执行离线命令 `python -B <SKILL_DIR>/scripts/elsevier.py digest --cache CACHE_DIR --dois-file SHORTLIST.txt --plan PLAN.json --out DIGEST.txt`（`BypassSandbox: false`）提取方法段、参数与验证证据交由代理审读。
- 非 Elsevier 期刊及无摘要缺页条目的独立补查：利用出版商卷期目录、PubMed、开放存储库及引文线索做独立补查，优先回查正文方法、试验段或附录。新发现要保存本次真实查询或引文路径、发现页面和书目信息，按[证据复核与导出说明](references/review-export.md)并入候选。
- 网上先行与正式卷期跨年时按正式年份处理；ScienceDirect 若已分配 `volume` 则可依据 `coverDate` 确认正式卷期年，无 `volume` 的在印稿件保留待核实。期刊目录、相邻年份或正文未覆盖的部分如实记录。

## 证据复核与交付

逐篇说明研究对象、采用的方法及其与问题的关系，并保存支持判断的短摘录或可复核的定位和来源链接。题名、索引词、引言提及或文末引用可作线索。判定为直接应用时需要摘要明确说明实际使用，或正文的方法、公式、图表、试验段等证据。遇到仅有摘要且不足以判断时保留待核实。文献类型随用户方案处理。

用 [export_review.py](scripts/export_review.py) 从本次候选生成复核表，填写判定、依据和正式年份，之后按[导出说明](references/review-export.md)生成对应版本（导出前自动执行凭据零泄露校验）。新增检索分目录，修订同一报告保留旧版。仅在用户要求保存 PDF 时，将所需且有权获取的文件保存到研究目录，记录来源；常规交付保留 DOI、出版商或开放全文链接。交付前可运行 `python -B <SKILL_DIR>/scripts/elsevier.py verify-no-leak --paths RUN_DIR CACHE_DIR`（`BypassSandbox: true`）确认输出与缓存零泄露。

在对话中返回已确认论文数、待核实数、代表文献及其入选依据、逐刊覆盖情况、Elsevier 配额调用与剩余状态以及具体缺口，附本地结果链接。研究目录保留中文 Markdown 报告、纳入清单 CSV、所有候选和逐条判定、确认过的检索方案、查询与覆盖记录、数据快照或其可追溯位置。区分已核查后零篇与数据不足以判断的期刊。不得用旧报告的论文数替代本次结果。
