"""Prepare a literature search scope for a user to review (no network access)."""
import argparse
import json
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REF = Path(__file__).resolve().parent.parent / 'references'
CN = timezone(timedelta(hours=8))


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def normalized(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())


def valid_issn(value):
    if not re.fullmatch(r'\d{4}-\d{3}[\dX]', value):
        return False
    digits = [10 if ch == 'X' else int(ch) for ch in value if ch != '-']
    return sum(d * w for d, w in zip(digits, range(8, 0, -1))) % 11 == 0


def years_from(value, end):
    if value is None:
        return list(range(end - 3, end + 1))
    years = set()
    for item in value.split(','):
        match = re.fullmatch(r'(\d{4})(?:\s*[-–]\s*(\d{4}))?', item.strip())
        if not match:
            raise ValueError('年份格式示例：2023-2026 或 2023,2025')
        a = int(match.group(1))
        b = int(match.group(2) or a)
        if a < 1000 or b < a:
            raise ValueError('请核对年份范围')
        years.update(range(a, b + 1))
    return sorted(years)


def sent_date(value):
    if not value:
        return datetime.now(CN).date()
    if len(value) == 10:
        return date.fromisoformat(value)
    moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if moment.tzinfo is None:
        raise ValueError('含时间的发令日期请附时区，或直接给出上海本地日期')
    return moment.astimezone(CN).date()


def select_journals(pool, names):
    if names is None:
        return [v['id'] for v in pool]
    chosen = []
    for raw in names.split(','):
        key = normalized(raw)
        matches = [v for v in pool if key and key in {
            normalized(x) for x in [v['id'], v['title'], v['issn']] + v.get('aliases', [])
        }]
        if len(matches) != 1:
            raise ValueError('期刊名称未能唯一对应，需核实刊名或 ISSN：' + raw)
        if matches[0]['id'] not in chosen:
            chosen.append(matches[0]['id'])
    return chosen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--sent-at', help='指令的上海日期或含时区的 ISO 时间')
    parser.add_argument('--years', help='例如 2023-2026 或 2023,2025')
    parser.add_argument('--journals', help='逗号分隔的期刊代号或 ISSN')
    parser.add_argument('--profile', choices=['shear-lag'])
    parser.add_argument('--terms-file', type=Path, help='任意新专题的 JSON 词表和筛选条件')
    parser.add_argument('--topic')
    parser.add_argument('--extra-journals', type=Path, help='核实后的新增期刊 JSON 数组')
    args = parser.parse_args()
    try:
        day = sent_date(args.sent_at)
        journals = read(REF / 'journals.json')['journals']
        extra = read(args.extra_journals) if args.extra_journals else []
        if not isinstance(extra, list) or not all(isinstance(j, dict) and all(isinstance(j.get(k), str) and j[k].strip() for k in ('id', 'title', 'issn')) for j in extra):
            raise ValueError('每本新增期刊需要 id、title 和 issn')
        for j in extra:
            j['issn'] = j['issn'].strip().upper()
            if not valid_issn(j['issn']) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]*', j['id']):
                raise ValueError('请核对新增期刊的 ISSN 和代号：' + j['id'])
        pool = journals + extra
        if len({j['id'] for j in pool}) != len(pool) or len({j['issn'] for j in pool}) != len(pool):
            raise ValueError('期刊代号和 ISSN 必须唯一')
        topic_settings = read(REF / 'shear-lag.json') if args.profile else {}
        if args.profile and (args.topic or args.terms_file):
            raise ValueError('请单独选择剪滞预设，或通过 terms-file 提供本次专题的完整词表')
        if args.terms_file:
            topic_settings.update(read(args.terms_file))
        topic = (args.topic or topic_settings.get('topic') or '').strip()
        if not topic:
            raise ValueError('请提供专题或选择专题配置')
        scope = dict(topic=topic, confirmed=False, request_date=day.isoformat(),
                     years=years_from(args.years, day.year), journals=select_journals(pool, args.journals),
                     year_basis='出版社正式卷期或归档出版年', extra_journals=extra)
        for key in ('direct_terms', 'material_terms', 'expansion_terms'):
            words = topic_settings.get(key, [])
            if not isinstance(words, list) or any(not isinstance(x, str) or not x.strip() for x in words):
                raise ValueError('专题词表须为非空字符串列表：' + key)
            scope[key] = list(dict.fromkeys(words))
        for key in ('inclusion_rule', 'exclusion_rule'):
            scope[key] = topic_settings.get(key, '')
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open('x', encoding='utf-8') as dest:
            json.dump(scope, dest, ensure_ascii=False, indent=2)
            dest.write('\n')
        print('DRAFT {} | {} | {}'.format(args.out, ','.join(map(str, scope['years'])), ','.join(scope['journals'])))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(2, str(exc) + '\n')


if __name__ == '__main__':
    main()
