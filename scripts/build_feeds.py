# -*- coding: utf-8 -*-
"""
build_feeds.py - 为 KOReader newsdownloader 生成静态 RSS

背景：人民网 rss/*.xml 已停更、半月谈官网无 RSS，所以这两个源没有可直接订阅的
      feed。本脚本直接抓网页并把正文写进 <description>，让 KOReader 用
      download_full_article=false 也能读到完整正文，不依赖它的网页正文提取。

数据源：
  人民日报  http://paper.people.com.cn/rmrb/pc/layout/index.html（当天版面）
  半月谈    http://www.banyuetan.org/byt/*/index.html（栏目页）

用法：python3 scripts/build_feeds.py --out feeds [--max-people 10] [--max-banyuetan 10]
依赖：仅 Python 标准库（GitHub Actions 的 ubuntu-latest 直接可跑）
"""
import argparse
import html
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

UA = 'Mozilla/5.0 (compatible; KOReaderFeedBuilder/1.0; +https://github.com/)'
TIMEOUT = 20
WORKERS = 8

RMRB_INDEX = 'http://paper.people.com.cn/rmrb/pc/layout/index.html'
BYT_SECTIONS = [
    ('今日谈', 'http://www.banyuetan.org/byt/jinritan/index.html'),
    ('半月谈评论', 'http://www.banyuetan.org/byt/banyuetanpinglun/index.html'),
    ('要闻', 'http://www.banyuetan.org/byt/yaowen/index.html'),
    ('时政讲解', 'http://www.banyuetan.org/byt/shizhengjiangjie/index.html'),
]

SKIP_TAGS = {'script', 'style', 'noscript', 'iframe', 'form', 'svg', 'button'}
BLOCK_TAGS = {'p', 'br', 'div', 'h1', 'h2', 'h3', 'h4', 'li', 'tr', 'section', 'article'}
SKIP_DIV = re.compile(
    r'listPage|detail-page|detail_author|detail_tit|share|bdshare|hot_|'
    r'detail_bottom|byt_|ad\b|copyright|go-top', re.I)
JUNK_TITLE = re.compile(
    r'责编|责任编辑|版式|广告|本版|PDF下载|刊头|更正|启事|订阅', re.I)


def fetch(url, retries=2):
    for i in range(retries + 1):
        try:
            req = Request(url, headers={'User-Agent': UA})
            with urlopen(req, timeout=TIMEOUT) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception as exc:
            if i == retries:
                print('  ! fetch failed: %s (%s)' % (url, exc), file=sys.stderr)
                return ''
    return ''


def clean_text(s):
    s = re.sub(r'<[^>]+>', '', s)
    s = html.unescape(s)
    return re.sub(r'\s+', ' ', s).strip()


def beijing_now():
    return datetime.now(timezone.utc) + timedelta(hours=8)


def date_from_url(url, fallback):
    """从文章 URL 里取日期，作为 pubDate。"""
    m = re.search(r'/detail/(\d{4})(\d{2})(\d{2})/', url)
    if not m:
        m = re.search(r'/(\d{4})(\d{2})/(\d{2})/', url)
    if m:
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return datetime(y, mo, d, 6, 0, tzinfo=timezone(timedelta(hours=8)))
        except ValueError:
            pass
    return fallback


class BodyExtractor(HTMLParser):
    """抽取指定 id 的 div 内的纯文本段落，过滤导航/分享/分页等噪音。"""

    def __init__(self, target_id):
        super().__init__(convert_charrefs=True)
        self.target_id = target_id
        self.active = False
        self.done = False
        self.depth = 0
        self.skip_divs = 0
        self.skip_tags = 0
        self.buf = []
        self.paras = []

    def _flush(self):
        t = re.sub(r'\s+', ' ', ''.join(self.buf)).strip()
        t = t.lstrip('\u3000')
        if len(t) > 1:
            self.paras.append(t)
        self.buf = []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        d = dict(attrs)
        if not self.active:
            if tag == 'div' and d.get('id') == self.target_id:
                self.active, self.depth = True, 1
            return
        if tag == 'div':
            self.depth += 1
            ident = (d.get('id') or '') + ' ' + (d.get('class') or '')
            if SKIP_DIV.search(ident):
                self.skip_divs += 1
                return
        if self.skip_divs or self.skip_tags:
            return
        if tag in SKIP_TAGS:
            self.skip_tags += 1
            return
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag):
        if self.done or not self.active:
            return
        if tag == 'div':
            if self.skip_divs:
                self.skip_divs -= 1
            else:
                self._flush()
            self.depth -= 1
            if self.depth == 0:
                self._flush()
                self.done = True
            return
        if tag in SKIP_TAGS and self.skip_tags:
            self.skip_tags -= 1
            return
        if self.skip_divs or self.skip_tags:
            return
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_data(self, data):
        if self.active and not self.done and not self.skip_divs and not self.skip_tags:
            self.buf.append(data)


def extract_paragraphs(page, target_id):
    ex = BodyExtractor(target_id)
    try:
        ex.feed(page)
        ex.close()
    except Exception:
        pass
    return ex.paras


def cdata(s):
    return '<![CDATA[' + s.replace(']]>', ']]]]><![CDATA[>') + ']]>'


def build_rss(title, link, description, items, self_base):
    now = format_datetime(datetime.now(timezone.utc))
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        '<channel>',
        '<title>' + cdata(title) + '</title>',
        '<link>' + escape(link) + '</link>',
        '<description>' + cdata(description) + '</description>',
        '<language>zh-CN</language>',
        '<lastBuildDate>' + now + '</lastBuildDate>',
    ]
    if self_base:
        out.append('<atom:link href="' + escape(self_base.rstrip('/') + '/' +
                                               ('people.xml' if '人民日报' in title
                                                else 'banyuetan.xml')) +
                   '" rel="self" type="application/rss+xml"/>')
    for it in items:
        out += [
            '<item>',
            '<title>' + cdata(it['title']) + '</title>',
            '<link>' + escape(it['url']) + '</link>',
            '<guid isPermaLink="true">' + escape(it['url']) + '</guid>',
            '<pubDate>' + format_datetime(it['date']) + '</pubDate>',
            '<category>' + cdata(it.get('section', '')) + '</category>',
            '<description>' + cdata(it['body']) + '</description>',
            '</item>',
        ]
    out += ['</channel>', '</rss>', '']
    return '\n'.join(out)


def dedup(entries):
    seen, out = set(), []
    for e in entries:
        if e['url'] in seen or not e['title'] or JUNK_TITLE.search(e['title']):
            continue
        seen.add(e['url'])
        out.append(e)
    return out


def limit_per_section(entries, per_section, total):
    """轮转取稿：每个版面/栏目先各取 1 篇，再取第 2 轮……直到凑满 total。
    篇数少时也能覆盖尽量多的版面/栏目，且单个版块不超过 per_section。"""
    buckets, order = {}, []
    for e in entries:
        s = e.get('section', '')
        if s not in buckets:
            buckets[s] = []
            order.append(s)
        buckets[s].append(e)
    out = []
    for i in range(max(per_section, 1)):
        for s in order:
            if i < len(buckets[s]):
                out.append(buckets[s][i])
                if len(out) >= total:
                    return out
    return out


def collect_people(fallback_date):
    idx = fetch(RMRB_INDEX)
    m = re.search(r'href="(\d{6}/\d{2})/node_01\.html"', idx)
    day = m.group(1) if m else fallback_date.strftime('%Y%m/%d')
    base = 'http://paper.people.com.cn/rmrb/pc/layout/%s/' % day
    nums = sorted(set(re.findall(r'node_(\d{2})\.html', idx))) or \
        ['%02d' % i for i in range(1, 13)]
    print('  people: day=%s, %d sections' % (day, len(nums)))
    entries = []
    for n in nums:
        node_url = base + 'node_%s.html' % n
        page = fetch(node_url)
        if not page:
            continue
        found = re.findall(
            r'<a[^>]+href="([^"]*content_\d+\.html)"[^>]*>(.*?)</a>', page, re.S)
        for href, text in found:
            url = urljoin(node_url, href)
            entries.append({
                'title': clean_text(text),
                'url': url,
                'date': date_from_url(url, fallback_date),
                'section': '%s版' % n,
            })
    return dedup(entries)


def collect_banyuetan(fallback_date):
    entries = []
    for name, url in BYT_SECTIONS:
        page = fetch(url)
        if not page:
            continue
        found = re.findall(
            r'<a[^>]+href="([^"]*/detail/\d{8}/[^"]+\.html)"[^>]*>(.*?)</a>',
            page, re.S)
        n = 0
        for href, text in found:
            u = urljoin(url, href)
            entries.append({
                'title': clean_text(text),
                'url': u,
                'date': date_from_url(u, fallback_date),
                'section': name,
            })
            n += 1
        print('  banyuetan: %s -> %d links' % (name, n))
    return dedup(entries)


def fill_bodies(entries, target_id):
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futures = {ex.submit(fetch, e['url']): e for e in entries}
        for f in as_completed(futures):
            e = futures[f]
            page = f.result()
            paras = extract_paragraphs(page, target_id) if page else []
            if paras:
                e['body'] = ''.join('<p>' + escape(p) + '</p>' for p in paras)
            else:
                e['body'] = '<p>正文抓取失败，请打开原文链接阅读：<a href="' + \
                            escape(e['url']) + '">' + escape(e['url']) + '</a></p>'
    return entries


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='feeds')
    ap.add_argument('--max-people', type=int, default=10)
    ap.add_argument('--max-banyuetan', type=int, default=10)
    ap.add_argument('--per-people', type=int, default=10,
                    help='人民日报每个版面最多取几篇')
    ap.add_argument('--per-banyuetan', type=int, default=10,
                    help='半月谈每个栏目最多取几篇')
    ap.add_argument('--base-url', default='',
                    help='feed 的公开 URL 前缀，例如 https://raw.githubusercontent.com/U/R/main/feeds')
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    bj = beijing_now()
    fallback = datetime(bj.year, bj.month, bj.day, 6, 0,
                        tzinfo=timezone(timedelta(hours=8)))

    print('[1/2] 人民日报')
    people = limit_per_section(collect_people(fallback),
                               args.per_people, args.max_people)
    print('  -> %d articles, fetching bodies' % len(people))
    fill_bodies(people, 'ozoom')

    print('[2/2] 半月谈')
    byt = limit_per_section(collect_banyuetan(fallback),
                            args.per_banyuetan, args.max_banyuetan)
    print('  -> %d articles, fetching bodies' % len(byt))
    fill_bodies(byt, 'detail_content')

    p_xml = build_rss(
        '人民日报', 'http://paper.people.com.cn/rmrb/',
        '《人民日报》当日各版文章（静态 RSS，正文已内置）', people, args.base_url)
    b_xml = build_rss(
        '半月谈', 'http://www.banyuetan.org/',
        '半月谈网 今日谈 / 评论 / 要闻 / 时政讲解（静态 RSS，正文已内置）',
        byt, args.base_url)

    for name, content in (('people.xml', p_xml), ('banyuetan.xml', b_xml)):
        path = os.path.join(args.out, name)
        with open(path, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(content)
        with_body = content.count('<item>')
        empty = content.count('正文抓取失败')
        print('  wrote %s (%d bytes, %d items, %d empty)' %
              (path, len(content.encode('utf-8')), with_body, empty))


if __name__ == '__main__':
    main()
