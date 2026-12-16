# Define here the models for your scraped items
#
# See documentation in:
# https://docs.scrapy.org/en/latest/topics/items.html

import scrapy

# 课程数据结构
# 数据来源：POST /serv/v1/column/intro {"cid": 课程id} -> data
#   （离线索引 course_index.json 只有 课名->id，没有介绍，
#     所以介绍必须按 cid 现取，不能指望解析课名的那一步顺带带出来）
class CourseItem(scrapy.Item):
    course_id = scrapy.Field()                   # 课程id
    course_name = scrapy.Field()                 # 课程名称（column_title 优先）
    category = scrapy.Field()                    # 所属分类（目录名）；视频课/未分类为空字符串
    course_subtitle = scrapy.Field()             # 副标题（column_subtitle）
    course_description = scrapy.Field()          # 课程介绍 HTML（column_intro）
    course_catalog_pic_url = scrapy.Field()      # 目录图片链接（learn/product 的 column.catalog_pic_url）
    course_poster = scrapy.Field()               # 课程封面图（column_poster）
    course_author_name = scrapy.Field()          # 讲师姓名（author_name）
    course_author_intro = scrapy.Field()         # 讲师简介（author_intro）
    course_author_header = scrapy.Field()        # 讲师头像（author_header）
    course_article_count = scrapy.Field()        # 文章总数（article_count）

# 文章数据结构
class ArticleItem(scrapy.Item):
    article_id = scrapy.Field()  
    article_title = scrapy.Field()
    article_content = scrapy.Field()
    article_cover = scrapy.Field()      # 文章开头通栏大图（article_cover，列表与正文接口都有）
    article_audio_url = scrapy.Field()
    article_audio_dubber = scrapy.Field()  # 讲述者（audio_dubber，如「黄佳AI版」）
    article_audio_size = scrapy.Field()    # 音频大小，字节（audio_size）
    article_audio_time = scrapy.Field()    # 音频时长，形如 00:15:02（audio_time）
    course_id = scrapy.Field()
    course_name = scrapy.Field()
    category = scrapy.Field()            # 所属分类（目录名）；视频课/未分类为空字符串
    chapter_id = scrapy.Field()         # 所属章节 id，用于合成阅读器时按「篇」分组
    comments = scrapy.Field()           # /serv/v4/comment/list 评论（最新=时间降序，sort=1）
    comments_essence = scrapy.Field()   # 同一接口评论（精选=点赞降序，sort=0，官网默认）
    article_video_id = scrapy.Field()   # 视频课文章的 video_id（文本/音频课为空）
    # 视频字幕（仅视频课有）：/serv/v1/article 的 subtitles 字段，
    # 每项 {url, lang, name, format}，url 指向可匿名下载的 .vtt
    article_subtitles = scrapy.Field()
    article_show_subtitle = scrapy.Field()  # 官网默认是否开字幕（show_subtitle）
    # 该讲的视频是直接从正文内嵌 HLS 取的（不是走 Chrome 抓流）。
    # 这类讲不会产生 VideoItem，pipeline 得自己补一次「视频结果」回调。
    video_from_content = scrapy.Field()

# 视频数据结构：由 spider 调 video_play_auth + GetPlayInfo 取得播放地址后，
# 交给 ArticlePipeline 用真实播放器（Chrome）解密抓取并合并为 mp4（离线可看）。
class VideoItem(scrapy.Item):
    course_name = scrapy.Field()
    category = scrapy.Field()            # 所属分类（目录名）；视频课/未分类为空字符串
    article_title = scrapy.Field()
    video_id = scrapy.Field()
    m3u8_url = scrapy.Field()           # GetPlayInfo 返回的 m3u8 播放地址（备用）
    play_auth = scrapy.Field()          # video_play_auth 返回的 play_auth（base64 JSON）
    plaintext = scrapy.Field()          # GetPlayInfo 返回的 Plaintext（保留备用）
    # 清晰度：从 GetPlayInfo 的 PlayInfoList 里挑最高的一路（LD/SD/HD/OD…），
    # 交给 grabber 强制播放该清晰度，避免播放器按网速自动降到 540p。
    definition = scrapy.Field()
    video_width = scrapy.Field()
    video_height = scrapy.Field()
    video_size = scrapy.Field()         # 该清晰度的字节数（参考值）
