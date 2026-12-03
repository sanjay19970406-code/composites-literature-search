# 逐篇审读与导出

检索完成后，由代理在期刊官网、DOI 页面、摘要或可访问全文中逐篇核实候选。原始数据库排名、检索词命中和旧专题清单均不能代替审读结论。用户可以先查看待核实的阶段报告，再补证据并导出下一版。

## 操作顺序

以实际技能目录替换 SKILL，以本轮检索目录替换 RUN。路径含空格时按当前终端语法引用。命令使用 Python 3 标准库。

    python SKILL/scripts/export_review.py --run-dir RUN --init-reviews RUN/reviews_V01.json
    python SKILL/scripts/export_review.py --run-dir RUN --reviews RUN/reviews_V01.json --version V01

第一条命令生成含冻结计划摘要值及候选 ID 列表的审读文件。candidate_ids 便于安排逐篇审读。先填写 decisions，再执行第二条命令。若有独立网页补检，在第二条命令末尾增加 --discoveries RUN/discoveries_V01.jsonl。修订时另存 reviews_V02.json，导出时传 --version V02。小幅修改可传 V01.1。输出位于 RUN/exports/版本号。脚本拒绝覆写既有版本。

## 审读数据

保留初始文件的 plan_sha256。每篇候选的 decisions 数组项提供以下字段。record_id 可从 candidate_papers.jsonl 原样复制，或使用同一记录的规范 DOI。

| 字段 | 填写要求 |
| --- | --- |
| record_id、status、reason | 每一项必填。status 取纳入、待核实、跨年待核实、排除之一。reason 用中文记录与本轮纳入条件相对应的判据。 |
| official_year、year_source_url | 纳入必填。official_year 为确认范围内的整数，year_source_url 指向能核实正式卷期或归档出版年的页面。仅有 online first 的文章保留待核实。 |
| evidence_level、evidence_location、evidence_url | 纳入必填。给出支持专题应用的证据层级、具体位置（如摘要第 2 句、正文第 3.1 节、式号和页码）及读者可追溯的来源页面。付费全文可列 DOI 公开落地页与所核页码。 |
| material、method、application | 纳入必填。分别说明材料与结构、模型或方法及该专题实际用于分析的具体问题。 |
| finding、verification | 纳入必填。记录原文支持的发现与验证方式、适用条件或局限。证据只到摘要时可写摘要未说明验证方式，并在结论中保留该限定。研究结论无对应证据时保留待核实。 |
| verified_open_url | 可选。只填已经打开核实的合法开放版本链接。采集接口返回的链接线索仍保存在候选数据中。 |

将与专题直接相关的原始结论、实验观察或作者的模型预测区分清楚。正文、摘要或公开作者版本可提供证据，仅有题名或关键词时保留待核实。跨年归档及期刊归属存在冲突时记录冲突和下一步核对位置。已确认在范围外的论文可标排除，给出正式刊年和来源。书目信息缺失时保持留空。

synthesis 是可选数组。每项含 text（中文综合判断）和 record_ids（实际支撑判断的一篇或多篇纳入文献的 ID 数组）。允许空数组。摘要证据与全文证据强度分别说明，论述原文未验证的外推时标明推测。

## 独立补检数据

在审读文件的 coverage 数组中逐刊登记独立补查范围，即使实际发现为零也应登记。每项含 journal_id、method（如出版商卷期目录或引文追踪）、status（完成、部分完成或未完成）、detail（查了哪些卷期或引用路径、哪些内容仍欠缺）。实际开展的检查还要填写 checked_at 和 source_url。期刊没有对应条目时，报告明列缺少独立补查的覆盖记录。无法开展的补查写明具体障碍。

每行一个 JSON 对象，登记本轮确实查到的数据库遗漏或交叉发现。必填 record_id 或 doi、journal_id、title、query、discovery_url、found_at。journal_id 须在冻结计划的 journals 中。query 写实际执行的期刊站内检索式、检索词或引文追踪路径，discovery_url 写发现页面，found_at 写核对日期或时刻。可同时提供采集端同名书目字段。只有正式卷期、题名和独立来源可核实的条目才适合在下一步逐篇判定为纳入。使用既有清单作线索时，须重新查到并登记对应公开记录。已经出现在候选中的文献以 DOI 或相同记录 ID 合并，保留网页发现经过。

## 交付及复核

- 文献调研_版本号.md 包括范围、各类数量、带出处的研究发现、逐篇结果、期刊覆盖统计（新版采集含候选有摘要数与 Elsevier 调用复用概况）和未完成查询。当前出版年只覆盖本轮执行时已公开的记录。
- 对于启用了 Elsevier 接口的运行，优先通过 `elsevier.py digest` 离线生成的摘录核实 `evidence_location`、`method` 与 `verification`，并在 `year_source_url` 中明确依据正式卷号与 `coverDate` 或出版商页面确认正式刊年；无正式卷号的在线先行稿件继续标为待核实。
- 文献清单_版本号.csv 汇总全部纳入文献，筛选记录_版本号.csv 包括纳入、待核实、跨年待核实、排除及未审读项。未逐篇审读的候选在表中单独标识。默认零纳入只表示当前证据下没有纳入记录。
- review_decisions.json 保存当次审读输入。如有独立补检，supplemental_discoveries.jsonl 同时存档。input_sha256.json 对应冻结计划、候选文件和检索日志的内容摘要值。保留同一检索目录中的书目、查询状态、候选和原始检索缓存，以便追溯；导出阶段会自动核验导出产物不含任何 `.env` 敏感凭据。
- 返回报告、纳入清单和筛选记录的实际文件链接，概述有实质影响的跨年、摘要或接口缺口。PDF 有需要时才保存，默认交付来源链接和书目信息。
