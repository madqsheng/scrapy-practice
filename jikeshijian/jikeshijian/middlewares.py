# Define here the models for your spider middleware
#
# See documentation in:
# https://docs.scrapy.org/en/latest/topics/spider-middleware.html

from scrapy import signals

# useful for handling different item types with a single interface
from itemadapter import is_item, ItemAdapter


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
        
        
        
