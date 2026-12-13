"""把旧数据「一讲一个 HTML」合并成「一门课一个 HTML」（兼容历史已爬数据）。

用法（在 jikeshijian/ 目录下）：
    python merge_course.py                    # 合并 resource/jikeshijian 下所有课程
    python merge_course.py --course "LangChain实战课"   # 只合并某一门
    python merge_course.py --dry-run          # 只打印将生成的文件，不写盘

产物：<课程名>/<课程名>.html —— 与新版爬虫一致的「左目录 + 右正文」阅读器。

说明：新版爬虫（ArticlePipeline）已经直接产出 <课程名>.html，不再逐讲落盘。
本脚本只在「合并旧的一讲一页数据」或「用当前模板重刷旧 HTML」时使用。
"""

import sys
from pathlib import Path

# 保证无论从哪个目录运行，都能 import 到本项目的 jikeshijian 包
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lxml import html as LH

# 复用 pipeline 的合并渲染器（模板只在一处维护）
from jikeshijian.pipelines import (
    _render_course_reader, _fix_comment_ids, _lecture_sort_key,
)

ROOT = Path(__file__).resolve().parent.parent
FILES_STORE = ROOT / 'resource' / 'jikeshijian'


def _outer(el):
    return LH.tostring(el, encoding='unicode').strip()


def _extract_lecture(html_text):
    """从单讲 HTML 里取出：标题 / 音频块 / 视频块 / 正文 / 评论区（都是完整片段）。"""
    doc = LH.fromstring(html_text)
    art = doc.cssselect('article.article')
    if not art:
        return None
    art = art[0]

    title_el = art.cssselect('h1.title')
    title = title_el[0].text_content().strip() if title_el else ''

    audio = art.cssselect('.audio')
    video = art.cssselect('.video')
    content = art.cssselect('.content')
    comments = art.cssselect('section.comments-section')

    return {
        'title': title,
        'audio': _outer(audio[0]) if audio else '',
        'video': _outer(video[0]) if video else '',
        'content': _outer(content[0]) if content else '',
        'comments': _fix_comment_ids(_outer(comments[0])) if comments else '',
    }


def _lecture_files(course_dir):
    """返回课程目录下要合并的讲 HTML（排除 课程介绍.html 和课程名.html）。"""
    files = []
    for f in course_dir.glob('*.html'):
        if f.name == '课程介绍.html' or f.name == f'{course_dir.name}.html':
            continue
        files.append(f)
    files.sort(key=lambda f: _lecture_sort_key(f.stem))
    return files


def merge_course(course_dir, dry_run=False):
    files = _lecture_files(course_dir)
    if not files:
        return 0

    lectures = []
    for f in files:
        parts = _extract_lecture(f.read_text(encoding='utf-8'))
        if parts and parts['content']:
            lectures.append((f.stem, parts))

    if not lectures:
        return 0

    course_name = course_dir.name
    html = _render_course_reader(course_name, [p for _, p in lectures])
    out = course_dir / f'{course_name}.html'

    if not dry_run:
        out.write_text(html, encoding='utf-8')
    return len(lectures)


def main():
    args = sys.argv[1:]
    dry = '--dry-run' in args
    only = None
    if '--course' in args:
        i = args.index('--course')
        only = args[i + 1] if i + 1 < len(args) else None

    targets = []
    if only:
        d = FILES_STORE / only
        if d.is_dir():
            targets.append(d)
        else:
            print(f'找不到课程目录：{d}')
            return
    else:
        targets = sorted(p for p in FILES_STORE.iterdir() if p.is_dir())

    total = 0
    for d in targets:
        n = merge_course(d, dry_run=dry)
        if n:
            print(f'  {"[OK]" if not dry else "[dry]"} {d.name}：合并 {n} 讲 -> {d.name}.html')
            total += 1
        else:
            print(f'  [跳过] {d.name}：没有可合并的讲')
    print(f'\n共处理 {total} 门课' + ('（dry-run，未写盘）' if dry else ''))


if __name__ == '__main__':
    main()
