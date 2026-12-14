# Define here the models for your spider middleware
#
# See documentation in:
# https://docs.scrapy.org/en/latest/topics/spider-middleware.html

from scrapy import signals

# useful for handling different item types with a single interface
from itemadapter import is_item, ItemAdapter

import re


class JikeshijianSpiderMiddleware:
    # Not all methods need to be defined. If a method is not defined,
    # scrapy acts as if the spider middleware does not modify the
    # passed objects.

    @classmethod
    def from_crawler(cls, crawler):
        # This method is used by Scrapy to create your spiders.
        s = cls()
        crawler.signals.connect(s.spider_opened, signal=signals.spider_opened)
        return s

    def process_spider_input(self, response, spider):
        # Called for each response that goes through the spider
        # middleware and into the spider.

        # Should return None or raise an exception.
        return None

    def process_spider_output(self, response, result, spider):
        # Called with the results returned from the Spider, after
        # it has processed the response.

        # Must return an iterable of Request, or item objects.
        for i in result:
            yield i

    def process_spider_exception(self, response, exception, spider):
        # Called when a spider or process_spider_input() method
        # (from other spider middleware) raises an exception.

        # Should return either None or an iterable of Request or item objects.
        pass

    def process_start_requests(self, start_requests, spider):
        # Called with the start requests of the spider, and works
        # similarly to the process_spider_output() method, except
        # that it doesn’t have a response associated.

        # Must return only requests (not items).
        for r in start_requests:
            yield r

    def spider_opened(self, spider):
        spider.logger.info("Spider opened: %s" % spider.name)


class JikeshijianDownloaderMiddleware:
    # Not all methods need to be defined. If a method is not defined,
    # scrapy acts as if the downloader middleware does not modify the
    # passed objects.

    @classmethod
    def from_crawler(cls, crawler):
        # This method is used by Scrapy to create your spiders.
        s = cls()
        crawler.signals.connect(s.spider_opened, signal=signals.spider_opened)
        return s

    def process_request(self, request, spider):
        # Called for each request that goes through the downloader
        # middleware.

        # Must either:
        # - return None: continue processing this request
        # - or return a Response object
        # - or return a Request object
        # - or raise IgnoreRequest: process_exception() methods of
        #   installed downloader middleware will be called
        return None

    def process_response(self, request, response, spider):
        # Called with the response returned from the downloader.

        # Must either;
        # - return a Response object
        # - return a Request object
        # - or raise IgnoreRequest
        return response

    def process_exception(self, request, exception, spider):
        # Called when a download handler or a process_request()
        # (from other downloader middleware) raises an exception.

        # Must either:
        # - return None: continue processing this exception
        # - return a Response object: stops process_exception() chain
        # - return a Request object: stops process_exception() chain
        pass

    def spider_opened(self, spider):
        spider.logger.info("Spider opened: %s" % spider.name)


class CustomHeadersMiddleware:
    # def __init__(self, cookies, user_agents, referers):
    def __init__(self, cookies, user_agents):
        self.cookies = cookies
        self.user_agents = user_agents
        # self.referers = referers

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        cookies = crawler.settings.get('MY_COOKIE', '')
        user_agents = crawler.settings.get('MY_USER_AGENT', '')
        # referers = crawler.settings.get('MY_REFERER', '')
        # middleware = cls(cookies, user_agents, referers)
        middleware = cls(cookies, user_agents)
        crawler.signals.connect(middleware.spider_opened, signal=signals.spider_opened)
        return middleware

    def spider_opened(self, spider):
        spider.logger.info('CustomHeadersMiddleware: Spider opened: %s' % spider.name)

    def process_request(self, request):
        # 设置Cookie
        if self.cookies:
            # 正确解析 Cookie：去掉每项前后空格，且只按第一个 "=" 切分（值里可能含 "="，
            # 如 ssxmod_itna 这类反爬 Cookie），避免名字带空格、值被截断。
            cookie_dict = {}
            for part in self.cookies.split(";"):
                part = part.strip()
                if "=" in part:
                    key, value = part.split("=", 1)
                    cookie_dict[key] = value
            request.cookies = cookie_dict
            
        
        # 设置User-Agent
        if self.user_agents:
            request.headers['User-Agent'] = self.user_agents

        # # 设置Referer
        # if self.referers:
        #     request.headers['Referer'] = self.referers

        request.headers['Content-Type'] = 'application/json'

        # 极客时间 API 校验来源站：缺 Origin / Accept 时直接 451/400 拒（实测）。
        # 统一在此补齐，所有请求都带，避免逐个请求漏加导致 400。
        request.headers['Origin'] = 'https://time.geekbang.org'
        request.headers['Accept'] = 'application/json, text/plain, */*'


_LIMIT_HINT = re.compile(r"rate|limit|frequent|频繁|限制|降级|稍后", re.I)


class RateLimitGuardMiddleware:
    """把「服务器在限流我」翻译成「全局下载间隔往上调」。

    为什么不用 Scrapy 自带的 AutoThrottle：它按**响应延迟**调速，而撞限流时服务器
    是秒回的（451/429 几乎零延迟），AutoThrottle 会判定「服务器很快」从而继续加速，
    方向和我们要的恰好相反。所以这里自己识别限流信号，只升不降地退避，连续正常
    一段时间后再慢慢降回基线。

    识别三个信号：HTTP 429/451、响应头 X-GEEK-WARN 里带 rate/limit 字样、
    X-RateLimit-Remaining: 0。重试本身交给 RetryMiddleware（451/429 已加进
    RETRY_HTTP_CODES），这里只负责把间隔调大，让重试别变成「立刻再撞一次」。
    """

    def __init__(self, base_delay, max_delay, ease_after):
        self.base = float(base_delay)
        self.delay = float(base_delay)
        self.max = float(max_delay)
        self.ease_after = max(1, int(ease_after))
        self._ok_streak = 0
        self._hits = 0

    @classmethod
    def from_crawler(cls, crawler):
        s = crawler.settings
        return cls(
            base_delay=s.getfloat("DOWNLOAD_DELAY", 4.0),
            max_delay=s.getfloat("JK_MAX_DELAY", 180.0),
            ease_after=s.getint("JK_EASE_AFTER", 15),
        )

    # ---------- 信号识别 ----------
    @staticmethod
    def _reason(response):
        if response.status in (429, 451):
            return "HTTP %d" % response.status
        warn = response.headers.get(b"X-GEEK-WARN")
        if warn and _LIMIT_HINT.search(warn.decode("utf-8", "replace")):
            return "X-GEEK-WARN: %s" % warn.decode("utf-8", "replace").strip()
        rem = response.headers.get(b"X-RateLimit-Remaining")
        if rem is not None and rem.strip() in (b"0", b"0.0"):
            return "X-RateLimit-Remaining=0"
        return None

    # ---------- 主流程 ----------
    def process_response(self, request, response, spider):
        reason = self._reason(response)
        if reason:
            self._back_off(spider, reason)
        elif 200 <= response.status < 300:
            self._ease(spider)
        return response

    def _apply(self, spider):
        """把当前间隔写到 downloader 的 slot 上（AutoThrottle 用的是同一套机制）。"""
        try:
            slots = spider.crawler.engine.downloader.slots
        except Exception:  # noqa: BLE001 - 收尾阶段 engine 可能已拆掉
            return
        for slot in slots.values():
            slot.delay = self.delay

    def _back_off(self, spider, reason):
        old = self.delay
        self.delay = min(self.delay * 2.0, self.max)
        self._ok_streak = 0
        self._hits += 1
        self._apply(spider)
        try:
            spider.crawler.stats.inc_value("jikeshijian/rate_limited")
        except Exception:  # noqa: BLE001
            pass
        if self.delay > old:
            spider.logger.warning(
                "【限流】%s → 下载间隔 %.1fs 提高到 %.1fs（该请求由重试接手）",
                reason, old, self.delay)
        else:
            spider.logger.warning(
                "【限流】%s 仍在限流，间隔已是上限 %.0fs（累计 %d 次）。"
                "继续硬跑只会加重风控，建议先停下来过一阵再继续。",
                reason, self.delay, self._hits)

    def _ease(self, spider):
        if self.delay <= self.base:
            return
        self._ok_streak += 1
        if self._ok_streak < self.ease_after:
            return
        self._ok_streak = 0
        old = self.delay
        self.delay = max(self.base, self.delay * 0.8)
        self._apply(spider)
        spider.logger.info("【限流】连续 %d 次正常响应，下载间隔 %.1fs 回落到 %.1fs",
                           self.ease_after, old, self.delay)

        
        
        
