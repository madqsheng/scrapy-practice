"""已生成页面的「重刷」工具（不动正文内容，只更新外壳 / 课程介绍）。

用法（在 jikeshijian/ 目录下执行）：

    python refresh_pages.py                # 用当前模板重刷所有 HTML（换 CSS + 增强脚本）
    python refresh_pages.py --intro        # 重新抓取每门课的「课程介绍」并重写 课程介绍.html
    python refresh_pages.py --dry-run      # 只打印将要改哪些文件，不写盘

设计要点：
* 模板只在 pipelines._HTML_TEMPLATE 一处维护。改了模板后跑一次本脚本，
  历史生成的几百个页面就同步升级，不用重新爬取（正文/评论原样保留）。
* 替换是「外科手术式」的：只换 <style>...</style> 块 和 末尾那段增强
  <script>(function(){...})();</script> 块，其余字节不动。
"""

import json
import os
import re
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))

from jikeshijian.items import CourseItem            # noqa: E402
from jikeshijian.pipelines import (                 # noqa: E402
    _HTML_TEMPLATE, _render_course_body, _render_html, _safe_filename,
)

ROOT = Path(__file__).resolve().parent.parent
FILES_STORE = ROOT / 'resource' / 'jikeshijian'
INDEX_PATH = Path(__file__).resolve().parent / 'jikeshijian' / 'course_index.json'

# 从 settings.py 里读 cookie / UA，避免再维护一份副本
_SETTINGS = (Path(__file__).resolve().parent / 'jikeshijian' / 'settings.py').read_text(encoding='utf-8')
_COOKIE = re.search(r"MY_COOKIE = '(.*)'", _SETTINGS).group(1)
_UA = re.search(r"MY_USER_AGENT = '(.*)'", _SETTINGS).group(1)
_COOKIES = {c.split('=')[0]: c.split('=')[1] for c in _COOKIE.split('; ')}
_HEADERS = {
    'User-Agent': _UA,
    'Origin': 'https://time.geekbang.org',
    'Accept': 'application/json, text/plain, */*',
    'Content-Type': 'application/json',
}
COLUMN_INTRO_URL = 'https://time.geekbang.org/serv/v1/column/intro'


def _template_blocks():
    """从当前模板里切出 待替换的 CSS 块 / 增强脚本块。"""
    css = re.search(r'<style>.*?</style>', _HTML_TEMPLATE, re.S)
    js = re.search(r'<script>\s*\(function\(\)\{.*?\}\)\(\);\s*</script>', _HTML_TEMPLATE, re.S)
    if not css or not js:
        raise RuntimeError('模板里没找到 <style> 块或增强 <script> 块，检查 _HTML_TEMPLATE')
    return css.group(0), js.group(0)


def refresh_shell(dry_run=False):
    """用当前模板重刷所有已生成 HTML 的样式与增强脚本。"""
    css, js = _template_blocks()
    changed = skipped = 0
    for path in sorted(FILES_STORE.rglob('*.html')):
        src = path.read_text(encoding='utf-8')
        new = re.sub(r'<style>.*?</style>', lambda m: css, src, count=1, flags=re.S)
        new = re.sub(r'<script>\s*\(function\(\)\{.*?\}\)\(\);\s*</script>',
                     lambda m: js, new, count=1, flags=re.S)
        if new == src:
            skipped += 1
            continue
        changed += 1
        if not dry_run:
            path.write_text(new, encoding='utf-8')
    print(f'[重刷外壳] 已更新 {changed} 个文件，{skipped} 个无需改动'
          f'{"（dry-run，未写盘）" if dry_run else ""}')


def fetch_intro(cid, referer):
    """取某门课的 column/intro 详情；失败返回 {}。"""
    try:
        r = requests.post(COLUMN_INTRO_URL, headers=dict(_HEADERS, Referer=referer),
                          cookies=_COOKIES, data=json.dumps({'cid': int(cid)}), timeout=20)
        d = (r.json() or {}).get('data') or {}
        return d if isinstance(d, dict) else {}
    except Exception as exc:  # noqa: BLE001
        print(f'  请求失败 cid={cid}: {exc}')
        return {}


def refresh_intro(dry_run=False):
    """按课程目录名 -> 索引查 id -> 抓介绍 -> 重写中间产物 课程介绍.html。

    新布局下课程介绍.html 位于 <FILES_STORE>/.work/<课程名>/（爬虫运行期间存在，
    合成后会被清理）；若要让新介绍进入最终 HTML，改完后需重跑爬虫触发生成。
    """
    if not INDEX_PATH.exists():
        print(f'[课程介绍] 找不到索引 {INDEX_PATH}，先跑 scrapy crawl jk -a rebuild_index=1')
        return
    index = json.loads(INDEX_PATH.read_text(encoding='utf-8')).get('by_title', {})

    work_root = FILES_STORE / '.work'
    if not work_root.exists():
        print(f'[课程介绍] 找不到中间产物目录 {work_root}（先跑一次爬虫生成 .work/<课程名>/）')
        return
    ok = miss = 0
    for course_dir in sorted(p for p in work_root.iterdir() if p.is_dir()):
        name = course_dir.name
        cid = index.get(name)
        if not cid:
            print(f'  [跳过] {name}：索引里查不到 id')
            miss += 1
            continue
        referer = f'https://time.geekbang.org/column/intro/{cid}?tab=catalog'
        d = fetch_intro(cid, referer)
        item = CourseItem()
        item['course_id'] = cid
        item['course_name'] = d.get('column_title') or name
        item['course_subtitle'] = d.get('column_subtitle', '') or ''
        item['course_description'] = d.get('column_intro', '') or ''
        item['course_catalog_pic_url'] = ''
        item['course_poster'] = d.get('column_poster', '') or ''
        item['course_author_name'] = d.get('author_name', '') or ''
        item['course_author_intro'] = d.get('author_intro', '') or ''
        item['course_author_header'] = d.get('author_header', '') or ''
        item['course_article_count'] = d.get('article_count', 0) or 0

        body = _render_course_body(item)
        html = _render_html(item['course_name'], item['course_name'], body)
        target = course_dir / '课程介绍.html'
        if not dry_run:
            target.write_text(html, encoding='utf-8')
        n = len(item['course_description'])
        print(f'  {"[OK]" if n else "[空]"} {name}（cid={cid}，介绍 {n} 字，'
              f'讲师 {item["course_author_name"] or "-"}）')
        ok += 1 if n else 0
        miss += 0 if n else 1
        time.sleep(2)   # 与爬虫一致的温和节奏，避免触发限流
    print(f'[课程介绍] 成功 {ok} 门，空/失败 {miss} 门'
          f'{"（dry-run，未写盘）" if dry_run else ""}')


if __name__ == '__main__':
    args = set(sys.argv[1:])
    dry = '--dry-run' in args
    if '--intro' in args:
        refresh_intro(dry_run=dry)
    else:
        refresh_shell(dry_run=dry)
