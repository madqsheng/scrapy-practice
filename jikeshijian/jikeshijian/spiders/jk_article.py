import os
import re
import scrapy
import json
import time
import shutil
import asyncio
from pathlib import Path

from scrapy import signals

from jikeshijian.items import ArticleItem, CourseItem
# 复用 pipeline 的文件名安全化规则与目录常量，保证「跳过判断」与「落盘命名」完全一致，不会比错文件。
from jikeshijian.pipelines import _safe_filename, VIDEO_DIRNAME, WORK_DIRNAME, _finalize_course

# 离线课程索引（由第四种模式 `scrapy crawl jk -a rebuild_index=1` 重建，写入本文件同级
# course_index.json）。优先用它离线解析课名，不再依赖运行时接口；索引缺失时才回退到
# learn/product + product_list 运行时解析。
_INDEX_PATH = Path(__file__).resolve().parent.parent / 'course_index.json'

# 课程分类表（与 course_index.json 同目录、同结构，只把 id 换成分类）。
# 纯参考信息，爬虫任何流程都不读它——即使被删掉、写坏，也完全不影响抓取。
_MEDIA_PATH = Path(__file__).resolve().parent.parent / 'course_media.json'

# 课程名比对时忽略的字符：半角/全角/不换行空格等所有空白。
# 从网页复制课名常多出或漏掉空格（「MySQL 实战 45 讲」vs 索引「MySQL实战45讲」），
# 直接等值比较会静默跳过，所以索引匹配隔着一层「去空白」的兜底。
_WS_RE = re.compile(r'[\s\u3000\u00a0]+')

# product_list 里 type 代号 → 分类（只在 is_video / is_audio 都没给时兜底）
_MEDIA_BY_TYPE = {'p35': 'video', 'p29': 'audio'}


def _is_true(value):
    """把接口里可能出现的 true/1/"true" 统一判成布尔真。"""
    return value is True or value == 1 or str(value).strip().lower() == 'true'


def _classify_media(product):
    """按 product_list 返回的字段判断课程类型：video / audio / text。

    实测字段对应（67 门课逐一对过，无例外）：
      is_video=True  -> 视频课（type=c3, product_form=2, column_type=3）
      is_audio=True  -> 音频课（type=c1, product_form=1）
      type=p35       -> 视频（公开课）；type=p29 -> 音频（公开课）
      两者皆否、type=q/u27 -> 纯图文

    注意：这是「课程级」标记，仅供查看/预估；一门课里个别讲仍可能不同，
    真正的视频判断在抓取时按每讲的 video_id 做（见 parse_course）。
    """
    if _is_true(product.get('is_video')):
        return 'video'
    if _is_true(product.get('is_audio')):
        return 'audio'
    form = product.get('product_form')
    if form == 2:
        return 'video'
    if form == 1:
        return 'audio'
    return _MEDIA_BY_TYPE.get(str(product.get('type') or '').strip(), 'text')


def _course_html_path(file_dir, course_name, category=''):
    """课程「合成页」的路径：图文课 <FILES_STORE>/<分类>/<课程名>.html，
    视频课/未分类（category 为空）落在 <FILES_STORE>/<课程名>.html 根目录。

    文件名必须和 pipelines 落盘时一致（`_safe_filename`），否则课名里带
    : / ｜ 这类字符时会判断错位——明明有文件却以为没有，白爬一遍。
    """
    if not file_dir or not course_name:
        return ''
    base = os.path.join(file_dir, category) if category else file_dir
    return os.path.join(base, f'{_safe_filename(course_name)}.html')


def _course_already_done(file_dir, course_name, category=''):
    """该课程是否已完整落地：合成页存在且非空。

    判「非空」是防上一轮合成时 Ctrl-C 留下半截文件——只判存在的话，
    这个残file 会永久挡掉这门课，以后再也补不上。
    返回 (是否已存在, 路径)。
    """
    path = _course_html_path(file_dir, course_name, category)
    if path and os.path.exists(path) and os.path.getsize(path) > 0:
        return True, path
    return False, path


# settings.MY_COURSES 里视频课的特殊分类名：不分类、落根目录、排最后。
VIDEO_CATEGORY = '视频课'


def _flatten_my_courses(my_courses):
    """把 MY_COURSES（dict: 分类 -> 课程列表）展平成有序的 [(分类, 课程名), ...]。

    顺序规则：普通分类按书写顺序在前，视频课（特殊 key VIDEO_CATEGORY）无条件殿后。
    视频课的 category 记作空字符串 ''（表示不分类、落根目录），与「未分类」同义。
    兼容旧式平铺 list（此时所有课程 category 均为 ''）。
    """
    flat = []
    if isinstance(my_courses, dict):
        for cat, names in my_courses.items():
            cat = str(cat)
            if cat == VIDEO_CATEGORY:
                cat = ''
            for n in (names or []):
                flat.append((cat, str(n)))
    else:
        for n in (my_courses or []):
            flat.append(('', str(n)))
    return flat


class JkArticleSpider(scrapy.Spider):
    name = "jk"
    allowed_domains = ["time.geekbang.org", "aliyuncs.com"]
    start_urls = ["http://time.geekbang.org/"]

    # 我的课程：返回课程id
    product_url = "https://time.geekbang.org/serv/v3/learn/product"

    # 指定获取的课程，返回该课程的每一篇文章的id
    articles_url = "https://time.geekbang.org/serv/v1/column/articles"

    # 具体文章的内容，需要id
    article_url = "https://time.geekbang.org/serv/v1/article"

    # 文章评论区
    comment_url = "https://time.geekbang.org/serv/v4/comment/list"

    # 视频课鉴权：返回 play_auth（base64 JSON，内含 STS 临时凭证），用于换取阿里云 VOD 播放地址
    video_play_auth_url = "https://time.geekbang.org/serv/v3/source_auth/video_play_auth"

    # 全站课程目录（含 VIP 可访问但未单买的课程），用于按名解析课程 id
    product_list_url = "https://time.geekbang.org/serv/v4/pvip/product_list"

    # 课程介绍详情：POST {"cid": 课程id} -> data.column_intro / column_poster / author_*
    # （离线索引只有 课名->id，介绍必须按 cid 现取）
    column_intro_url = "https://time.geekbang.org/serv/v1/column/intro"

    def __init__(self, limit=None, courses=None, course_ids=None, force=None, rebuild_index=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._products = []  # 跨页累加「我的课程」，最后统一筛选

        # rebuild_index：第四种模式 —— 重建离线课程索引 course_index.json。
        #   触发：scrapy crawl jk -a rebuild_index=1
        #   复用 settings.MY_COOKIE（与爬虫同源）+ cookie 中间件 + 代理，无需独立脚本。
        self.rebuild_index = str(rebuild_index or '').strip() in ('1', 'true', 'True', 'yes')
        self.rebuild_delay = 3  # 重建模式每页之间的节流间隔（秒），防 452 限流

        # force：强制全量重爬开关（-a force=1）。默认 False（增量模式：本地已存的
        # 文章 html 自动跳过，只补缺失/新增）。设 True 时忽略本地已存、全部重新抓取。
        # 注意它同时绕过「课程级跳过」（根目录已有 <课程名>.html 就整门不爬）。
        self.force = str(force or '').strip() in ('1', 'true', 'True', 'yes')

        # 增量统计：本次新抓 / 跳过已存 的篇数，结束时汇总打印
        self._fetched_count = 0
        self._skipped_count = 0
        # 整门跳过的课程数（根目录已有 <课程>.html，本次一个请求都不发）
        self._skipped_courses = 0

        # 断点续爬（.resume.json）运行时状态，_init_progress() 里按模式初始化
        self._progress_path = ''      # 空 = 本模式不启用进度记录
        self._resume_active = False   # 本次是否为「上次中断后的重跑」
        self._resume_done = []        # 上次已完成的课程名
        self._resume_failed = {}      # 上次中断点的记录（course/reason/error/at）
        self._done_courses = []       # 本次已完成的课程（按完成顺序）
        self._plan = {}               # 课程名 -> 该课应有的 article_id 集合
        self._saved = {}              # 课程名 -> 已落盘的 article_id 集合
        self._bad_videos = {}         # 课程名 -> [失败的视频说明]
        self._finalized = set()       # 已即时合并成 <课程名>.html 的课程
        self._intro_saved = set()     # 课程介绍.html 已落盘的课程
        self._video_total = {}        # 课程名 -> 该课带 video_id 的讲数
        self._video_done = {}         # 课程名 -> 已回调结果的视频数
        self._current_course = ''     # 正在爬的课程（中断时写进记录）
        self._planned_names = []      # 本次名单（顺序）
        self._failed_info = {}        # 本次异常结束时的中断点
        self._last_error = ''         # 最后一条 spider 异常摘要
        self._started_at = time.strftime('%Y-%m-%d %H:%M:%S')

        # courses：命令行指定要爬的课程名（精确匹配 title）。
        #   支持两种写法：
        #     逗号分隔字符串  -a courses="A,B"
        #     JSON 数组字符串  -a courses='["A","B"]'（课程名本身含逗号时用）
        #   若命令行未传，则回退到 settings.py 里的 MY_COURSES。
        self.courses = self._parse_courses_arg(courses)

        # course_ids：命令行直接指定课程 id（绕过名称解析）。用于「VIP 可看但
        # product_list 目录翻不到」的课程。支持逗号分隔或 JSON 数组。
        # 也可在 settings.py 用 MY_COURSE_IDS 持久化。
        self.course_ids = self._parse_course_ids(course_ids)

        # limit：只爬「我的课程」列表里的前 N 门；不传则爬全部。
        if limit is not None:
            try:
                self.limit = int(limit)
            except (TypeError, ValueError):
                self.logger.warning("limit 参数无效（%r），将爬取全部课程", limit)
                self.limit = None
        else:
            self.limit = None

        # 一旦指定了 courses，limit 失效（指定优先于前 N）
        if self.courses:
            self.limit = None

    @staticmethod
    def _parse_courses_arg(courses):
        """把 -a courses=... 解析成课程名列表；未传返回 None。"""
        if courses is None:
            return None
        if isinstance(courses, (list, tuple)):
            return [str(c).strip() for c in courses if str(c).strip()]
        s = str(courses).strip()
        if not s:
            return None
        # 形如 ["A","B"] 的 JSON 数组：避免课程名含逗号被误切
        if s.startswith('['):
            try:
                import json as _json
                val = _json.loads(s)
                if isinstance(val, list):
                    return [str(c).strip() for c in val if str(c).strip()]
            except Exception:
                pass
        # 否则按逗号分隔
        return [p.strip() for p in s.split(',') if p.strip()]

    @staticmethod
    def _parse_course_ids(val):
        """把 -a course_ids=... 解析成 int 列表；未传返回 []。"""
        if val is None:
            return []
        if isinstance(val, (list, tuple)):
            out = []
            for x in val:
                try:
                    out.append(int(x))
                except (TypeError, ValueError):
                    pass
            return out
        s = str(val).strip()
        if not s:
            return []
        if s.startswith('['):
            try:
                import json as _json
                v = _json.loads(s)
                if isinstance(v, list):
                    out = []
                    for x in v:
                        try:
                            out.append(int(x))
                        except (TypeError, ValueError):
                            pass
                    return out
            except Exception:
                pass
        out = []
        for x in s.split(','):
            x = x.strip()
            if x.isdigit():
                out.append(int(x))
        return out

    async def start(self):
        # Scrapy 2.13+ 用 async def start() 取代旧的 start_requests()
        # 第四种模式：重建离线索引（优先于其它模式）
        if self.rebuild_index:
            yield self._start_rebuild_index()
            return
        # 断点续爬：载入/新建中断记录（仅裸跑 scrapy crawl jk 时启用）
        self._init_progress()
        if self.crawler:
            self.crawler.signals.connect(self._on_spider_error, signal=signals.spider_error)
        # 构造「我的课程」请求体。指定课程模式下去掉 type 过滤，否则非专栏课程
        # （p29/q/p35/c3 等）会被漏掉，导致按名匹配不到。
        # 离线课名解析放在 _resolve_courses（同步回调）里做，这里只负责拿到课程列表。
        product_data = dict(self.settings['MY_PRODUCT_DATA'])
        wanted = self._get_wanted()
        if wanted:
            # 指定课程模式：去掉 type 过滤，否则非专栏课程（p29/q/p35/c3 等）
            # 会被漏掉，导致按名匹配不到。
            product_data.pop('type', None)
        self._product_body = product_data
        yield scrapy.Request(
            url=self.product_url,  # 获取课程
            method='POST',
            headers={'Referer': 'https://time.geekbang.org/'},
            body=json.dumps(self._product_body),
            callback=self.parse_product
        )

    # 解析我的课程列表（支持跨页累加，最后按指定课程名 / limit 筛选）
    def parse_product(self, response):
        data = json.loads(response.text)
        payload = data.get('data') or {}
        self._products.extend(payload.get('products', []))

        page = payload.get('page', {}) or {}
        if page.get('more'):
            # 还有下一页：累加所有「我的课程」，确保指定课程哪怕在后面几页也能被找到
            step = self._product_body.get('size', 100) or 100
            self._product_body = dict(self._product_body)
            self._product_body['prev'] = self._product_body.get('prev', 0) + step
            yield scrapy.Request(
                url=self.product_url,
                method='POST',
                headers={'Referer': 'https://time.geekbang.org/'},
                body=json.dumps(self._product_body),
                callback=self.parse_product
            )
            return

        # —— 所有课程收集完毕，开始解析 ——
        yield from self._resolve_courses()

    # ===== 第四种模式：重建离线课程索引 course_index.json =====
    # 复用 scrapy 的 cookie 中间件（MY_COOKIE）+ 代理，无需独立脚本。
    # 分页法：product_type=0, pvip=0, with_articles=false, size=20, prev 页索引(0,1,2,...)
    #   —— 这是浏览器真实规律（prev 是页索引，不是数量偏移）。边存，带节流防限流。
    def _start_rebuild_index(self):
        self._idx_by_title = {}
        # 课程名 -> 分类（video/audio/text），与 _idx_by_title 同源、同步落盘
        self._idx_media = {}
        self._idx_prev = 0
        self._idx_consec_empty = 0
        self._idx_pages = 0
        self.logger.info(
            "【重建索引】模式启动：product_type=0, pvip=0, size=20, prev 页索引步进；"
            "目标写入 %s（另附分类表 %s）", _INDEX_PATH, _MEDIA_PATH.name
        )
        return self._make_rebuild_request(0)

    def _make_rebuild_request(self, prev):
        body = {
            "tag_ids": [], "product_form": 0, "product_type": 0, "pvip": 0,
            "prev": prev, "size": 20, "sort": 8, "with_articles": False,
        }
        return scrapy.Request(
            url=self.product_list_url,
            method='POST',
            headers={
                'Referer': 'https://time.geekbang.org/dashboard/course',
                'Origin': 'https://time.geekbang.org',
                'Accept': 'application/json',
            },
            body=json.dumps(body),
            callback=self.parse_rebuild_index,
            errback=self._rebuild_errback,
        )

    async def parse_rebuild_index(self, response):
        try:
            payload = (json.loads(response.text) or {}).get('data') or {}
        except Exception as e:
            self.logger.error("【重建索引】响应解析失败：%s", e)
            return
        products = payload.get('products', []) or []
        new = 0
        for p in products:
            tid = p.get('id')
            ttitle = p.get('title')
            if tid is None or not ttitle:
                continue
            key = str(ttitle).strip()
            if key not in self._idx_by_title:
                self._idx_by_title[key] = tid
                new += 1
            # 分类表：与 id 表同源，一次遍历顺手记下，不发额外请求
            self._idx_media[key] = _classify_media(p)
        self._idx_pages += 1
        more = (payload.get('page') or {}).get('more')
        self.logger.info(
            "【重建索引】prev=%d：本页 %d 门，新增 %d，累计 %d，more=%s",
            self._idx_prev, len(products), new, len(self._idx_by_title), more,
        )
        self._write_index()

        # 停止条件：服务器说没下一页 / 连续 3 页无新增 / 保险上限
        if new == 0:
            self._idx_consec_empty += 1
        else:
            self._idx_consec_empty = 0
        if more is False or self._idx_consec_empty >= 3 or self._idx_prev >= 60:
            self.logger.info(
                "【重建索引】停止翻页（more=%s, 连续空=%d, prev=%d）",
                more, self._idx_consec_empty, self._idx_prev,
            )
            return
        self._idx_prev += 1
        await asyncio.sleep(self.rebuild_delay)
        yield self._make_rebuild_request(self._idx_prev)

    def _rebuild_errback(self, failure):
        self.logger.error("【重建索引】请求失败，停止：%s", failure.value)
        self._write_index()

    def _write_index(self):
        # 空表绝不落盘：请求在首页就失败时 errback 会调到这里，若拿空表覆盖，
        # 会把原本完整的索引整个抹掉（实测过一次：限流导致 total 变 0）。
        # 宁可保留旧文件，也不写空——写空等于把索引删了。
        if not self._idx_by_title:
            self.logger.warning(
                "【重建索引】本次没拿到任何课程，跳过写盘，保留原有 %s 与 %s",
                _INDEX_PATH.name, _MEDIA_PATH.name,
            )
            return
        data = {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(self._idx_by_title),
            "by_title": self._idx_by_title,
        }
        with open(_INDEX_PATH, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        self._write_media()

    def _write_media(self):
        """写课程分类表 course_media.json。

        结构与 course_index.json 完全同构，只把 by_title 的值从「课程 id」换成
        「分类」：video / audio / text。与索引一起、每页落盘一次，所以中途中断
        也留得下已翻页的部分结果。爬虫任何流程都不读这个文件。
        """
        data = {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(self._idx_media),
            "by_title": self._idx_media,
        }
        with open(_MEDIA_PATH, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _get_wanted(self):
        """返回指定课程名列表；无指定则返回 None（表示走 全部/limit 模式）。

        优先级：-a courses  >  -a limit  >  settings.MY_COURSES  >  全部。
        即：命令行 courses 优先；其次若给了 limit 则按数量爬前 N 门；再次用
        配置文件 MY_COURSES；都没有才爬「我的课程」全部。这样即便 MY_COURSES
        非空，-a limit=N 仍能正常触发数量模式。
        """
        if self.courses:
            return self.courses
        if self.limit is not None:
            return None
        names = [n for _, n in _flatten_my_courses(self.settings.get('MY_COURSES', []) or [])]
        return names if names else None

    def _category_map(self):
        """课程名 -> 分类 的映射（去空白兜底，容忍「MySQL 实战 vs MySQL实战」差异）。

        视频课（特殊 key「视频课」）与兼容旧 list 时，category 均为空字符串 ''。
        """
        m = {}
        for cat, name in _flatten_my_courses(self.settings.get('MY_COURSES', []) or []):
            m.setdefault(_WS_RE.sub('', name), cat)
        return m

    def _is_specified_mode(self):
        """是否处于「指定课程」模式：传了课程名 或 直接指定了课程 id。"""
        return (self._get_wanted() is not None) or bool(self.course_ids)

    def _resolve_courses(self):
        """根据模式筛选课程并下发文章列表请求。"""
        wanted = self._get_wanted()
        if not wanted and not self.course_ids:
            # 全部 / limit 模式：直接发「我的课程」里收集到的课程
            products = self._products
            if self.limit is not None:
                products = products[:self.limit]
            yield from self._emit_resolved(products)
            return

        # 指定课程模式：优先用离线索引 course_index.json 离线解析（不发网络、名字匹配更稳）
        resolver = self._load_course_index()
        if resolver is not None:
            yield from self._resolve_offline(wanted, resolver)
            return

        # —— 离线索引缺失：回退到运行时解析（learn/product -> product_list） ——
        wanted_set = {str(w).strip() for w in wanted} if wanted else set()
        by_title = {str(p.get('title', '')).strip(): p for p in self._products}
        found = set(by_title.keys()) & wanted_set
        missing = wanted_set - found

        if not missing:
            yield from self._emit_resolved([by_title[t] for t in found])
            return

        # 指定课程中有名字没在「我的课程」匹配到：可能是 VIP 可看但未单买，
        # 回退到全站目录 product_list 继续按名匹配（VIP 能访问的课程大多在里面）。
        self.logger.info(
            "以下 %d 门未在「我的课程」匹配到，转从全站目录(product_list)解析（VIP 可访问课程）：%s",
            len(missing), "、".join(sorted(missing))
        )
        self._missing = missing
        self._catalog = {}
        self._catalog_prev = 0
        self._pl_pages = 0
        yield from self._fetch_product_list_page()

    @staticmethod
    def _load_course_index():
        """载入离线课程索引 course_index.json，返回 课程名 -> (id, 课程名) 解析表（课程名与 id 一一对应）。
        文件不存在或读取失败返回 None（调用方回退到运行时解析）。"""
        if not _INDEX_PATH.exists():
            return None
        try:
            with open(_INDEX_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("course_index.json 读取失败，回退运行时解析：%s", e)
            return None
        by_title = data.get('by_title') or {}
        resolver = {}
        for t, i in by_title.items():
            resolver[str(t).strip()] = (i, str(t).strip())
        return resolver

    def _resolve_offline(self, wanted, resolver):
        """用离线索引解析指定课程名，直接拿到 id 下发，不发任何查目录的网络请求。
        wanted 为 None 表示全部/limit 模式（不应走到这里）。"""
        # 去重但保持 settings.MY_COURSES 里的顺序（原来用 set，爬取顺序是随机的，
        # 看日志时不好对账）
        names = list(dict.fromkeys(str(w).strip() for w in wanted)) if wanted else []
        # 兜底表：去掉所有空白后再比一次，容忍「多/少空格」的写法差异
        by_norm = {}
        for t in resolver:
            by_norm.setdefault(_WS_RE.sub('', t), t)

        def _lookup(name):
            """返回 ((id, 标题), 是否靠去空白兜底命中)。"""
            if name in resolver:
                return resolver[name], False
            t = by_norm.get(_WS_RE.sub('', name))
            if t:
                return resolver[t], True
            return None, False

        resolved = []
        missing = []
        done_skipped = []
        file_dir = self.settings.get('FILES_STORE') or ''
        cat_map = self._category_map()
        # 课程级跳过只在「裸跑 scrapy crawl jk」时生效：名单必须来自 settings.MY_COURSES，
        # 且命令行没传 courses / course_ids。命令行显式点名的课视为「我就是要爬这门」，
        # 一律不跳过（追更新时最常用）。
        skip_done_courses = (not self.courses) and (not self.course_ids)
        self._planned_names = list(names)

        # —— 续跑：上次中断过，就把中断那门课的临时产物清掉，从它开始重爬 ——
        # 已完成的其他课由下面的「已有 <课程>.html」规则跳过，不重复请求。
        if self._resume_active and names:
            failed_course = (self._resume_failed or {}).get('course') or ''
            if failed_course:
                self._clean_partial_course(failed_course)
                if failed_course in names:
                    self.logger.info(
                        "【续跑】从上次中断的「%s」继续（名单里它之前的课按已完成跳过）",
                        failed_course)
                else:
                    self.logger.warning(
                        "【续跑】上次中断的「%s」已不在名单里，按名单顺序从头处理", failed_course)
        for name in names:
            hit, via_norm = _lookup(name)
            if hit:
                cid, title = hit
                cat = cat_map.get(_WS_RE.sub('', name), cat_map.get(_WS_RE.sub('', title), ''))
                if via_norm:
                    self.logger.info("课程「%s」忽略空格差异后匹配到索引标题「%s」", name, title)
                # —— 课程级跳过：根目录已有 <课程名>.html 就不爬这门 ——
                # 放在这里（拿到 id、还没下发任何请求之前），所以命中的课程
                # 连章节列表都不会去查，真正零请求。force=1 可绕过。
                done, done_path = _course_already_done(file_dir, title, cat)
                if done and skip_done_courses and not self.force:
                    done_skipped.append(f"{title}（{os.path.getsize(done_path) / 1048576:.1f}MB）")
                    continue
                if done and skip_done_courses and self.force:
                    self.logger.info("强制模式：虽已有 %s，仍按 force=1 重爬「%s」",
                                     os.path.basename(done_path), title)
                resolved.append({'id': cid, 'title': title, 'intro_html': '', 'column': {}, 'category': cat})
            else:
                missing.append(name)

        self._skipped_courses = len(done_skipped)
        if done_skipped:
            self.logger.info(
                "【整门跳过】%d 门已有合成页，本次不爬（一个请求都不发）：%s"
                "。要重爬请加 -a force=1，或删掉对应的 html",
                len(done_skipped), "、".join(done_skipped),
            )
        # 直接指定 id 的，追加（按 id 去重，避免 EXTRA 把同名不同写法映射成同一门重复爬）
        if self.course_ids:
            resolved_ids = {int(c['id']) for c in resolved}
            for cid in self.course_ids:
                if cid in resolved_ids:
                    continue
                resolved.append({'id': cid, 'title': str(cid), 'intro_html': '', 'column': {}, 'category': ''})
        seen = set()
        uniq = []
        for c in resolved:
            if c['id'] in seen:
                continue
            seen.add(c['id'])
            uniq.append(c)
        resolved = uniq

        for m in sorted(missing):
            self.logger.warning(
                "课程「%s」在离线索引(course_index.json)中未匹配到，已跳过。"
                "若确属 VIP 可看但未列目录的课程，请把课程页 id 加到 settings.MY_COURSE_IDS 或 -a course_ids", m
            )
        yield from self._emit_courses(resolved)

    def _emit_resolved(self, resolved_courses):
        """在按名解析出的课程基础上，追加「直接指定 id」的课程（MY_COURSE_IDS /
        -a course_ids），再统一下发。仅指定课程模式下才追加 id。"""
        # 运行时解析路径拿到的 product dict 没有「分类」，这里按标题反查补上；
        # 查不到（命令行点名的课不在 MY_COURSES 里）则 category 空，落根目录。
        cat_map = self._category_map()
        for c in resolved_courses:
            if isinstance(c, dict):
                c.setdefault('category',
                             cat_map.get(_WS_RE.sub('', str(c.get('title', ''))), ''))
        if self._is_specified_mode() and self.course_ids:
            id_title = {}
            for p in self._products:
                if p.get('id') is not None:
                    id_title[int(p['id'])] = p.get('title', str(p['id']))
            for p in getattr(self, '_catalog', {}).values():
                if p.get('id') is not None:
                    id_title.setdefault(int(p['id']), p.get('title', str(p['id'])))
            resolved_ids = {int(c['id']) for c in resolved_courses if c.get('id') is not None}
            extra = []
            for cid in self.course_ids:
                if cid in resolved_ids:
                    continue
                extra.append({'id': cid, 'title': id_title.get(cid, str(cid)),
                              'intro_html': '', 'column': {}})
            resolved_courses = resolved_courses + extra
        yield from self._emit_courses(resolved_courses)

    def _emit_courses(self, courses):
        # 让爬取顺序 = 名单顺序（settings.MY_COURSES 的书写顺序）。
        # 手段是调度优先级：第 1 门课的课程级请求 priority=0，第 2 门 -1，第 3 门 -2……
        # 而由课程页派生的正文/评论/播放凭证等请求默认 priority=0，永远高于后面课程的
        # 负数优先级。于是「当前这门课的全部讲」会先跑完，才轮到下一门。
        # 不改变任何请求的数量和间隔，只是重排顺序，因此不影响总耗时。
        for rank, course in enumerate(courses):
            prio = -rank
            # 课程介绍：独立请求按 cid 现取（离线索引里没有介绍内容）。
            # 与文章列表互不阻塞：介绍请求失败只影响「课程介绍.html」，正文照常抓。
            yield scrapy.Request(
                url=self.column_intro_url,
                method='POST',
                headers={'Referer': 'https://time.geekbang.org/column/intro/{}?tab=catalog'.format(
                    course['id'])},
                body=json.dumps({"cid": int(course['id'])}),
                callback=self.parse_course_intro,
                errback=self.parse_course_intro_err,
                priority=prio,
                meta={'course': course}
            )
            yield from self._emit_articles(course, priority=prio)

    def _emit_articles(self, course, priority=0):
        """下发某门课的「文章列表」请求。priority 由 _emit_courses 按课程顺序给定。"""
        self.settings['COURSE_DATA']['cid'] = str(course['id'])
        Referer = 'https://time.geekbang.org/column/intro/{}?tab=catalog'.format(
            course['id'])
        yield scrapy.Request(
            url=self.articles_url,  # 获取课程里的文章
            method='POST',
            headers={'Referer': Referer},
            body=json.dumps(self.settings['COURSE_DATA']),
            callback=self.parse_course,
            priority=priority,
            meta={
                'course_id': course['id'],
                'course_name': course['title'],
                'category': course.get('category', ''),
            }
        )

    # ------------------------------------------------------------------ #
    # 课程介绍：/serv/v1/column/intro  ->  CourseItem
    # ------------------------------------------------------------------ #
    def parse_course_intro(self, response):
        course = response.meta['course']
        try:
            d = (json.loads(response.text) or {}).get('data') or {}
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("课程介绍响应解析失败（%s）：%s", course.get('title'), exc)
            d = {}
        if not isinstance(d, dict):
            d = {}
        if not d.get('column_intro'):
            self.logger.warning(
                "课程「%s」(id=%s) 未取到 column_intro（可能已下架/无权访问），课程介绍页可能为空",
                course.get('title'), course.get('id'))
        yield self._make_course_item(course, d)

    def parse_course_intro_err(self, failure):
        """介绍请求失败：仍生成页面（内容为空），不影响正文抓取。"""
        course = failure.request.meta['course']
        self.logger.warning("课程介绍请求失败，仍生成空介绍页（%s）：%s",
                            course.get('title'), failure.value)
        yield self._make_course_item(course, {})

    @staticmethod
    def _make_course_item(course, d):
        """把「课程字典 + column/intro 详情」合成 CourseItem。

        d 为空（请求失败）时退回课程字典里自带的 intro_html / column，尽量不空。
        """
        item = CourseItem()
        item['course_id'] = course['id']
        item['course_name'] = d.get('column_title') or course.get('title', '')
        item['category'] = course.get('category', '') or ''
        item['course_subtitle'] = d.get('column_subtitle', '') or ''
        item['course_description'] = d.get('column_intro') or course.get('intro_html', '') or ''
        item['course_catalog_pic_url'] = (course.get('column') or {}).get('catalog_pic_url', '') or ''
        item['course_poster'] = d.get('column_poster', '') or ''
        item['course_author_name'] = d.get('author_name', '') or ''
        item['course_author_intro'] = d.get('author_intro', '') or ''
        item['course_author_header'] = d.get('author_header', '') or ''
        item['course_article_count'] = d.get('article_count', 0) or 0
        return item

    def _fetch_product_list_page(self):
        body = {
            "tag_ids": [], "product_type": 0, "product_form": 0, "pvip": 0,
            "prev": self._catalog_prev, "size": 20, "sort": 8, "with_articles": False
        }
        yield scrapy.Request(
            url=self.product_list_url,
            method='POST',
            headers={'Referer': 'https://time.geekbang.org/dashboard/course'},
            body=json.dumps(body),
            callback=self.parse_product_list,
            errback=self._pl_errback
        )

    def _pl_errback(self, failure):
        """product_list 某页请求失败时：停止翻页，用已收集数据发出已命中课程。"""
        self.logger.warning("product_list 请求失败，停止目录翻页并以已收集数据发出：%s", failure.value)
        by_title = {str(p.get('title', '')).strip(): p for p in self._products}
        by_title.update(getattr(self, '_catalog', {}))
        wanted_set = {str(w).strip() for w in self._get_wanted()}
        resolved = [by_title[t] for t in wanted_set if t in by_title]
        yield from self._emit_resolved(resolved)

    def parse_product_list(self, response):
        payload = (json.loads(response.text) or {}).get('data') or {}
        products = payload.get('products', []) or []
        for p in products:
            title = str(p.get('title', '')).strip()
            if title:
                self._catalog[title] = p

        # 已经在本页解析出来的，从 missing 中剔除
        resolved_now = set(self._catalog.keys()) & self._missing
        self._missing -= resolved_now

        page = payload.get('page', {}) or {}
        self._pl_pages = getattr(self, '_pl_pages', 0) + 1
        # 继续翻下一页的条件：仍有缺失 + 接口说还有 + 本页有数据 + 不超过 10 页
        # （该接口对单账号实际只吐 ~40 门就会 more:false，加页面数与空页保护防卡死）
        if self._missing and page.get('more') and products and self._pl_pages < 10:
            self._catalog_prev += len(products)
            yield from self._fetch_product_list_page()
            return

        # 目录翻完（或全部命中）：汇总 learn + catalog，发出命中的课程
        if self._missing:
            self.logger.warning(
                "以下课程在「我的课程」与全站目录(product_list)中均未匹配到（请检查名称是否完全一致；"
                "若确属 VIP 可看但目录翻不到的课程，可在 settings.MY_COURSE_IDS 直接填课程 id）：%s",
                "、".join(sorted(self._missing))
            )
        by_title = {str(p.get('title', '')).strip(): p for p in self._products}
        by_title.update(self._catalog)
        wanted_set = {str(w).strip() for w in self._get_wanted()}
        resolved = [by_title[t] for t in wanted_set if t in by_title]
        yield from self._emit_resolved(resolved)

    # 解析课程里的文章列表
    def parse_course(self, response):
        json_response = json.loads(response.text)
        articles = json_response['data']['list']
        file_dir = self.settings.get('FILES_STORE') or ''
        # 断点续爬：记下「正在爬哪门」和「这门该有多少讲」，用于判定整门完成 + 中断定位
        self._current_course = response.meta['course_name']
        # 该课应有的讲 + 视频数：即时合并要靠它判断「这门课是不是爬齐了」。
        # 与进度记录解耦（非裸跑模式也填），否则 -a courses 下就不会即时合并。
        self._plan[self._current_course] = {str(a['id']) for a in articles}
        n_video = sum(1 for a in articles if str(a.get('video_id') or '').strip())
        if n_video:
            self._video_total[self._current_course] = n_video
        self._write_progress()
        for article in articles:
            course_id = response.meta['course_id']
            course_name = response.meta['course_name']
            category = response.meta.get('category', '')
            article_id = article['id']
            article_title = article['article_title']
            # 视频课文章列表里带 video_id（文本/音频课为空）；用它判断该篇是否为视频。
            video_id = str(article.get('video_id') or '').strip()
            # 文章开头通栏大图 + 所属章节 id（列表接口已返回，零新增请求）
            article_cover = str(article.get('article_cover') or '').strip()
            chapter_id = str(article.get('chapter_id') or '').strip()

            # —— 增量/续爬：本地已存该讲 HTML 且未强制重爬，则跳过正文请求 ——
            # 命名规则与 pipeline 一致（_safe_filename），单讲中间产物位于
            # <FILES_STORE>/.work/<课程名>/<标题>.html。
            html_exists = False
            if not self.force and file_dir:
                existing = os.path.join(
                    file_dir,
                    WORK_DIRNAME,
                    _safe_filename(course_name),
                    _safe_filename(article_title) + '.html',
                )
                html_exists = os.path.exists(existing)
                if html_exists:
                    self._skipped_count += 1
                    self.logger.debug("已存在，跳过正文（增量）：%s/%s", course_name, article_title)
                    # 这讲本来就已落盘：一并记进进度，否则「整门课全部复用」的课
                    # 永远不会被判定为完成
                    self._on_lecture_saved(course_name, article_id)

            if not html_exists:
                self._fetched_count += 1
                self.settings['ARTICLE_DATA']['id'] = str(article_id)
                Referer = 'https://time.geekbang.org/column/article/{}'.format(
                    article_id)
                yield scrapy.Request(
                    url=self.article_url,  # 获取课程里的文章
                    method='POST',
                    headers={'Referer': Referer},
                    body=json.dumps(self.settings['ARTICLE_DATA']),  # 表单数据，以字典形式提供
                    callback=self.parse_article,
                    meta={
                        'course_id': course_id,
                        'course_name': course_name,
                        'category': category,
                        'article_id': article_id,
                        'article_title': article_title,
                        'video_id': video_id,
                        'article_cover': article_cover,
                        'chapter_id': chapter_id,
                    }
                )
            elif video_id:
                # 正文已抓时仍要核对视频：mp4 可能缺失，也可能是旧版本抓的低清晰度版本。
                # 旧逻辑「mp4 存在就跳过」会让 960x540 的老文件永远升不到 1080p，
                # 所以这里一律走一遍 video_play_auth -> GetPlayInfo，由 pipeline 按
                # GetPlayInfo 里的最高清晰度判断「文件够清楚就跳过、不够就重下」。
                mp4_path = os.path.join(
                    file_dir, VIDEO_DIRNAME, _safe_filename(course_name),
                    _safe_filename(article_title) + '.mp4',
                )
                if os.path.exists(mp4_path):
                    self.logger.debug("视频已存在，校验清晰度：%s/%s", course_name, article_title)
                yield from self._schedule_video(video_id, article_id, course_name, article_title, category)

    def parse_article(self, response):
        meta = response.meta
        article = json.loads(response.text)['data']

        # 构建 item 草稿，正文先填好；评论区分「最新」和「精选」。
        # 接口 sort 的真实含义（实测）：sort=0=精选（点赞降序）、sort=1=最新（时间降序）。
        # 两次请求获取。采用链式 + errback 兜底，保证即使某个
        # 评论请求失败（如 451 限流），正文也一定会落盘，不会整篇丢失。
        item = ArticleItem()
        item['course_id'] = meta['course_id']
        item['course_name'] = meta['course_name']
        item['category'] = meta.get('category', '')
        # 断点续爬：把「正在处理哪门课」更新到最新，中断时才知道停在哪
        self._current_course = meta['course_name']
        item['article_id'] = meta['article_id']
        item['article_title'] = meta['article_title']
        item['article_content'] = article['article_content']
        # 封面图 / 章节：正文接口优先，列表接口兜底（两边都有，不新增请求）
        item['article_cover'] = (article.get('article_cover') or meta.get('article_cover') or '').strip()
        item['chapter_id'] = str(article.get('chapter_id') or meta.get('chapter_id') or '').strip()
        item['article_audio_url'] = article.get('audio_download_url') or ''
        # 音频元信息（讲述/大小/时长）：正文接口返回，列表接口也有；无需新增请求
        item['article_audio_dubber'] = (article.get('audio_dubber') or '').strip()
        item['article_audio_size'] = article.get('audio_size') or 0
        item['article_audio_time'] = (article.get('audio_time') or '').strip()
        item['article_video_id'] = meta.get('video_id') or ''
        # 视频字幕：接口的 subtitles 是 [{url, free_url, lang, name, type, format}]，
        # url 是可匿名下载的 .vtt（离线合成时嵌进 HTML，播放器里就能开关字幕）。
        subtitles = []
        for sub in (article.get('subtitles') or []):
            if not isinstance(sub, dict):
                continue
            url = (sub.get('url') or sub.get('free_url') or '').strip()
            if not url:
                continue
            subtitles.append({
                'url': url,
                'lang': (sub.get('lang') or '').strip(),
                'name': (sub.get('name') or '').strip(),
                'format': (sub.get('format') or 'vtt').strip().lower(),
            })
        item['article_subtitles'] = subtitles
        # 官网播放器默认是否开字幕（show_subtitle=1 时极客是默认显示的，跟着走）
        item['article_show_subtitle'] = bool(article.get('show_subtitle'))
        item['comments'] = None
        item['comments_essence'] = None

        Referer = 'https://time.geekbang.org/column/article/{}'.format(
            meta['article_id'])

        # 视频课文章：正文照常落盘，同时另起一条链路去取真实 mp4（video_play_auth -> GetPlayInfo -> 下载合并）。
        # 视频下载不阻塞正文，走独立 VideoItem，由 pipeline 完成。
        #
        # 例外：正文自己就嵌了可直接抓的 HLS（直播回放类课程常见，没有阿里私有加密）。
        # 那份比 Chrome 抓流更可靠——实测抓流有只拿到 44:00、而 HLS 是完整 1:28:30 的情况。
        # 这种情况直接让 pipeline 用正文那份当课程级视频，跳过浏览器抓流：
        # 既快，也不会同一段视频在 video/ 下存两份。
        body = article['article_content'] or ''
        if item['article_video_id']:
            if '.m3u8' in body and ('<video' in body or '<source' in body):
                item['video_from_content'] = True
                self.logger.info("正文含完整 HLS，改用正文视频，跳过 Chrome 抓流：%s/%s",
                                 meta['course_name'], meta['article_title'])
            else:
                yield from self._schedule_video(
                    item['article_video_id'], meta['article_id'],
                    meta['course_name'], meta['article_title'],
                    meta.get('category', ''),
                )

        # 先取「精选」（sort=0，点赞降序，官网默认展示），成功后再取「最新」（sort=1，时间降序）
        yield scrapy.Request(
            url=self.comment_url,
            method='POST',
            headers={'Referer': Referer},
            body=json.dumps({"aid": meta['article_id'], "prev": 0, "sort": 0}),
            callback=self.parse_comments,
            errback=self.parse_comments_err,
            meta={'item': item, 'sort': 0, 'referer': Referer}
        )

    # --------------------------------------------------------------------------- #
    # 视频课链路：video_play_auth -> GetPlayInfo -> VideoItem（下载合并在 pipeline）
    # --------------------------------------------------------------------------- #
    def _schedule_video(self, video_id, article_id, course_name, article_title, category=''):
        """发起 video_play_auth 请求（POST），成功后由 parse_video_play_auth 继续换取播放地址。"""
        Referer = 'https://time.geekbang.org/course/article/{}'.format(article_id)
        yield scrapy.Request(
            url=self.video_play_auth_url,
            method='POST',
            headers={'Referer': Referer},
            body=json.dumps({"source_type": 1, "aid": int(article_id), "video_id": video_id}),
            callback=self.parse_video_play_auth,
            meta={
                'course_name': course_name,
                'article_title': article_title,
                'article_id': article_id,
                'video_id': video_id,
                'category': category,
            }
        )

    def parse_video_play_auth(self, response):
        """video_play_auth(POST) 成功 -> 用 play_auth 拼出 GetPlayInfo 并直接取播放地址。

        关键：GetPlayInfo 用 requests 直接发，不走 Scrapy.Request。
        原因：Scrapy 会对已百分号编码的 URL 二次编码（%2B -> %252B），
        阿里云解码出乱码参数 -> 签名校验失败 -> 400。requests 会原样发送我们签名好的 URL。
        """
        meta = response.meta
        article_id = meta['article_id']
        try:
            data = json.loads(response.text)
        except Exception as exc:  # noqa: BLE001
            self.logger.error("video_play_auth 响应非 JSON（文章 %s）：%s", article_id, exc)
            return
        d = data.get('data')
        play_auth = d.get('play_auth') if isinstance(d, dict) else None
        if not play_auth:
            self.logger.error("video_play_auth 未返回 play_auth（文章 %s）", article_id)
            return

        from jikeshijian.vod_helper import parse_play_auth, build_get_play_info_url
        from jikeshijian.items import VideoItem
        import requests as _req

        try:
            pa = parse_play_auth(play_auth)
            url = build_get_play_info_url(pa, meta['video_id'])
        except Exception as exc:  # noqa: BLE001
            self.logger.error("解析 play_auth / 构造 GetPlayInfo 失败（文章 %s）：%s",
                              article_id, exc)
            return

        Referer = 'https://time.geekbang.org/course/article/{}'.format(article_id)
        try:
            r = _req.get(url, headers={'Referer': Referer}, timeout=30)
        except Exception as exc:  # noqa: BLE001
            self.logger.error("GetPlayInfo 请求异常（文章 %s，video_id=%s）：%s",
                              article_id, meta['video_id'], exc)
            return
        if r.status_code != 200:
            self.logger.error("GetPlayInfo 返回 %s（文章 %s）：%s",
                              r.status_code, article_id, r.text[:800])
            return
        try:
            j = r.json()
        except Exception as exc:  # noqa: BLE001
            self.logger.error("GetPlayInfo 响应非 JSON（文章 %s）：%s", article_id, exc)
            return

        # 阿里云 VOD 原样返回时无 data 层（顶层即 VideoBase/PlayInfoList/RequestId）；
        # 若未来 geekbang 套了包装则兼容 j['data']。
        root = j.get('data') or j
        m3u8_url = None
        play_list = (root.get('PlayInfoList') or {}).get('PlayInfo') or []
        for info in play_list:
            if str(info.get('Format', '')).lower() == 'm3u8' or \
               str(info.get('PlayURL', '')).endswith('.m3u8'):
                m3u8_url = info.get('PlayURL')
                break
        if not m3u8_url:
            m3u8_url = self._find_key(root, 'PlayURL')
        if not m3u8_url:
            self.logger.error("GetPlayInfo 未返回 m3u8 地址（文章 %s）", article_id)
            return
        plaintext = self._find_key(root, 'Plaintext')

        item = VideoItem()
        item['course_name'] = meta['course_name']
        item['category'] = meta.get('category', '')
        item['article_title'] = meta['article_title']
        item['video_id'] = meta['video_id']
        item['m3u8_url'] = m3u8_url
        item['play_auth'] = play_auth   # 交给 pipeline 用真实播放器解密抓取
        item['plaintext'] = plaintext

        # 清晰度：GetPlayInfo 会一次返回全部档位（如 LD/SD/HD），挑分辨率最高的一路，
        # 让 grabber 指定 definition 播放，避免播放器按网速自动落到 540p。
        from jikeshijian.vod_helper import pick_best_play_info
        best = pick_best_play_info(play_list) or {}
        item['definition'] = best.get('definition') or ''
        item['video_width'] = best.get('width') or 0
        item['video_height'] = best.get('height') or 0
        item['video_size'] = best.get('size') or 0
        levels = ", ".join(
            "%s=%sx%s" % (str(i.get('Definition') or '?'), i.get('Width'), i.get('Height'))
            for i in play_list if isinstance(i, dict))
        self.logger.info(
            "视频清晰度：%s/%s -> %s（%sx%s），可选档位 [%s]",
            meta['course_name'], meta['article_title'],
            item['definition'] or '默认', item['video_width'], item['video_height'], levels)
        yield item

    @staticmethod
    def _find_key(node, key):
        """在 GetPlayInfo 的嵌套返回里递归找第一个非空 key（兼容不同字段位置）。"""
        if isinstance(node, dict):
            if key in node and node[key]:
                return node[key]
            for v in node.values():
                r = JkArticleSpider._find_key(v, key)
                if r:
                    return r
        elif isinstance(node, list):
            for v in node:
                r = JkArticleSpider._find_key(v, key)
                if r:
                    return r
        return None

    def parse_comments(self, response):
        meta = response.meta
        item = meta['item']
        sort = meta['sort']
        data = json.loads(response.text)['data']
        if sort == 0:
            # sort=0 = 精选（点赞降序）
            item['comments_essence'] = data
            # 接着请求「最新」（sort=1，时间降序）
            Referer = meta['referer']
            yield scrapy.Request(
                url=self.comment_url,
                method='POST',
                headers={'Referer': Referer},
                body=json.dumps({"aid": item['article_id'], "prev": 0, "sort": 1}),
                callback=self.parse_comments,
                errback=self.parse_comments_err,
                meta={'item': item, 'sort': 1, 'referer': Referer}
            )
        else:
            # sort=1 = 最新（时间降序）
            item['comments'] = data
            yield item

    def parse_comments_err(self, failure):
        """评论请求失败（如 451 限流）兜底：缺失部分置空，仍保证正文落盘。"""
        meta = failure.request.meta
        item = meta['item']
        sort = meta['sort']
        empty = {'list': [], 'page': {'count': 0, 'more': False}}
        if sort == 0:
            # sort=0 = 精选
            item['comments_essence'] = empty
            # 精选失败也继续尝试最新，尽量多存
            Referer = meta['referer']
            yield scrapy.Request(
                url=self.comment_url,
                method='POST',
                headers={'Referer': Referer},
                body=json.dumps({"aid": item['article_id'], "prev": 0, "sort": 1}),
                callback=self.parse_comments,
                errback=self.parse_comments_err,
                meta={'item': item, 'sort': 1, 'referer': Referer}
            )
        else:
            # sort=1 = 最新
            item['comments'] = empty
            yield item

    # ------------------------------------------------------------------ #
    # 断点续爬：中断记录 .resume.json
    # ------------------------------------------------------------------ #
    # 只服务于「裸跑 scrapy crawl jk」（名单来自 settings.MY_COURSES）：
    #   - 开跑就写一份进度：开始时间、本次名单、已完成课程、当前课程；
    #   - 某门课所有讲都落盘 → 记进 done 并立刻落盘；
    #   - 正常跑完（closed reason=finished）→ 删文件，正常跑完不留痕；
    #   - 中途异常（断网/关窗/Ctrl-C）→ 保留文件并写入中断点：哪门课、什么原因；
    #   - 下次开跑发现文件 → 判定为「重跑」：已完成的课靠 <课程>.html 跳过，
    #     并先清掉中断那门课的临时产物，从它开始重新爬。
    RESUME_FILENAME = '.resume.json'

    def _bare_mode(self):
        """是否「裸跑」：名单来自 settings.MY_COURSES，命令行没点名。"""
        return (not self.courses) and (not self.course_ids) and bool(self.settings.get('MY_COURSES'))

    def _init_progress(self):
        """开跑时载入或新建中断记录。非裸跑模式什么都不做。"""
        self._started_at = time.strftime('%Y-%m-%d %H:%M:%S')
        if not self._bare_mode():
            return
        store = self.settings.get('FILES_STORE') or ''
        if not store:
            return
        self._progress_path = os.path.join(store, self.RESUME_FILENAME)
        if os.path.exists(self._progress_path):
            data = {}
            try:
                with open(self._progress_path, encoding='utf-8') as f:
                    data = json.load(f) or {}
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("中断记录读取失败（%s），按全新运行处理：%s",
                                    self._progress_path, exc)
            if data:
                self._resume_active = True
                self._resume_done = [str(x) for x in (data.get('done') or [])]
                self._resume_failed = data.get('failed') or {}
                self._done_courses = list(self._resume_done)
                self._bad_videos = {str(k): list(v) for k, v in (data.get('failed_videos') or {}).items()}
                self.logger.info(
                    "【续跑】发现上次中断的记录（%s 开始）：已完成 %d 门%s；停在「%s」（%s）",
                    data.get('started_at', '?'), len(self._resume_done),
                    ('：' + '、'.join(self._resume_done)) if self._resume_done else '',
                    self._resume_failed.get('course') or data.get('in_progress') or '未知',
                    self._resume_failed.get('reason') or '原因未记录',
                )
        self._write_progress()

    def _write_progress(self):
        """把当前进度写盘（每次都整份覆盖，不会越积越多）。"""
        if not self._progress_path:
            return
        doc = {
            'started_at': self._started_at,
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'mode': 'scrapy crawl jk（MY_COURSES）',
            'planned': list(self._planned_names) or [n for _, n in _flatten_my_courses(self.settings.get('MY_COURSES') or [])],
            'done': list(self._done_courses),
            'in_progress': self._current_course,
            'failed': self._failed_info or {},
            'failed_videos': {k: v for k, v in self._bad_videos.items() if v},
        }
        tmp = self._progress_path + '.tmp'
        try:
            os.makedirs(os.path.dirname(self._progress_path), exist_ok=True)
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._progress_path)   # 原子替换，断电不会留半份
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("中断记录写入失败：%s", exc)

    def _on_spider_error(self, failure, response, spider):
        """记下最后一条异常，供中断时写进记录。"""
        try:
            msg = failure.getErrorMessage() or ''
            tb = failure.getTraceback() or ''
        except Exception:  # noqa: BLE001
            msg, tb = str(failure), ''
        line = (tb.strip().splitlines() or [''])[-1]
        self._last_error = f"{type(failure.value).__name__}: {msg}" + (f" | {line}" if line else '')
        self._last_error = self._last_error[:800]

    def _on_lecture_saved(self, course_name, article_id):
        """pipeline 落盘完一讲后回调（单讲 HTML 已写好）。"""
        self._saved.setdefault(course_name, set()).add(str(article_id))
        self._check_course_done(course_name)

    def _on_course_intro_saved(self, course_name):
        """pipeline 落盘完「课程介绍.html」后回调。介绍是合成页置顶项，到了才有资格合并。"""
        self._intro_saved.add(course_name)
        self._try_finalize(course_name)

    def _on_video_result(self, course_name, article_title, ok, msg=''):
        """pipeline 处理完一讲视频后回调。"""
        # 不管成败都算「这一个视频有结果了」，用于判断该课视频是否已全部走完
        self._video_done[course_name] = self._video_done.get(course_name, 0) + 1
        if not ok:
            self._bad_videos.setdefault(course_name, []).append(
                f"{article_title}：{msg}" if msg else article_title)
            self._write_progress()
        self._check_course_done(course_name)
        self._try_finalize(course_name)   # 最后一个视频到位后立刻合并，不再等整轮跑完

    def _check_course_done(self, course_name):
        """该课所有讲都落盘、且没有失败视频 → 记进 done。"""
        if course_name in self._done_courses:
            return
        need = self._plan.get(course_name)
        if not need or not need.issubset(self._saved.get(course_name, set())):
            return
        if self._bad_videos.get(course_name):
            return
        self._done_courses.append(course_name)
        total = len(self._planned_names) or '?'
        self.logger.info("【续跑】课程完成（%s/%s）：%s", len(self._done_courses), total, course_name)
        self._write_progress()
        self._try_finalize(course_name)

    def _try_finalize(self, course_name):
        """一门课讲齐了就立刻合并成 <FILES_STORE>/<课程名>.html，然后才去爬下一门。

        完成条件（缺一不可，任一不满足就等下一个回调再试）：
          1. 该课应有的讲全部落盘（_plan ⊆ _saved）
          2. 没有失败的视频
          3. 视频全部走完（_video_done ≥ _video_total）—— 视频是逐篇异步下的，
             文章全落盘时 mp4 可能还没到，提前合并会把播放器从合成页里剔掉
          4. 课程介绍.html 已落盘 —— 它是合成页的置顶项
        合并成功后 .work/<课程名>/ 被删除，所以本方法天然幂等（目录没了直接退出）。
        """
        if course_name in self._finalized:
            return
        need = self._plan.get(course_name)
        if not need or not need.issubset(self._saved.get(course_name, set())):
            return
        if self._bad_videos.get(course_name):
            return
        total_video = self._video_total.get(course_name, 0)
        if total_video and self._video_done.get(course_name, 0) < total_video:
            return
        store = self.settings.get('FILES_STORE') or ''
        if not store:
            return
        safe = _safe_filename(course_name)
        cat = self._category_map().get(_WS_RE.sub('', course_name), '')
        work = os.path.join(store, WORK_DIRNAME, safe)
        if not os.path.exists(os.path.join(work, '课程介绍.html')):
            return
        if _finalize_course(work, store, safe, cat):
            self._finalized.add(course_name)
            self.logger.info("【即时合并】课程「%s」已落地为 %s.html，继续下一门",
                             course_name, safe)

    def _clean_partial_course(self, course_name):
        """清掉中断课程的临时产物：.work/<课程>/ 整个目录 + 视频残片。

        已下完的 mp4 保留——重爬时 pipeline 会按清晰度复用，不会重下。
        """
        store = self.settings.get('FILES_STORE') or ''
        if not store or not course_name:
            return
        safe = _safe_filename(course_name)
        removed = []
        work = os.path.join(store, WORK_DIRNAME, safe)
        if os.path.isdir(work):
            shutil.rmtree(work, ignore_errors=True)
            removed.append(f'{WORK_DIRNAME}/{safe}/')
        vdir = os.path.join(store, VIDEO_DIRNAME, safe)
        if os.path.isdir(vdir):
            for name in os.listdir(vdir):
                path = os.path.join(vdir, name)
                try:
                    if name.endswith('.part.mp4') or (name.endswith('.mp4') and os.path.getsize(path) == 0):
                        os.remove(path)
                        removed.append(f'{VIDEO_DIRNAME}/{safe}/{name}')
                except OSError:
                    pass
        self.logger.info("【续跑】清理中断课程「%s」的临时产物：%s",
                         course_name, '、'.join(removed) or '无残留')

    def closed(self, reason):
        """爬虫结束时：打印增量汇总；并按结果保留/删除中断记录。"""
        if self.rebuild_index:
            media = getattr(self, '_idx_media', {})
            counts = {}
            for v in media.values():
                counts[v] = counts.get(v, 0) + 1
            self.logger.info(
                "【重建索引】完成：共写入 %d 门课程名↔id 映射到 %s",
                len(getattr(self, '_idx_by_title', {})), _INDEX_PATH,
            )
            self.logger.info(
                "【重建索引】分类表：%d 门写入 %s（视频 %d / 音频 %d / 图文 %d / 其它 %d）",
                len(media), _MEDIA_PATH,
                counts.get('video', 0), counts.get('audio', 0), counts.get('text', 0),
                len(media) - counts.get('video', 0) - counts.get('audio', 0) - counts.get('text', 0),
            )
            return
        mode = "强制全量重爬" if self.force else "增量（跳过已存）"
        self.logger.info(
            "【增量汇总】模式=%s | 本次新抓 %d 篇 | 跳过已存 %d 篇 | 整门跳过 %d 门",
            mode, self._fetched_count, self._skipped_count, self._skipped_courses,
        )

        # 断点续爬：正常跑完删记录；异常结束留下中断点
        if not self._progress_path:
            return
        if reason == 'finished':
            try:
                os.remove(self._progress_path)
                self.logger.info("【续跑】本次全部跑完（完成 %d 门），已清除中断记录",
                                 len(self._done_courses))
            except FileNotFoundError:
                pass
            except OSError as exc:
                self.logger.warning("中断记录删除失败：%s", exc)
            return
        self._failed_info = {
            'course': self._current_course or '',
            'reason': reason,
            'error': self._last_error,
            'at': time.strftime('%Y-%m-%d %H:%M:%S'),
        }
        self._write_progress()
        self.logger.warning(
            "【续跑】本次异常结束（reason=%s），中断点已写入 %s：课程「%s」。"
            "下次执行 scrapy crawl jk 会自动跳过已完成的 %d 门、清掉这门课的临时文件后接着爬",
            reason, self._progress_path, self._current_course or '未知', len(self._done_courses),
        )
