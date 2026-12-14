# Scrapy settings for jikeshijian project
#
# For simplicity, this file contains only settings considered important or
# commonly used. You can find more settings consulting the documentation:
#
#     https://docs.scrapy.org/en/latest/topics/settings.html
#     https://docs.scrapy.org/en/latest/topics/downloader-middleware.html
#     https://docs.scrapy.org/en/latest/topics/spider-middleware.html

BOT_NAME = "jikeshijian"

SPIDER_MODULES = ["jikeshijian.spiders"]
NEWSPIDER_MODULE = "jikeshijian.spiders"


# Crawl responsibly by identifying yourself (and your website) on the user-agent
# USER_AGENT = "jikeshijian (+http://www.yourdomain.com)"

# Obey robots.txt rules
ROBOTSTXT_OBEY = False

# Configure maximum concurrent requests performed by Scrapy (default: 16)
# CONCURRENT_REQUESTS = 32

# Configure a delay for requests for the same website (default: 0)
# See https://docs.scrapy.org/en/latest/topics/settings.html#download-delay
# See also autothrottle settings and docs
# DOWNLOAD_DELAY = 3
# The download delay setting will honor only one of:
# CONCURRENT_REQUESTS_PER_DOMAIN = 16
# CONCURRENT_REQUESTS_PER_IP = 16

# Disable cookies (enabled by default)
# COOKIES_ENABLED = False

# Disable Telnet Console (enabled by default)
# TELNETCONSOLE_ENABLED = False

# Override the default request headers:
# DEFAULT_REQUEST_HEADERS = {
#    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
#    "Accept-Language": "en",
# }

# Enable or disable spider middlewares
# See https://docs.scrapy.org/en/latest/topics/spider-middleware.html
# SPIDER_MIDDLEWARES = {
#    "jikeshijian.middlewares.JikeshijianSpiderMiddleware": 543,
# }

# Enable or disable downloader middlewares
# See https://docs.scrapy.org/en/latest/topics/downloader-middleware.html
# DOWNLOADER_MIDDLEWARES = {
#    "jikeshijian.middlewares.JikeshijianDownloaderMiddleware": 543,
# }

# Enable or disable extensions
# See https://docs.scrapy.org/en/latest/topics/extensions.html
# EXTENSIONS = {
#    "scrapy.extensions.telnet.TelnetConsole": None,
# }

# 把每次爬取日志写入 logs/<BOT_NAME>/<spider>_<时间>.log（同时保留控制台输出）
EXTENSIONS = {
    "jikeshijian.logging_ext.SpiderLogFileExtension": 100,
}

# Configure item pipelines
# See https://docs.scrapy.org/en/latest/topics/item-pipeline.html
# ITEM_PIPELINES = {
#    "jikeshijian.pipelines.JikeshijianPipeline": 300,
# }

# Enable and configure the AutoThrottle extension (disabled by default)
# See https://docs.scrapy.org/en/latest/topics/autothrottle.html
# AUTOTHROTTLE_ENABLED = True
# The initial download delay
# AUTOTHROTTLE_START_DELAY = 5
# The maximum download delay to be set in case of high latencies
# AUTOTHROTTLE_MAX_DELAY = 60
# The average number of requests Scrapy should be sending in parallel to
# each remote server
# AUTOTHROTTLE_TARGET_CONCURRENCY = 1.0
# Enable showing throttling stats for every response received:
# AUTOTHROTTLE_DEBUG = False

# Enable and configure HTTP caching (disabled by default)
# See https://docs.scrapy.org/en/latest/topics/downloader-middleware.html#httpcache-middleware-settings
# HTTPCACHE_ENABLED = True
# HTTPCACHE_EXPIRATION_SECS = 0
# HTTPCACHE_DIR = "httpcache"
# HTTPCACHE_IGNORE_HTTP_CODES = []
# HTTPCACHE_STORAGE = "scrapy.extensions.httpcache.FilesystemCacheStorage"

# Set settings whose default value is deprecated to a future-proof value
REQUEST_FINGERPRINTER_IMPLEMENTATION = "2.7"
TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
FEED_EXPORT_ENCODING = "utf-8"

# # 在settings.py中配置中间件
DOWNLOADER_MIDDLEWARES = {
    'jikeshijian.middlewares.CustomHeadersMiddleware': 301,
    # 560 > RetryMiddleware(550)：process_response 是逆序执行，560 先看到原始响应，
    # 这样能在重试发生之前就把间隔调大。
    'jikeshijian.middlewares.RateLimitGuardMiddleware': 560,
}

MY_COOKIE = 'gksskpitn=c1d723b3-83c1-4a38-bc1b-a322d7b9084b; Hm_lvt_022f847c4e3acd44d4a2481d9187f1e6=1797214249; HMACCOUNT=7BF93A1E450D4A06; Hm_lvt_59c4ff31a9ee6263811b23eb921a5083=1797214249; LF_ID=a465e6c-f20ee04-cf32a72-ff4bd91; GCID=2cd939f-cf4b9c6-9251212-e1bbb03; _c_WBKFRo=cExc6zRtY4oHyoNSXOhmUH1taKg28IxanwppbmaT; _nb_ioWEgULi=; GRID=2cd939f-cf4b9c6-9251212-e1bbb03; acw_tc=3ccdc17617972434222487636ec8ef4021d767b362f624a28996d75fa116b2; gk_process_ev={%22count%22:1%2C%22utime%22:1797244064526%2C%22referrer%22:%22https://time.geekbang.org/search?q=%25E5%25A4%259A%2520Agent%2520%25E8%25AE%25BE%25E8%25AE%25A1%25E4%25B8%258E%25E5%25B7%25A5%25E7%25A8%258B%25E5%258C%2596%25E5%25AE%259E%25E6%2588%2598%25E8%25AF%25BE&from=%25E8%2587%25AA%25E5%25AE%259A%25E4%25B9%2589%22%2C%22target%22:%22page_geektime_login%22}; tfstk=g0SK3L0Ae5VHrxr_MD4MkLTelxwgIPXeW6WjqQAnP1COZ_SHtpXkFNCfMwx3zy7-wCCwE6xCZ_hRt1fJzJRkNQClFw2gmoXFL3-7nSq0mbwc85fJdLgB189vp4wMRIPpE5x7iSqMlwBd43t39SwA6OOweD9BV_9s5CJxP3OBPfg6hCOWV_OW5O9kHpMIA3wOCCJWVQ1WVRK6_LtWN_tSwpwp_v9K2_JpwhUgk3oSVGpp5PXH1r1FbpLpG9sKV0M2pedfdCNUhFKB5T8R4YoJP9_VaK1IOSYFFNC9p3EiRn6OPspNAocpQwX1nC6xhm6XvNK1AZHSVOKpTUjWRXF9GMW10hTgc-B1b6XFXTD7VdfD19SB2ow2vHOBXdSu_DOR5asH83lQieW5W1ppcgS1miH9yjAvE2wTB4uyRdRjeQM_eYL6Sdd0degrzUvwBI2TB4uyRdJ9iJiIz48kQ; GCESS=BgwBAQMEqMQfawsCBgABCG0.FAAAAAAABgT2sNknBQQAAAAACQEBBAQAjScADQEBCAEDBwTS7OfMAgSoxB9rCgQAAAAA; Hm_lpvt_59c4ff31a9ee6263811b23eb921a5083=1797244116; Hm_lpvt_022f847c4e3acd44d4a2481d9187f1e6=1797244116; __tea_cache_tokens_20000743={%22web_id%22:%227718976427655168262%22%2C%22user_unique_id%22:%221326701%22%2C%22timestamp%22:1797244116419%2C%22_type_%22:%22default%22}; SERVERID=3431a294a18c59fc8f5805662e2bd51e|1797244118|1797233035; ssxmod_itna=1-iqGx97PxgDyDuD4qeTeYTu4fOtxmgOxBP01DpxYK0CzDLxn_PGdNRFKz_T=tFqq1nDDvo4POi5D/IAreDZDG9dDqx0orXKYmGtq=YAxu_p_vY8wx4dVEIExdmkQYE8cAkutgZpNFDX/O_D0aDmKDUZ0YwDiiax0rD0eDPxDYDGbaD7PDoxDrkUYDjiEIz43pt84DKx0kDY5DwO4pDYPDWxDFWF04eiOvHbDDBri2eCwi8Di3VbALIDdDnZiv1ioD9E4DsEh9/4DCky=xw9oc1ACbtR3LDCKDj=MIK4LQHFSvdflOugwYCOxwAx/WmPWG5mGuDhx0x=jGoGmxlG5AxqQx0Q4u0P=34DDcVDoHlwrFvM_5pIHZehrj0qAudxnqRi8fAiBhtnxNR0NS0HzGOCB4biK4qY604ehYbnC9rx9b_QY1e2D0EY245g4HITbbRVF4QPD; ssxmod_itna2=1-iqGx97PxgDyDuD4qeTeYTu4fOtxmgOxBP01DpxYK0CzDLxn_PGdNRFKz_T=tFqq1nDDvo4POieDAerieTvNk9C_tzO/cExh5WpKpED'
MY_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36'
MY_REFERER = 'https://time.geekbang.org/'


# 获取我的课程的请求表单
MY_PRODUCT_DATA = {
    "desc": 'true',
    "expire": 1,  # 是否过期，1未过期，2过期
    "last_learn": 0,
    "learn_status": 0,  # 是否学完 0全部，1未，2学完
    "prev": 0,
    "size": 100,  # 数量
    "sort": 1,  # 排序方法
    "type": "c1",  # 课程类型：c1专栏，c3视频，d每日一课，p公开课，q大厂案例，其他x
    'with_learn_count': 1
}

# 指定课程模式（可选）：只爬这里列出的课程。课名解析改用离线索引
#   jikeshijian/jikeshijian/course_index.json（课名↔id 一一对应，无 EXTRA / 无双字段），
#   由第四种模式 `scrapy crawl jk -a rebuild_index=1` 重建（复用本文件 MY_COOKIE）。
#   爬虫运行时优先离线按名→id 匹配，不发网络查目录，稳且不触发限流。
# - 课程名必须和索引里的「规范标题」完全一致，否则匹配不到会被 WARNING+跳过；
#   匹配不到的课，把课程页 id 填到下面 MY_COURSE_IDS（或 -a course_ids="..."）最稳。
# - 索引里的课程目录会随时间变化：更新 MY_COOKIE 后执行
#   scrapy crawl jk -a rebuild_index=1 即可重建刷新。
# - 为空列表时，回退到命令行的 -a limit= / 全部 模式；也可用 -a courses="A,B" 临时指定。
# 优先级：-a courses  >  -a limit  >  MY_COURSES  >  全部。
#
# 下面 53 门是「真正要下的」清单（2026-12-14 更新）。其中 7 门视频课统一排在末尾
# （见列表最后一组），纯音频课 46 门在前，按书写顺序爬。标题已按 course_index.json
# 校正为规范写法——所以会出现「MySQL实战45讲」「从0开始学架构」这种和网页复制版
# 空格不一致的情况，那是索引里的原名，不是笔误。爬虫比对课名时也会忽略空格差异
# （见 jk_article._resolve_offline 的 by_norm 兜底），两边写哪种都能匹配上。
# 更新中/未完结的课不用管：有多少章节就下多少，增量模式下次再补。
#
# 课程级跳过：**只在裸跑 `scrapy crawl jk` 时生效**（名单来自本文件 MY_COURSES）。
# 名单里的课，如果 FILES_STORE 根目录已有 <课程名>.html（合成页），整门课直接跳过、
# 一个请求都不发（见 jk_article._resolve_offline 的 skip_done_courses）。
# 命令行点了名的（-a courses / -a course_ids）一律不跳过——那是「我就要爬这门」；
# 想让整份名单重爬，加 -a force=1，或删掉对应的 html。
MY_COURSES = [
    # —— Agent / 大模型工程 ——
    "智能语音 Agent 开发实战",
    "Agent 安全工程化实战",
    "Claude Code 工程化实战",
    "LangChain实战课",
    "AI大模型系统实战",
    "AI 原生开发工作流实战",
    "DeepSeek 应用开发实战",
    "AI 大模型实战高手课",
    "Claude Code 企业级全链路开发实战",
    "MCP & A2A 前沿实战",
    "Agent 设计模式之美",
    "从 0 开始构建 Agent Harness",
    "RAG快速开发实战",
    "Claude Code 企业级老项目改造实战",
    "人人都用得上的 AI 量化思维课",
    "FDE 业务落地实战",
    "AI Agent 系统设计面试现场",
    "OpenClaw 核心原理与实战",
    "Agent 驾驭工程之美",
    "强化学习快速入门与实战",
    "DeepSeek Harness 前沿工程实践",
    "自进化 Agent 工程实战",
    "生产级 Agent 排雷实战",
    "生产级 Agent 框架设计与实现",
    "Codex 与 LLM 量化交易实战课",
    "具身智能从原理到真机实战",

    # —— 通识 / 基础 ——
    "AI技术内参",
    "人工智能基础课",
    "AI大模型之美",

    # —— 后端 / 架构 ——
    "MySQL实战45讲",
    "左耳听风",
    "从0开始学架构",
    "深入浅出区块链",
    "说透区块链",
    "趣谈网络协议",
    "郭东白的架构课",
    "深入剖析Kubernetes",

    # —— 商业 / 职业成长 / 表达 ——
    "AI 时代程序员职业发展必修课",
    "如何成为学习高手",
    "讲好故事",

    # —— 产品 / 表达 / 生活 ——
    "硅谷产品实战36讲",
    "摄影入门课",
    "视觉笔记入门课",
    "人人都用得上的写作课",
    "手把手教你玩音乐",
    "手机摄影",

    # —— 视频课：全部放到名单末尾 ——
    # 视频课要走 vod_grabber 起 Chrome 抓 m3u8 再合流，单门耗时远高于音频课，
    # 且偶发播放器卡住/失败。放最后，让纯音频课先把大头跑完，视频课不挡道。
    # 分类依据 jikeshijian/course_media.json 的 by_title（is_video 标记）。
    "ChatGPT和预训练模型实战课",
    "Agent Skill 重构传统 SOP",
    "大模型微调实践课",
    "AI 产品力实战课",
    "算法面试通关40讲",
    "出海实战课",
    "给程序员的写作课",
]

# 直接指定课程 id（绕过名称解析）。用于「VIP 可看但 product_list 目录翻不到」的
# 课程：从浏览器课程页 URL（.../column/intro/<id> 或 .../course/intro/<id>）拿到 id 填这里。
# 命令行也可用 -a course_ids="101069801,100617601" 或 -a course_ids='[101069801]' 临时指定。
MY_COURSE_IDS = []


# 获取课程所有文章的请求表单
COURSE_DATA = {
    "cid": "",
    "size": 250,
    "prev": 0,
    "order": "earliest",
    "sample": 'false',
}

#
ARTICLE_DATA = {
    "id": "",
    "include_neighbors": 'true',
    "is_freelyread": 'true'
}

DOWNLOAD_DELAY = 4  # 相邻请求的基础间隔（RANDOMIZE 后实际 2~6 秒）
CONCURRENT_REQUESTS = 2  # 允许两个请求同时在飞：一个慢请求不再堵住整条队列
RANDOMIZE_DOWNLOAD_DELAY = True  # 随机化间隔（0.5~1.5 倍），避免固定节奏像脚本

# 调度队列改回 FIFO（先进先出）。Scrapy 2.20 起默认是 LIFO
# （SCHEDULER_MEMORY_QUEUE = scrapy.squeues.LifoMemoryQueue），后下发的请求先出队，
# 结果 53 门课是按 MY_COURSES 倒序爬的：最后一门「给程序员的写作课」反而第一个跑。
# 改成 FIFO 后，出队顺序 = 下发顺序 = MY_COURSES 里的书写顺序。
# 磁盘队列同步改（仅在启用 JOBDIR 时用到，保持两者一致，避免续跑时又变回倒序）。
SCHEDULER_MEMORY_QUEUE = "scrapy.squeues.FifoMemoryQueue"
SCHEDULER_DISK_QUEUE = "scrapy.squeues.PickleFifoDiskQueue"

# 不用 AutoThrottle：它按「响应延迟」调速，而撞限流时服务器是秒回的（451/429 几乎
# 零延迟），它反而会判定「服务器很快」继续加速，方向和我们要的相反。
# 改由 RateLimitGuardMiddleware 统一管：识别到限流信号就把间隔翻倍，连续正常后再慢慢降。
AUTOTHROTTLE_ENABLED = False
JK_MAX_DELAY = 180  # 退避上限（秒）

# 正文里的远程图片 / 内嵌视频是否抓成本地（img/<课程名>/、video/<课程名>/）。
# 开启后离线也能看到正文配图和内嵌视频；代价是每讲要多下几张图，视频还要过一遍
# ffmpeg（内嵌视频通常很短，几秒到几十秒）。想先快速把文字抓下来可以设 False，
# 那样正文里的地址保持远程，联网才能看。
LOCALIZE_CONTENT_MEDIA = True
JK_EASE_AFTER = 15  # 连续多少次正常响应后，把间隔降一档

# 451 是极客时间的「请求过于频繁」，默认不在 Scrapy 的重试名单里，会被直接当失败丢掉。
# 加进来后由 RetryMiddleware 重试，配合上面的间隔翻倍，重试不会立刻又撞一次。
RETRY_HTTP_CODES = [500, 502, 503, 504, 522, 524, 408, 429, 451]
# 设置日志级别
# LOG_LEVEL = 'DEBUG'

# 文件保存：统一落到项目根目录下的 resource/<BOT_NAME>（不再写死绝对路径）
from pathlib import Path
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FILES_STORE = str(_REPO_ROOT / 'resource' / BOT_NAME)
ITEM_PIPELINES = {
    'jikeshijian.pipelines.CoursePipeline': 300,
    'jikeshijian.pipelines.ArticlePipeline': 301,
}

# MemoryUsage 扩展依赖 Unix 专属的 resource.getrusage()，Windows 上不可用会报错。
# 禁用后对爬取无任何影响（仅不再打印内存占用）。
MEMUSAGE_ENABLED = False
