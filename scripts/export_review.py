"""Export a source-traceable Chinese literature review using Python's standard library."""
import argparse
import csv
import hashlib
import html
import json
import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import elsevier  # noqa: E402


STATES = ('纳入', '待核实', '跨年待核实', '排除')
REQUIRED = ('material', 'method', 'application', 'finding', 'verification',
            'evidence_level', 'evidence_location', 'evidence_url', 'year_source_url')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def json_lines(path):
    with path.open(encoding='utf-8-sig') as stream:
        for number, line in enumerate(stream, 1):
            if line.strip():
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError('必须为对象')
                    yield row
                except ValueError as error:
                    raise ValueError('{} 第 {} 行 {}'.format(path.name, number, error))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def uid(value):
    return re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi:\s*|https?://openalex\.org/)',
                  '', str(value or '').strip(), flags=re.I).casefold()


def year(value):
    match = re.match(r'^(\d{4})(?:$|[-/])', str(value or '').strip())
    return int(match.group(1)) if match else None


def url(value):
    value = str(value or '').strip()
    parts = urlsplit(value)
    return value if parts.scheme in ('http', 'https') and parts.netloc and not re.search(r'[\s<>]', value) else ''


def display(value):
    if isinstance(value, (list, tuple)):
        return '；'.join(display(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return '' if value is None else str(value).strip()


def safe_md(value):
    single = ' '.join(display(value).split())
    return re.sub(r'([\\|\[\]*_])', r'\\\1', html.escape(single, quote=False)).replace(chr(96), '\\' + chr(96))


def link(label, address):
    return '[{}](<{}>)'.format(safe_md(label), address) if url(address) else safe_md(label)


def rows_for_review(candidates, discoveries, decisions, journal_ids, years):
    papers, aliases = {}, {}
    for kind, path in [('candidate', candidates), ('discovery', discoveries)]:
        if path is None:
            continue
        for raw in json_lines(path):
            aliases_here = {uid(raw.get(k)) for k in ('record_id', 'doi', 'openalex_id')} - {''}
            jid = raw.get('journal_id')
            if not aliases_here or jid not in journal_ids or not display(raw.get('title')):
                raise ValueError('候选或补检记录缺少有效标识、确认范围内的期刊 ID 或题名')
            if kind == 'discovery' and not (url(raw.get('discovery_url')) and display(raw.get('query')) and display(raw.get('found_at'))):
                raise ValueError('补检记录需要 discovery_url、query 与 found_at')
            known = {aliases[key] for key in aliases_here if key in aliases}
            if len(known) > 1:
                raise ValueError('文献标识互相冲突 {}'.format(sorted(aliases_here)))
            key = next(iter(known)) if known else uid(raw.get('doi') or raw.get('record_id') or raw.get('openalex_id'))
            if key not in papers:
                # Only carry bibliographic fields. Decisions always come from this run's review.
                papers[key] = {field: raw.get(field) for field in
                               ('doi', 'openalex_id', 'journal_id', 'journal', 'title', 'authors', 'volume',
                                'issue', 'pages_or_number', 'print_date', 'online_date', 'published_date',
                                'openalex_year', 'year_basis', 'abstract', 'abstract_source', 'paper_url',
                                'open_access_url', 'matches', 'is_retracted', 'update_status', 'post_pub_updates')}
                papers[key].update(
                    record_id=raw.get('record_id') or key,
                    channels=[],
                    discovery_events=[],
                    is_retracted=bool(papers[key].get('is_retracted')),
                    update_status=papers[key].get('update_status') or '',
                    post_pub_updates=list(papers[key].get('post_pub_updates') or []),
                )
            p = papers[key]
            if jid != p['journal_id']:
                raise ValueError('同一文献标识对应多个期刊 {}'.format(key))
            elsevier.merge_post_pub_record(p, raw)
            for field in ('doi', 'authors', 'volume', 'issue', 'pages_or_number', 'paper_url', 'open_access_url'):
                if not p.get(field) and raw.get(field):
                    p[field] = raw[field]
            channels = raw.get('channels') or []
            if not isinstance(channels, list):
                raise ValueError('channels 需要数组')
            for channel in channels + (['独立补检'] if kind == 'discovery' else []):
                if channel not in p['channels']:
                    p['channels'].append(channel)
            if kind == 'discovery':
                p['discovery_events'].append({k: raw[k] for k in ('discovery_url', 'query', 'found_at')})
            aliases.update({alias: key for alias in aliases_here})

    decided = set()
    for review in decisions:
        key = aliases.get(uid(review.get('record_id')))
        if not key or key in decided:
            raise ValueError('审读项缺少独立发现记录或重复 {}'.format(review.get('record_id')))
        decided.add(key)
        status = review.get('status')
        if status not in STATES or not display(review.get('reason')):
            raise ValueError('请为 {} 给出有效判级和判据'.format(key))
        if status == '纳入':
            missing = [field for field in REQUIRED if not isinstance(review.get(field), str) or not review[field].strip()]
            if missing or review.get('official_year') not in years:
                raise ValueError('纳入 {} 需要范围内的正式刊年和完整证据 {}'.format(key, missing))
            if not all(url(review.get(field)) for field in ('evidence_url', 'year_source_url')):
                raise ValueError('纳入 {} 需要有效证据与刊年来源网址'.format(key))
        if review.get('verified_open_url') and not url(review['verified_open_url']):
            raise ValueError('开放版本网址有误 {}'.format(key))
        papers[key].update({field: review.get(field) for field in
                            REQUIRED + ('status', 'reason', 'official_year', 'verified_open_url')})
        papers[key]['reviewed'] = True
    for key, p in papers.items():
        if key not in decided:
            date_years = {year(p.get(field)) for field in ('print_date', 'online_date', 'published_date', 'openalex_year')} - {None}
            cross = bool(date_years - years and date_years & years) or p.get('year_basis') == 'other-print-year'
            p.update(status='跨年待核实' if cross else '待核实', reason='尚无本轮逐篇审读记录。', reviewed=False)
    return papers, aliases


COLS = [('record_id', '记录标识'), ('status', '筛选判定'), ('reviewed', '已逐篇审读'), ('reason', '判据'),
        ('title', '原题名'), ('authors', '作者'), ('journal', '期刊全称'), ('journal_id', '期刊标识'),
        ('official_year', '核实正式刊年'), ('year_source_url', '刊年来源'), ('volume', '卷'), ('issue', '期'),
        ('pages_or_number', '页码或文章号'), ('print_date', '卷期日期'), ('online_date', '在线日期'),
        ('published_date', '登记出版日期'), ('openalex_year', 'OpenAlex年份'), ('year_basis', '采集年份依据'),
        ('doi', 'DOI'), ('paper_url', '论文链接'), ('verified_open_url', '已核实开放版本'),
        ('material', '材料与结构'), ('method', '模型或方法'), ('application', '专题在文中的用途'),
        ('finding', '与专题相关的结论'), ('verification', '验证情况与适用条件'), ('evidence_level', '证据层级'),
        ('evidence_location', '证据位置'), ('evidence_url', '证据来源'), ('channels', '发现渠道'),
        ('matches', '命中字段和用词'), ('discovery_events', '独立补检记录'),
        ('update_status', '出版后状态'), ('post_pub_updates', '撤稿或勘误关联')]


def write_table(path, rows):
    with path.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        writer.writerow([label for key, label in COLS])
        for row in rows:
            values = [display(row.get(key)) for key, label in COLS]
            values[2] = '是' if row['reviewed'] else '否'
            writer.writerow(["'" + v if v.startswith(('=', '+', '-', '@')) else v for v in values])


def report(plan, manifest, papers, aliases, synthesis, coverage, version):
    rows = list(papers.values())
    totals = Counter(p['status'] for p in rows)
    lines = ['# {}文献调研'.format(safe_md(plan['topic'])), '',
             '检索年份为 {}。共获得 {} 篇去重候选，已逐篇审读 {} 篇。'.format(
                 '、'.join(map(str, plan['years'])), len(rows), sum(p['reviewed'] for p in rows)),
             '', '、'.join('{} {} 篇'.format(s, totals[s]) for s in STATES) + '。', '']
    if manifest.get('finished_at'):
        lines += ['本轮采集完成时间为 {}。执行方式为 {}。'.format(
            safe_md(manifest['finished_at']), safe_md(manifest.get('mode') or '未记录')), '']
    if synthesis:
        lines.extend(['## 研究发现', ''])
        for entry in synthesis:
            keys = [aliases.get(uid(k)) for k in entry['record_ids']]
            if not keys or not display(entry['text']) or any(k not in papers or papers[k]['status'] != '纳入' for k in keys):
                raise ValueError('综合结论必须逐条关联已纳入的文献')
            refs = [link(papers[k]['title'], papers[k]['evidence_url']) for k in dict.fromkeys(keys)]
            lines.extend([safe_md(entry['text']) + ' ' + '；'.join(refs), ''])
    for state in STATES[:3]:
        group = [p for p in rows if p['status'] == state]
        lines.extend(['## {}文献（{} 篇）'.format(state, len(group)), ''])
        for p in group:
            addr = p.get('paper_url') or ('https://doi.org/' + uid(p['doi']) if p.get('doi') else '')
            lines.append('- {}。{}'.format(link(p['title'], addr), safe_md(
                '，'.join(filter(None, (display(p.get('journal') or p['journal_id']), display(p.get('official_year'))))))))
            if state == '纳入':
                for fields in [(('material','材料与结构'), ('method','模型或方法')), (('application','专题用途'), ('finding','发现')),
                               (('verification','验证与适用条件'), ('evidence_level','证据层级'))]:
                    lines.append('  - ' + '。'.join(label + '为' + safe_md(p[k]) for k, label in fields) + '。')
                lines.append('  - {}。{}。'.format(link(p['evidence_location'], p['evidence_url']), link('正式刊年依据', p['year_source_url'])))
            else:
                lines.append('  - ' + safe_md(p['reason']))
            if p.get('is_retracted') or p.get('update_status'):
                notice_dois = '；'.join(
                    n.get('notice_doi') for n in (p.get('post_pub_updates') or [])
                    if isinstance(n, dict) and n.get('notice_doi')
                )
                lines.append('  - 出版后状态警示：{}（关联说明 DOI：{}）。'.format(
                    safe_md(p.get('update_status') or 'retracted'),
                    safe_md(notice_dois or '无'),
                ))
        if not group:
            lines.append('本轮此类文献为 0 篇。')
        lines.append('')
    stats = {s['journal_id']: s for s in manifest.get('journal_stats', [])}
    has_cand_abs = any('candidates_with_abstract' in s for s in stats.values())
    if has_cand_abs:
        lines.extend(['## 覆盖情况与待补查范围', '',
                      '| 期刊 | 采集记录 | 书目有摘要 | 数据库候选 | 候选有摘要 | 合并候选 | 已逐篇审读 | 纳入 |',
                      '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |'])
        cols_keys = ('records', 'with_abstract', 'candidates', 'candidates_with_abstract')
    else:
        lines.extend(['## 覆盖情况与待补查范围', '',
                      '| 期刊 | 采集记录 | 有摘要 | 数据库候选 | 合并候选 | 已逐篇审读 | 纳入 |',
                      '| --- | ---: | ---: | ---: | ---: | ---: | ---: |'])
        cols_keys = ('records', 'with_abstract', 'candidates')
    for jid in plan['journals']:
        stat = stats.get(jid, {})
        group = [p for p in rows if p['journal_id'] == jid]
        row_cells = '| {} | ' + ' | '.join('{}' for _ in cols_keys) + ' | {} | {} | {} |'
        lines.append(row_cells.format(
            safe_md(stat.get('journal') or jid), *(stat.get(k, '未知') for k in cols_keys),
            len(group), sum(p['reviewed'] for p in group), sum(p['status'] == '纳入' for p in group)))
    lines.append('')
    for s in stats.values():
        if isinstance(s.get('records'), int) and isinstance(s.get('with_abstract'), int) and s['records'] > s['with_abstract']:
            lines.append('- {} 有 {} 条采集记录缺摘要。'.format(safe_md(s.get('journal') or s['journal_id']), s['records'] - s['with_abstract']))
    queries = manifest.get('query_statuses', [])
    lines.append('- 采集端记录 {} 项查询，其中 {} 项标为完成。'.format(len(queries), sum(q.get('status') == 'complete' for q in queries)))
    eq = manifest.get('elsevier_quota') or {}
    if eq.get('enabled'):
        lines.append('- Elsevier 接口本轮实际调用 {} 次（Scopus 检索 {} 次、ScienceDirect 文章 {} 次），复用本地缓存 {} 次。'.format(
            eq.get('calls_used', 0), eq.get('scopus_calls', 0), eq.get('article_calls', 0), eq.get('cache_hits', 0)))
    for q in queries:
        if q.get('status') != 'complete':
            fields = [display(q.get(k)) for k in ('journal_id','source','years','status','error')]
            lines.append('- ' + ' · '.join(safe_md(x) for x in fields if x) +
                         '。取回 {}，预计 {}。'.format(q.get('count', '未知'), q.get('expected') if q.get('expected') is not None else '未知'))
    for jid in plan['journals']:
        if not any(q.get('journal_id') == jid for q in queries):
            lines.append('- {} 缺少该刊的查询状态记录。'.format(safe_md(jid)))
    for warning in (manifest.get('warnings') or []):
        lines.append('- ' + safe_md(warning))
    for jid in plan['journals']:
        if jid not in stats:
            lines.append('- {} 缺少期刊覆盖统计。'.format(safe_md(jid)))
    checked = set()
    for item in coverage:
        jid = item['journal_id']
        if (jid not in plan['journals'] or not display(item.get('method')) or
                item.get('status') not in ('完成', '部分完成', '未完成') or not display(item.get('detail'))):
            raise ValueError('独立补查需列明期刊、检查方式、进度及范围或缺口')
        if item['status'] != '未完成' and not (url(item.get('source_url')) and display(item.get('checked_at'))):
            raise ValueError('独立补查需记录实际日期和来源')
        checked.add(jid)
        lines.append('- {} · {} · {}。{}。{}'.format(safe_md(jid), safe_md(item['method']),
                     safe_md(item['status']), safe_md(item['detail']), link(item.get('checked_at', ''), item.get('source_url'))))
    unchecked = [safe_md(j) for j in plan['journals'] if j not in checked]
    if unchecked:
        lines.append('- 以下期刊缺少独立补查的覆盖记录：' + '、'.join(unchecked) + '。')
    lines += ['', '检索接口与词表的覆盖、元数据缺失及尚待核实的记录均会影响召回。完整查询状态见检索目录内的 run_manifest.json。',
              '', '[纳入文献表](./文献清单_{}.csv) · [全部候选筛选记录](./筛选记录_{}.csv)'.format(version, version), '']
    return '\n'.join(lines)


def run(args):
    base = args.run_dir.resolve()
    plan_path = base / 'search_plan.json'
    if not plan_path.exists():
        plan_path = base / 'plan.json'
    plan = read_json(plan_path)
    if plan.get('confirmed') is not True or not plan.get('journals') or not plan.get('years') or not plan.get('topic'):
        raise ValueError('检索需有已确认的专题、期刊和年份')
    fingerprint = digest(plan_path)
    if args.init_reviews:
        candidates = base / 'candidate_papers.jsonl'
        queue = [r.get('record_id') or r.get('doi') for r in json_lines(candidates)]
        with args.init_reviews.open('x', encoding='utf-8') as stream:
            json.dump({'plan_sha256': fingerprint, 'candidate_ids': queue, 'decisions': [],
                       'synthesis': [], 'coverage': []}, stream, indent=2, ensure_ascii=False)
        return args.init_reviews
    if not re.fullmatch(r'V(?:0[1-9]|[1-9]\d+)(?:\.[1-9]\d*)?', args.version):
        raise ValueError('版本格式应为 V01、V02 或 V01.1')
    target = base / 'exports' / args.version
    if target.exists():
        raise ValueError('导出版本已存在，请选用下一个版本')
    reviews = read_json(args.reviews)
    if reviews.get('plan_sha256') != fingerprint:
        raise ValueError('审读文件与冻结计划不一致，请核实后使用本轮审读文件')
    manifest_path = base / 'run_manifest.json'
    manifest = read_json(manifest_path)
    if any(manifest.get(k) != plan[k] for k in ('topic', 'years', 'journals')):
        raise ValueError('采集记录与已确认的专题、年份或期刊不一致')
    if not all(isinstance(reviews.get(k, []), list) for k in ('decisions', 'synthesis', 'coverage')):
        raise ValueError('decisions、synthesis 与 coverage 需要数组')
    candidates = base / 'candidate_papers.jsonl'
    papers, aliases = rows_for_review(candidates, args.discoveries, reviews['decisions'], set(plan['journals']), set(plan['years']))
    names = {s['journal_id']: s.get('journal') for s in manifest.get('journal_stats', [])}
    for p in papers.values():
        if not p.get('journal'):
            p['journal'] = names.get(p['journal_id']) or p['journal_id']
    content = report(plan, manifest, papers, aliases, reviews.get('synthesis', []), reviews.get('coverage', []), args.version)
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(target.parent)) as tmp:
        stage = Path(tmp) / 'export'
        stage.mkdir()
        rows = list(papers.values())
        write_table(stage / ('筛选记录_' + args.version + '.csv'), rows)
        write_table(stage / ('文献清单_' + args.version + '.csv'), (p for p in rows if p['status'] == '纳入'))
        (stage / ('文献调研_' + args.version + '.md')).write_text(content, encoding='utf-8')
        shutil.copyfile(args.reviews, stage / 'review_decisions.json')
        if args.discoveries:
            shutil.copyfile(args.discoveries, stage / 'supplemental_discoveries.jsonl')
        inputs = {p.name: digest(p) for p in (plan_path, manifest_path, candidates)}
        (stage / 'input_sha256.json').write_text(json.dumps(inputs, indent=2, ensure_ascii=False), encoding='utf-8')
        leak_report = elsevier.verify_no_secret_leak(list(stage.iterdir()))
        if leak_report.get('leak_count', 0) > 0:
            raise ValueError('检测到敏感凭据残留，已阻断导出')
        stage.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description='从本轮文献检索与逐篇审读记录生成报告')
    parser.add_argument('--run-dir', required=True, type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--init-reviews', type=Path, metavar='FILE')
    group.add_argument('--reviews', type=Path, metavar='FILE')
    parser.add_argument('--discoveries', type=Path, metavar='JSONL')
    parser.add_argument('--version', default='V01')
    try:
        print(run(parser.parse_args()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(2, '无法导出：{}\n'.format(error))


if __name__ == '__main__':
    main()
