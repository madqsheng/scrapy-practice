import os
import re
import scrapy
import json
import time
import asyncio
from pathlib import Path

from jikeshijian.items import ArticleItem, CourseItem
# 复用 pipeline 的文件名安全化规则与目录常量，保证「跳过判断」与「落盘命名」完全一致，不会比错文件。
from jikeshijian.pipelines import _safe_filename, VIDEO_DIRNAME, WORK_DIRNAME

# 离线课程索引（由第四种模式 `scrapy crawl jk -a rebuild_index=1` 重建，写入本文件同级
# course_index.json）。优先用它离线解析课名，不再依赖运行时接口；索引缺失时才回退到
# learn/product + product_list 运行时解析。
_INDEX_PATH = Path(__file__).resolve().parent.parent / 'course_index.json'

# 课程名比对时忽略的字符：半角/全角/不换行空格等所有空白。
# 从网页复制课名常多出或漏掉空格（「MySQL 实战 45 讲」vs 索引「MySQL实战45讲」），
# 直接等值比较会静默跳过，所以索引匹配隔着一层「去空白」的兜底。
_WS_RE = re.compile(r'[\s\u3000\u00a0]+')


def _course_html_path(file_dir, course_name):
    """课程「合成页」在根目录的路径：<FILES_STORE>/<课程名>.html。

    文件名必须和 pipelines 落盘时一致（`_safe_filename`），否则课名里带
    : / ｜ 这类字符时会判断错位——明明有文件却以为没有，白爬一遍。
    """
    if not file_dir or not course_name:
        return ''
    return os.path.join(file_dir, f'{_safe_filename(course_name)}.html')


def _course_already_done(file_dir, course_name):
    """该课程是否已完整落地：根目录合成页存在且非空。

    判「非空」是防上一轮合成时 Ctrl-C 留下半截文件——只判存在的话，
    这个残file 会永久挡掉这门课，以后再也补不上。
    返回 (是否已存在, 路径)。
    """
    path = _course_html_path(file_dir, course_name)
    if path and os.path.exists(path) and os.path.getsize(path) > 0:
        return True, path
    return False, path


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
        self._idx_prev = 0
        self._idx_consec_empty = 0
        self._idx_pages = 0
        self.logger.info(
            "【重建索引】模式启动：product_type=0, pvip=0, size=20, prev 页索引步进；"
            "目标写入 %s", _INDEX_PATH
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
        data = {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(self._idx_by_title),
            "by_title": self._idx_by_title,
        }
        with open(_INDEX_PATH, 'w', encoding='utf-8') as f:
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
        mc = list(self.settings.get('MY_COURSES', []) or [])
        return mc if mc else None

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
        # 课程级跳过只在「裸跑 scrapy crawl jk」时生效：名单必须来自 settings.MY_COURSES，
        # 且命令行没传 courses / course_ids。命令行显式点名的课视为「我就是要爬这门」，
        # 一律不跳过（追更新时最常用）。
        skip_done_courses = (not self.courses) and (not self.course_ids)
        for name in names:
            hit, via_norm = _lookup(name)
            if hit:
                cid, title = hit
                if via_norm:
                    self.logger.info("课程「%s」忽略空格差异后匹配到索引标题「%s」", name, title)
                # —— 课程级跳过：根目录已有 <课程名>.html 就不爬这门 ——
                # 放在这里（拿到 id、还没下发任何请求之前），所以命中的课程
                # 连章节列表都不会去查，真正零请求。force=1 可绕过。
                done, done_path = _course_already_done(file_dir, title)
                if done and skip_done_courses and not self.force:
                    done_skipped.append(f"{title}（{os.path.getsize(done_path) / 1048576:.1f}MB）")
                    continue
                if done and skip_done_courses and self.force:
                    self.logger.info("强制模式：虽已有 %s，仍按 force=1 重爬「%s」",
                                     os.path.basename(done_path), title)
                resolved.append({'id': cid, 'title': title, 'intro_html': '', 'column': {}})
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
                resolved.append({'id': cid, 'title': str(cid), 'intro_html': '', 'column': {}})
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
        for course in courses:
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
                meta={'course': course}
            )
            yield from self._emit_articles(course)

    def _emit_articles(self, course):
        """下发某门课的「文章列表」请求。"""
        self.settings['COURSE_DATA']['cid'] = str(course['id'])
        Referer = 'https://time.geekbang.org/column/intro/{}?tab=catalog'.format(
            course['id'])
        yield scrapy.Request(
            url=self.articles_url,  # 获取课程里的文章
            method='POST',
            headers={'Referer': Referer},
            body=json.dumps(self.settings['COURSE_DATA']),
            callback=self.parse_course,
            meta={
                'course_id': course['id'],
                'course_name': course['title']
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
        for article in articles:
            course_id = response.meta['course_id']
            course_name = response.meta['course_name']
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
                yield from self._schedule_video(video_id, article_id, course_name, article_title)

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
        if item['article_video_id']:
            yield from self._schedule_video(
                item['article_video_id'], meta['article_id'],
                meta['course_name'], meta['article_title'],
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
    def _schedule_video(self, video_id, article_id, course_name, article_title):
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

    def closed(self, reason):
        """爬虫结束时打印增量汇总，让你一眼确认「续上了」还是「全量重爬了」。"""
        if self.rebuild_index:
            self.logger.info(
                "【重建索引】完成：共写入 %d 门课程名↔id 映射到 %s",
                len(getattr(self, '_idx_by_title', {})), _INDEX_PATH,
            )
            return
        mode = "强制全量重爬" if self.force else "增量（跳过已存）"
        self.logger.info(
            "【增量汇总】模式=%s | 本次新抓 %d 篇 | 跳过已存 %d 篇 | 整门跳过 %d 门",
            mode, self._fetched_count, self._skipped_count, self._skipped_courses,
        )
