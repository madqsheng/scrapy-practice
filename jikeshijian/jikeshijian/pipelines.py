# Define your item pipelines here
#
# Don't forget to add your pipeline to the ITEM_PIPELINES setting
# See: https://docs.scrapy.org/en/latest/topics/item-pipeline.html


import os
import re
import json
import shutil
import hashlib
import logging
import html
import subprocess
from urllib.parse import unquote, urlparse
from datetime import datetime

import requests
import scrapy
from lxml import html as LH

from jikeshijian.items import ArticleItem, CourseItem, VideoItem
from jikeshijian.vod_helper import ffmpeg_available, find_ffmpeg

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 产物目录布局（均相对 FILES_STORE，即 resource/jikeshijian）：
#   <课程名>.html                  最终阅读器，直接放在根目录（文件名本身即课程标识）
#   audio/<课程名>/<讲标题>.<ext>   音频
#   video/<课程名>/<讲标题>.mp4    视频（课程级视频 + 正文内嵌视频都落这里）
#   img/<课程名>/<hash>.<ext>      正文里引用的图片（按 URL 哈希命名，跨讲自动去重）
#   .work/<课程名>/                爬取期间的中间产物，合成后整个删除
# 全部用英文目录名，避免中文路径在跨平台/URL 场景下的编码麻烦。
AUDIO_DIRNAME = 'audio'
VIDEO_DIRNAME = 'video'
IMG_DIRNAME = 'img'
WORK_DIRNAME = '.work'

# 抓正文外链资源（图片 / 内嵌视频）时带的请求头。极客的静态资源有 Referer 校验，
# 不带的话会被 403。
MEDIA_HEADERS = {
    'Referer': 'https://time.geekbang.org/',
    'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                   '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'),
}


# ---------------------------------------------------------------------------
# HTML 渲染：把极客时间返回的富文本 HTML 直接包进一个排版干净的阅读页。
# 用 __XXX__ 占位符 + replace()，避免 CSS 里的 { } 与 str.format() 冲突。
#
# 阅读体验增强（通过 CDN 引入，需联网，与图片外链同一前提）：
#   - MathJax 渲染 $...$ / $$...$$ 公式
#   - highlight.js 代码高亮 + 行号 + 一键复制
#   - 图片点击放大灯箱（lightbox）+ 图注
# ---------------------------------------------------------------------------
_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/styles/github.min.css" media="(prefers-color-scheme: light)">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/styles/github-dark.min.css" media="(prefers-color-scheme: dark)">
<style>
  :root{
    --bg:#ffffff; --text:#1f2328; --muted:#57606a; --code-bg:#f6f8fa;
    --border:#d0d7de; --accent:#0969da;
  }
  @media (prefers-color-scheme: dark){
    :root{
      --bg:#0d1117; --text:#e6edf3; --muted:#8b949e; --code-bg:#161b22;
      --border:#30363d; --accent:#58a6ff;
    }
  }
  *{box-sizing:border-box;}
  body{
    margin:0; background:var(--bg); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",
      "Hiragino Sans GB","Microsoft YaHei",sans-serif;
    font-size:17px; line-height:1.85;
  }
  .article{max-width:820px; margin:0 auto; padding:48px 24px 96px;}
  .article-header{border-bottom:1px solid var(--border); margin-bottom:28px; padding-bottom:20px;}
  .course{color:var(--muted); font-size:14px; letter-spacing:.04em;}
  h1.title{font-size:27px; line-height:1.4; margin:.5em 0 0;}
  .content h2{font-size:21px; margin:1.8em 0 .8em; padding-left:12px; border-left:4px solid var(--accent);}
  .content h3{font-size:18px; margin:1.6em 0 .7em;}
  .content p{margin:1em 0;}
  .content img{max-width:100%; height:auto; display:block; margin:24px auto;
    border:1px solid var(--border); border-radius:6px; cursor:zoom-in;}
  /* 正文内嵌视频：极客原文用 <div data-component="video"> 包裹，那个 div 没有 class，
     命中不了下面 .video video 那条规则。这里必须单独约束宽度，否则 video 按原始
     分辨率（常见 1920/2560）铺开，直接把版心撑破。 */
  .content video{max-width:100%; height:auto; display:block; margin:24px auto;
    background:#000; border-radius:8px;}
  /* 文章开头通栏封面图（article_cover） */
  .cover{margin:0 0 28px; text-align:center;}
  .cover img{max-width:100%; width:100%; height:auto; display:block; margin:0 auto;
    border:1px solid var(--border); border-radius:8px; cursor:zoom-in;}
  .cover figcaption{margin-top:8px; font-size:13px; color:var(--muted);}
  .content pre{background:var(--code-bg); border:1px solid var(--border);
    border-radius:8px; padding:16px; overflow-x:auto; font-size:14px; line-height:1.6;}
  .content code{font-family:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace;}
  .content pre code{background:none; border:none; padding:0;}
  .content :not(pre) > code{background:var(--code-bg); border:1px solid var(--border);
    border-radius:4px; padding:.15em .4em; font-size:.9em;}
  .content blockquote{margin:1.2em 0; padding:.2em 1em; color:var(--muted);
    border-left:4px solid var(--border);}
  .content a{color:var(--accent); text-decoration:none;}
  .content a:hover{text-decoration:underline;}
  .content table{border-collapse:collapse; width:100%; margin:1.2em 0;}
  .content th,.content td{border:1px solid var(--border); padding:8px 12px;}
  .content ul,.content ol{padding-left:1.6em;}
  /* 音频条（放在顶部）：元信息 + 播放器 + 倍速 */
  .audio{margin:0 0 28px; padding:14px 16px; border:1px solid var(--border);
    border-radius:10px; background:var(--code-bg);}
  .audio h3{font-size:14px; color:var(--muted); margin:0 0 10px; font-weight:600;}
  .audio-player{display:flex; align-items:center; gap:10px;}
  .audio-player audio{flex:1; min-width:0; width:auto;}
  .audio audio{width:100%; display:block;}
  .audio-meta{display:flex; flex-wrap:wrap; align-items:center; gap:4px 14px; margin-bottom:12px;}
  .audio-meta .au-field{display:inline-flex; align-items:center; gap:5px; white-space:nowrap;}
  .audio-meta .au-field + .au-field::before{content:'·'; color:var(--muted); opacity:.5; margin-right:9px;}
  .audio-meta .au-label{color:var(--muted); font-size:12px;}
  .audio-meta .au-val{font-size:13px; font-weight:600; color:var(--text);}
  /* 倍速菜单：音频条与视频条共用（.rate-wrap 同时出现在 .audio / .video 里） */
  .rate-wrap{margin-left:auto; position:relative;}
  .rate-btn{font-size:12px; padding:4px 10px; min-width:48px; border:1px solid var(--border);
    border-radius:6px; background:var(--bg); color:var(--accent); cursor:pointer;}
  .rate-btn:hover{border-color:var(--accent);}
  .rate-menu{display:none; position:absolute; right:0; top:calc(100% + 6px); z-index:50;
    min-width:82px; background:var(--bg); border:1px solid var(--border);
    border-radius:8px; box-shadow:0 8px 24px rgba(0,0,0,.16); overflow:hidden;}
  .rate-menu.open{display:block;}
  .rate-menu button{display:block; width:100%; text-align:left; padding:7px 12px;
    font-size:13px; border:none; background:transparent; color:var(--text); cursor:pointer;}
  .rate-menu button:hover{background:var(--code-bg);}
  .rate-menu button.active{color:var(--accent); font-weight:600;}
  .video{margin:0 0 28px; padding:14px 0; border-bottom:1px solid var(--border);}
  .video h3{font-size:14px; color:var(--muted); margin:0 0 10px; font-weight:600;}
  .video video{width:100%; background:#000; display:block; border-radius:8px;}
  /* 视频底部工具条：字幕开关 + 倍速 */
  .video .vbar{display:flex; align-items:center; gap:10px; margin-top:10px;}
  .video .vsub-btn{font-size:12px; padding:4px 10px; border:1px solid var(--border);
    border-radius:6px; background:var(--bg); color:var(--accent); cursor:pointer;}
  .video .vsub-btn:hover{border-color:var(--accent);}
  .video .vsub-btn.off{color:var(--muted);}
  .video .vsub-btn.off:hover{color:var(--accent);}
  /* 原生字幕样式（Chrome/Safari/Edge 支持 ::cue；全屏时也能显示） */
  video::cue{background:rgba(0,0,0,.62); color:#fff; font-family:inherit;}
  /* 代码块增强：容器 + 头部栏（语言 + 复制） */
  .codebox{border:1px solid var(--border); border-radius:8px; overflow:hidden; margin:1.5em 0; background:var(--code-bg);}
  .codebar{display:flex; justify-content:space-between; align-items:center; padding:6px 12px;
    background:var(--code-bg); border-bottom:1px solid var(--border); font-size:12px; color:var(--muted);}
  .codelang{text-transform:uppercase; letter-spacing:.05em;}
  .copybtn{font-size:12px; padding:3px 12px; border:1px solid var(--border); border-radius:4px;
    background:var(--bg); color:var(--text); cursor:pointer;}
  .copybtn:hover{border-color:var(--accent); color:var(--accent);}
  .codebox pre{border:none; border-radius:0; margin:0; background:transparent; padding:12px 14px; line-height:1.55;}
  .codebox pre code{display:block; white-space:pre;}
  /* 行号独立 gutter：与 pre 相同的字号/行高/上下 padding，逐行对齐且不破坏高亮 span */
  .codebody{display:flex; align-items:stretch; overflow:hidden;}
  .code-gutter{flex:0 0 auto; padding:12px 10px 12px 14px; margin:0; white-space:pre;
    text-align:right; font-family:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace;
    font-size:14px; line-height:1.55; color:var(--muted); opacity:.65;
    user-select:none; border-right:1px solid var(--border);}
  .codebody pre{flex:1 1 auto; min-width:0; overflow-x:auto;}
  /* 图片图注 + 悬停「点击放大」提示 */
  .content figure.fig{margin:1.6em 0; text-align:center;}
  .content figure.fig img{margin:0 auto;}
  .content figcaption{margin-top:8px; font-size:13px; color:var(--muted); line-height:1.5;}
  .content .imgwrap{position:relative; display:inline-block; max-width:100%; vertical-align:bottom;}
  .content .imghint{position:absolute; right:10px; bottom:10px; padding:3px 11px;
    border-radius:12px; background:rgba(0,0,0,.62); color:#fff; font-size:12px; line-height:1.7;
    opacity:0; transition:opacity .15s; pointer-events:none; white-space:nowrap;}
  .content .imgwrap:hover .imghint{opacity:1;}
  /* 灯箱：极简版——深色遮罩 + 图片按比例自适应铺满（object-fit:contain，无左右黑边），
     只有页码 + 左右翻页 + 关闭，点遮罩任意处或 Esc 关闭 */
  .lightbox{position:fixed; inset:0; z-index:99999; background:rgba(0,0,0,.9);
    display:flex; align-items:center; justify-content:center; opacity:0;
    transition:opacity .16s ease;}
  .lightbox.lb-show{opacity:1;}
  .lb-stage{position:absolute; inset:52px 0 0 0; display:flex; align-items:center;
    justify-content:center; padding:0 64px;}
  .lb-stage img{max-width:100%; max-height:100%; display:block; object-fit:contain; cursor:default;}
  .lb-top{position:absolute; top:0; left:0; right:0; height:52px; z-index:3;
    display:flex; align-items:center; justify-content:space-between; padding:0 20px;
    color:#e8e8e8; font-size:14px;}
  .lb-count{letter-spacing:.05em; opacity:.9;}
  .lb-close{background:none; border:none; color:#e8e8e8; font-size:15px; line-height:1;
    padding:8px 10px; cursor:pointer;}
  .lb-close:hover{color:#fff;}
  .lb-cap{position:absolute; left:0; right:0; bottom:16px; z-index:3; color:#d8d8d8;
    font-size:13px; line-height:1.6; text-align:center; padding:0 80px;}
  .lb-nav{position:absolute; top:50%; transform:translateY(-50%); z-index:3; width:52px;
    height:78px; display:flex; align-items:center; justify-content:center; font-size:40px;
    color:#fff; background:none; border:none; cursor:pointer; user-select:none; opacity:.75;}
  .lb-nav:hover{opacity:1;}
  .lb-prev{left:6px;} .lb-next{right:6px;}
  /* 课程介绍页（课程介绍.html） */
  .course-meta{margin:0 0 22px; padding:12px 16px; border:1px solid var(--border);
    border-radius:8px; background:var(--code-bg); font-size:14px; color:var(--muted); line-height:1.9;}
  .course-meta b{color:var(--text); font-weight:600;}
  .course-author{display:flex; gap:14px; align-items:flex-start; margin:0 0 24px;}
  .course-author img{width:56px; height:56px; border-radius:50%; object-fit:cover;
    flex-shrink:0; border:1px solid var(--border); background:var(--code-bg);}
  .course-author .who{font-size:15px; font-weight:600; color:var(--text); margin-bottom:4px;}
  .course-author .bio{font-size:14px; color:var(--muted); line-height:1.7;}
  .course-poster{max-width:340px; margin:0 0 24px;}
  .content h3.course-h3{margin-top:1.6em;}
  /* 评论区 */
  .comments-section{margin-top:56px; padding-top:28px; border-top:1px solid var(--border);}
  .comments-header{display:flex; justify-content:space-between; align-items:center; margin-bottom:20px;}
  .comments-title{font-size:18px; font-weight:600; color:var(--text);}
  .comments-tabs{display:flex; gap:8px;}
  .comments-tabs .tab{font-size:13px; padding:4px 12px; border-radius:14px;
    background:var(--code-bg); color:var(--muted); border:1px solid var(--border); cursor:pointer;}
  .comments-tabs .tab.active{background:var(--accent); color:#fff; border-color:var(--accent);}
  .comment-list{}
  .comment-item{display:flex; gap:14px; padding:18px 0; border-bottom:1px solid var(--border);}
  .comment-item:first-child{padding-top:0;}
  .comment-avatar{width:40px; height:40px; border-radius:50%; object-fit:cover; flex-shrink:0;
    border:1px solid var(--border); background:var(--code-bg);}
  .comment-body{flex:1; min-width:0;}
  .comment-author{font-size:15px; font-weight:600; color:var(--text); margin-bottom:6px;}
  .comment-text{font-size:15px; line-height:1.75; color:var(--text); word-break:break-word;}
  .comment-text br{line-height:1.6;}
  .comment-reply{margin-top:12px; padding:12px 14px; border-radius:8px; background:var(--code-bg);
    border:1px solid var(--border); font-size:14px; line-height:1.7; color:var(--text);}
  .comment-reply-label{color:var(--accent); font-weight:600; margin-right:4px;}
  .comment-meta{display:flex; align-items:center; gap:16px; margin-top:12px; font-size:13px; color:var(--muted);}
  .comment-meta .sep{color:var(--border);}
  .comment-actions{display:flex; align-items:center; gap:16px; margin-left:auto;}
  .comment-action{display:inline-flex; align-items:center; gap:4px; cursor:pointer;}
  .comment-action svg{width:16px; height:16px; fill:currentColor; opacity:.7;}
  .comment-empty{padding:24px 0; color:var(--muted); font-size:14px; text-align:center;}
</style>
<script>
window.MathJax = {
  tex: { inlineMath: [['$','$'],['\\(','\\)']], displayMath: [['$$','$$'],['\\[','\\]']] },
  svg: { fontCache: 'global' }
};
</script>
<script async src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-svg.js"></script>
</head>
<body>
<article class="article" data-course-id="__COURSE_ID__" data-chapter-id="__CHAPTER_ID__">
  <header class="article-header">
    <div class="course">__COURSE__</div>
    <h1 class="title">__TITLE__</h1>
  </header>
__COVER__
__AUDIO__
__VIDEO__
  <div class="content">
__BODY__
  </div>
__COMMENTS__
</article>
<script src="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/highlight.min.js"></script>
<script>
(function(){
  function enhanceCode(pre){
    var code = pre.querySelector('code');
    if(!code) return;
    // 复制用：高亮/行号之前的纯净代码（含原始缩进与换行，无任何注入内容）
    var rawText = code.textContent;
    var lineCount = rawText.replace(/\\n$/, '').split(String.fromCharCode(10)).length;

    // 关键：行号用「左侧独立 gutter 列」渲染，绝不重建 code.innerHTML，
    // 否则 hljs 生成的高亮 <span> 会被纯文本行号覆盖（旧版 bug）。
    var wrap = document.createElement('div'); wrap.className='codebody';
    var gutter = document.createElement('div'); gutter.className='code-gutter';
    var nums='';
    for(var n=1;n<=lineCount;n++) nums += n + String.fromCharCode(10);
    gutter.textContent = nums;
    wrap.appendChild(gutter);
    // 注意顺序：先把 box 放到 pre 原位置（此时 pre.parentNode 仍是 .content），
    // 最后才把 pre 移进 wrap。若先把 pre 塞进 wrap 再 insertBefore，会造成
    // box 与 wrap 循环嵌套 -> HierarchyRequestError -> 整段脚本中断。
    var box = document.createElement('div'); box.className='codebox';
    pre.parentNode.insertBefore(box, pre);
    box.appendChild(wrap);
    wrap.appendChild(pre);

    // 高亮：直接作用于 code 本身；行号在旁列，两者行高一致即可逐行对齐。
    // 极客正文里代码块几乎都是 language-plain（假语言），必须自动检测才有颜色。
    var lang = 'text';
    if(window.hljs){
      try{
        var m=(code.className||'').match(/language-([\\w+#-]+)/);
        var declared = m ? m[1] : '';
        var usable = declared && declared !== 'plain' && declared !== 'text'
                     && window.hljs.getLanguage(declared);
        if(usable){
          window.hljs.highlightElement(code);
          lang = declared;
        } else {
          // plain / 未知语言：自动检测，并把检测到的语言回写到 class 供样式使用
          var r = window.hljs.highlightAuto(rawText);
          code.innerHTML = r.value;
          lang = r.language || 'text';
          code.className = 'language-' + lang;
        }
      }catch(e){}
    }
    var bar=document.createElement('div'); bar.className='codebar';
    var ls=document.createElement('span'); ls.className='codelang'; ls.textContent=lang;
    var btn=document.createElement('button'); btn.className='copybtn'; btn.type='button'; btn.textContent='复制代码';
    btn.addEventListener('click', function(){
      navigator.clipboard.writeText(rawText).then(function(){
        btn.textContent='已复制'; setTimeout(function(){btn.textContent='复制代码';},1500);
      }, function(){ btn.textContent='复制失败'; setTimeout(function(){btn.textContent='复制代码';},1500); });
    });
    bar.appendChild(ls); bar.appendChild(btn); box.insertBefore(bar, wrap);
  }
  /* ================= 图片灯箱：极简版（深色遮罩 + contain 自适应 + 翻页 + 关闭） ================= */
  var GAL = [];        // 本页所有可预览图片 {src, cap}
  var LB = null;       // 浮窗 DOM 引用，首次打开时构建
  var cur = 0;         // 当前预览第几张

  function buildLightbox(){
    var ov=document.createElement('div'); ov.className='lightbox';

    var top=document.createElement('div'); top.className='lb-top';
    var cnt=document.createElement('span'); cnt.className='lb-count';
    var close=document.createElement('button'); close.type='button'; close.className='lb-close';
    close.textContent='关闭'; close.title='关闭 (Esc)';
    close.addEventListener('click', function(e){ e.stopPropagation(); closeLightbox(); });
    top.appendChild(cnt); top.appendChild(close);

    var stage=document.createElement('div'); stage.className='lb-stage';
    var im=document.createElement('img'); stage.appendChild(im);
    var cap=document.createElement('div'); cap.className='lb-cap';
    var prev=document.createElement('button'); prev.type='button'; prev.className='lb-nav lb-prev';
    prev.innerHTML='&lsaquo;'; prev.title='上一张 (←)';
    var next=document.createElement('button'); next.type='button'; next.className='lb-nav lb-next';
    next.innerHTML='&rsaquo;'; next.title='下一张 (→)';
    prev.addEventListener('click', function(e){ e.stopPropagation(); step(-1); });
    next.addEventListener('click', function(e){ e.stopPropagation(); step(1); });

    ov.appendChild(top); ov.appendChild(stage); ov.appendChild(cap);
    ov.appendChild(prev); ov.appendChild(next);
    // 点图片以外的任意处关闭（stage 空白区、top、cap 均可）
    stage.addEventListener('click', function(e){ if(e.target!==im) closeLightbox(); });
    cap.addEventListener('click', closeLightbox);
    top.addEventListener('click', function(e){ if(e.target===top) closeLightbox(); });
    document.body.appendChild(ov);
    LB={ov:ov, img:im, cap:cap, cnt:cnt, prev:prev, next:next};
  }
  // 按窗口可用空间等比缩放到最大（含放大），让图片尽量铺满、又不超出窗口
  function fitImage(g){
    var probe = new Image();
    probe.onload = function(){
      if(GAL[cur] !== g) return;  // 已翻到别张，别覆盖
      var w = probe.naturalWidth, h = probe.naturalHeight;
      if(!w || !h) return;
      var availW = (LB.stage.clientWidth || window.innerWidth) - 128;  // 左右各 64px 留给翻页箭头
      var availH = (LB.stage.clientHeight || window.innerHeight) - 24;
      var scale = Math.min(availW / w, availH / h);  // contain：不裁剪
      LB.img.style.width  = Math.max(1, Math.round(w * scale)) + 'px';
      LB.img.style.height = Math.max(1, Math.round(h * scale)) + 'px';
    };
    probe.src = g.src;
  }
  function show(i){
    if(!GAL.length) return;
    cur = (i + GAL.length) % GAL.length;
    var g = GAL[cur];
    LB.img.style.width = ''; LB.img.style.height = '';  // 先复位，避免沿用上一张尺寸
    LB.img.src = g.src;
    LB.img.alt = g.cap || '';
    LB.cnt.textContent = (cur+1) + ' / ' + GAL.length;
    LB.cap.textContent = g.cap || '';
    LB.cap.style.display = g.cap ? '' : 'none';
    var one = GAL.length <= 1;
    LB.prev.style.display = one ? 'none' : '';
    LB.next.style.display = one ? 'none' : '';
    fitImage(g);
  }
  window.addEventListener('resize', function(){
    if(LB && LB.ov.style.display !== 'none' && GAL[cur]) fitImage(GAL[cur]);
  });
  function step(d){ show(cur + d); }
  function openLightbox(i){
    if(!LB) buildLightbox();
    LB.ov.style.display='flex';
    document.body.style.overflow='hidden';
    var f=function(){ LB.ov.classList.add('lb-show'); };
    if(window.requestAnimationFrame) requestAnimationFrame(f); else f();
    show(i);
  }
  function closeLightbox(){
    if(!LB) return;
    LB.ov.classList.remove('lb-show');
    LB.ov.style.display='none';
    document.body.style.overflow='';
  }
  document.addEventListener('keydown', function(e){
    if(!LB || LB.ov.style.display==='none') return;
    if(e.key==='Escape') closeLightbox();
    else if(e.key==='ArrowLeft') step(-1);
    else if(e.key==='ArrowRight') step(1);
  });

  function enhanceImg(img){
    if(img.closest && img.closest('figure.fig')) return;
    // data-cap 显式指定图注（封面图填空串以不显示）；没写则回退到 title/alt
    var dc = img.getAttribute('data-cap');
    var cap = (dc !== null) ? dc : (img.getAttribute('title') || img.getAttribute('alt') || '');
    var parentFig = img.closest ? img.closest('figure') : null;
    if(parentFig && !parentFig.classList.contains('fig')){
      parentFig.classList.add('fig');
      var existingCaption = parentFig.querySelector('figcaption');
      if(existingCaption && !cap) cap = existingCaption.textContent || existingCaption.innerText || '';
    }
    if(!parentFig){
      var fig=document.createElement('figure'); fig.className='fig';
      img.parentNode.insertBefore(fig, img); fig.appendChild(img);
      if(cap && cap!=='图片'){
        var fc=document.createElement('figcaption');
        // 极客图注里用 <br> 或 [br] 分隔多行，转成真实换行显示
        fc.textContent = cap.replace(/<br\\s*\\/?>|\\[br\\]/gi, String.fromCharCode(10));
        fc.style.whiteSpace = 'pre-line';
        fig.appendChild(fc);
      }
    }
    // 包一层容器放「点击放大」角标
    var wrap=document.createElement('span'); wrap.className='imgwrap';
    img.parentNode.insertBefore(wrap, img); wrap.appendChild(img);
    var hint=document.createElement('span'); hint.className='imghint'; hint.textContent='点击放大';
    wrap.appendChild(hint);

    // 登记进本页画廊（alt="图片" 是极客的占位文字，不算图注）
    var g={src:img.getAttribute('src')||'', cap:(cap && cap!=='图片') ? cap : ''};
    var idx = GAL.push(g) - 1;
    img.addEventListener('click', function(e){
      e.preventDefault(); e.stopPropagation();
      openLightbox(idx);
    });
    // 图片被 <a> 包住时（极客的推广图/问卷图），拦截跳转，保证点击仍是放大预览
    var a = img.closest ? img.closest('a') : null;
    if(a) a.addEventListener('click', function(e){ e.preventDefault(); });
  }
  var pres=document.querySelectorAll('.content pre');
  for(var i=0;i<pres.length;i++) enhanceCode(pres[i]);
  // 封面图在画廊第一位，其次是正文图片（阅读顺序）
  var imgs=document.querySelectorAll('.cover img, .content img');
  for(var j=0;j<imgs.length;j++) enhanceImg(imgs[j]);
  // 倍速：点当前倍速按钮展开菜单，选一项后设置同一条里的 audio / video 的 playbackRate
  var rateBtns = document.querySelectorAll('.rate-btn');
  for(var rb=0; rb<rateBtns.length; rb++){
    rateBtns[rb].addEventListener('click', function(e){
      e.stopPropagation();
      var box = this.parentNode;                 // .rate-wrap
      var menu = box.querySelector('.rate-menu');
      var willOpen = !menu.classList.contains('open');
      // 先关掉所有菜单（合成阅读器一页有多篇音视频）
      var allMenu = document.querySelectorAll('.rate-menu');
      for(var m=0;m<allMenu.length;m++) allMenu[m].classList.remove('open');
      if(willOpen) menu.classList.add('open');
    });
  }
  var rateItems = document.querySelectorAll('.rate-menu button');
  for(var ri=0; ri<rateItems.length; ri++){
    rateItems[ri].addEventListener('click', function(e){
      e.stopPropagation();
      var rate = this.getAttribute('data-rate');
      var box = this.closest('.audio, .video');
      var media = box ? box.querySelector('audio, video') : null;
      if(media){ try{ media.playbackRate = parseFloat(rate); }catch(err){} }
      var menu = this.parentNode;
      var items = menu.querySelectorAll('button');
      for(var k=0;k<items.length;k++) items[k].classList.remove('active');
      this.classList.add('active');
      var wrap = menu.parentNode;                  // .rate-wrap
      var btn = wrap.querySelector('.rate-btn');
      if(btn) btn.textContent = (rate==='1' ? '1.0' : rate) + 'x';
      menu.classList.remove('open');
    });
  }
  document.addEventListener('click', function(){
    var ms = document.querySelectorAll('.rate-menu.open');
    for(var q=0;q<ms.length;q++) ms[q].classList.remove('open');
  });
  // 视频字幕：字幕内容以 JSON 内嵌在 .vsub-data 里（离线、file:// 打开也能用）。
  // 运行时拼成 WebVTT 文本走 Blob URL 挂到 <video> 上——这样是浏览器原生字幕轨，
  // 全屏时也能显示，且能用 ::cue 改样式；按钮在多语言之间循环切换（关 -> 中 -> 英 -> 关）。
  function vttTime(sec){
    var h = Math.floor(sec/3600), m = Math.floor((sec%3600)/60), s = sec%60;
    function p(n,w){ n = String(n); while(n.length < (w||2)) n = '0'+n; return n; }
    return p(h)+':'+p(m)+':'+(s<10?'0':'')+s.toFixed(3);
  }
  var vboxes = document.querySelectorAll('.video');
  for(var vi=0; vi<vboxes.length; vi++){
    (function(box){
      var v = box.querySelector('video');
      var data = box.querySelector('.vsub-data');
      var btn = box.querySelector('.vsub-btn');
      if(!v || !data) return;
      var payload = null;
      try{ payload = JSON.parse(data.textContent || '{}'); }catch(e){ payload = null; }
      var tracks = (payload && payload.tracks) || [];
      if(!tracks.length) return;
      var els = [];
      for(var ti=0; ti<tracks.length; ti++){
        var t = tracks[ti], lines = ['WEBVTT', ''];
        for(var ci=0; ci<t.cues.length; ci++){
          var cue = t.cues[ci];
          lines.push(ci+1);
          lines.push(vttTime(cue[0]) + ' --> ' + vttTime(cue[1]));
          lines.push(cue[2]);
          lines.push('');
        }
        var tr = document.createElement('track');
        tr.kind = 'subtitles';
        tr.label = t.label || ('字幕' + (ti+1));
        tr.srclang = t.lang || 'zh';
        tr.src = URL.createObjectURL(new Blob([lines.join(String.fromCharCode(10))],
                                              {type:'text/vtt'}));
        v.appendChild(tr);
        els.push(tr);
      }
      var cur = (payload && payload.default_on) ? 1 : 0;   // 0=关；i=显示第 i 条字幕轨
      function apply(){
        for(var i=0;i<v.textTracks.length;i++){
          try{ v.textTracks[i].mode = (cur === i+1) ? 'showing' : 'hidden'; }catch(e){}
        }
        if(btn){
          var label = cur > 0 ? (tracks[cur-1].short || tracks[cur-1].label || ('字幕' + cur)) : '关';
          btn.textContent = '字幕 ' + label;
          btn.classList.toggle('off', cur === 0);
        }
      }
      if(btn){
        btn.addEventListener('click', function(){
          cur = (cur + 1) % (tracks.length + 1);
          apply();
        });
      }
      apply();
    })(vboxes[vi]);
  }
  // 同一页只允许一个音视频在播：任一媒体开始播放时，暂停其它的。
  // （合成阅读器里一页含几十讲的音频，不互斥就会出现两篇同时出声。）
  document.addEventListener('play', function(e){
    var el = e.target;
    if(!el || (el.tagName !== 'AUDIO' && el.tagName !== 'VIDEO')) return;
    var all = document.querySelectorAll('audio, video');
    for(var i=0;i<all.length;i++){
      if(all[i] !== el && !all[i].paused){
        try{ all[i].pause(); }catch(err){}
      }
    }
  }, true);
  // 评论区「最新 / 精选」切换
  var cmtTabs = document.querySelectorAll('.comments-tabs .tab');
  for(var t=0; t<cmtTabs.length; t++){
    cmtTabs[t].addEventListener('click', function(){
      for(var k=0; k<cmtTabs.length; k++) cmtTabs[k].classList.remove('active');
      this.classList.add('active');
      var which = this.getAttribute('data-tab');
      var latest = document.getElementById('cmt-latest');
      var essence = document.getElementById('cmt-essence');
      if(latest) latest.style.display = (which==='latest') ? '' : 'none';
      if(essence) essence.style.display = (which==='essence') ? '' : 'none';
    });
  }
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 章节名映射：chapter_id -> 「篇名」。
# 极客接口只给 chapter_id、不给章节名，目录分组全靠这张表。
#   - 内置已核实课程的映射（key 为课程 id，value 为 chapter_id -> 篇名）
#   - 可在包目录放 chapter_names.json 覆盖/扩充（结构同下），新增课程无需改代码
#   - 查不到的 chapter_id 由渲染层按「第 N 部分」兜底
# ---------------------------------------------------------------------------
_BUILTIN_CHAPTER_NAMES = {
    # LangChain实战课（100617601）：已按接口 7 个 chapter_id 与浏览器目录逐条核对
    "100617601": {
        "3423": "开篇词",
        "3424": "启程篇",
        "3426": "基础篇",
        "3487": "应用篇",
        "3766": "实战篇",
        "3769": "结束语&结课测试",
        "3842": "加餐分享",
    },
}


def _load_chapter_names():
    """加载章节名映射：内置表为底，外部 chapter_names.json 覆盖/扩充。"""
    result = {cid: dict(m) for cid, m in _BUILTIN_CHAPTER_NAMES.items()}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'chapter_names.json')
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as f:
                extra = json.load(f)
            for cid, m in (extra or {}).items():
                result.setdefault(str(cid), {}).update(
                    {str(k): str(v) for k, v in (m or {}).items()})
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 chapter_names.json 失败，仅用内置章节映射：%s", exc)
    return result


def _safe_filename(name):
    """文件名里不能出现 Windows 非法字符，做最小替换；同时避免和原标题符号撞车。

    Windows 保留字符: \\ / : * ? " < > |
    用对应的全角字符替换，既保留可读性，又避免和原标题里的符号混淆。
    spider 与本模块共用此函数，改这里两边同步生效。
    """
    repl = {
        '\\': '＼',   # 全角反斜杠
        '/': '／',    # 全角斜杠（标题里 I/O、Llama2/ChatGLM、/Command 等会触发幽灵目录）
        ':': '：',
        '*': '＊',
        '?': '？',
        '"': '＂',    # 全角双引号
        '<': '＜',
        '>': '＞',
        '|': '丨',
    }
    for bad, good in repl.items():
        name = name.replace(bad, good)
    return name


_ICON_COMMENT = '<svg viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>'
_ICON_LIKE = '<svg viewBox="0 0 24 24"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3zM7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/></svg>'


def _ts_to_date(ts):
    """把秒级时间戳转成 YYYY-MM-DD。"""
    if not ts:
        return ''
    try:
        return datetime.fromtimestamp(int(ts)).strftime('%Y-%m-%d')
    except (TypeError, ValueError, OSError):
        return ''


# 裸链接匹配：不含空白、< > 以及中文字符（URL 里的中文是 %XX 编码，不会是裸中文）
_URL_RE = re.compile(r'https?://[^\s<>\u4e00-\u9fff]+')


def _linkify(match):
    """把匹配到的裸 URL 包成可点击的 <a>，并剥离结尾常见中英文标点。"""
    url = match.group(0)
    trail = ''
    while url and url[-1] in '.,;:!?。，；：！？、）、】)':
        trail = url[-1] + trail
        url = url[:-1]
    return '<a href="{}" target="_blank" rel="noopener">{}</a>{}'.format(url, url, trail)


def _comment_text_to_html(text):
    """评论内容转 HTML。

    极客返回的评论内容里，/ ' " 等字符已被 HTML 实体化（如 &#47; &#39;），
    若直接 html.escape() 会二次转义成 &amp;#47; 导致链接乱码。
    因此先 unescape 还原真实字符，再 escape 防 XSS，最后换行转 <br>，
    并顺手把裸链接转成可点击 <a>（贴近原网页评论区体验）。
    """
    if text is None:
        return ''
    text = html.unescape(str(text))   # &#47; -> / ， &#39; -> ' ， &quot; -> "
    text = html.escape(text)          # 重新转义防注入（/ 不需要转义，保持不变）
    text = _URL_RE.sub(_linkify, text)
    # 极客接口里换行就是字面 \n（JSON 字符串），直接用换行符切分
    return '<br>'.join(text.splitlines())


def _render_comments(comments_data, comments_essence=None):
    """把 /serv/v4/comment/list 的 data 渲染成评论区 HTML（含「最新/精选」切换）。"""

    def _list_html(data, empty_hint):
        if not data:
            return '<div class="comment-empty">{}</div>'.format(empty_hint)
        comment_list = data if isinstance(data, list) else data.get('list', [])
        if not comment_list:
            return '<div class="comment-empty">{}</div>'.format(empty_hint)

        items = []
        for c in comment_list:
            author = html.escape(c.get('user_name', '') or '')
            avatar = html.escape(c.get('user_header', '') or '')
            content = _comment_text_to_html(c.get('comment_content', ''))
            date_str = _ts_to_date(c.get('comment_ctime'))
            ip = html.escape(c.get('ip_address', '') or '')
            likes = c.get('like_count', 0) or 0
            discussions = c.get('discussion_count', 0) or 0

            # 作者回复（replies 里可能有多条，全部显示）
            replies = c.get('replies') or []
            reply_html = ''
            for reply in replies:
                reply_user = html.escape(reply.get('user_name', '作者回复'))
                reply_content = _comment_text_to_html(reply.get('content', ''))
                reply_html += (
                    '<div class="comment-reply">'
                    '<span class="comment-reply-label">{}:</span>'
                    '{}'
                    '</div>'
                ).format(reply_user, reply_content)

            item_html = (
                '<div class="comment-item">'
                '  <img class="comment-avatar" src="{}" alt="{}" loading="lazy">'
                '  <div class="comment-body">'
                '    <div class="comment-author">{}</div>'
                '    <div class="comment-text">{}</div>'
                '    {}'
                '    <div class="comment-meta">'
                '      <span>{}</span>'
                '      {}'
                '      <span class="comment-actions">'
                '        <span class="comment-action">{}{}</span>'
                '        <span class="comment-action">{}{}</span>'
                '      </span>'
                '    </div>'
                '  </div>'
                '</div>'
            ).format(
                avatar, author, author, content, reply_html, date_str,
                '<span class="sep">|</span><span>归属地：{}</span>'.format(ip) if ip else '',
                _ICON_COMMENT, discussions, _ICON_LIKE, likes
            )
            items.append(item_html)
        return '\n'.join(items)

    latest_html = _list_html(comments_data, '暂无评论')
    essence_html = _list_html(comments_essence, '暂无精选评论')

    # 总数用「最新」列表的 count（找不到就用列表长度兜底）
    page = comments_data.get('page', {}) if isinstance(comments_data, dict) else {}
    total = page.get('count', 0)
    if not total:
        latest_list = (comments_data if isinstance(comments_data, list)
                       else (comments_data or {}).get('list', []))
        total = len(latest_list)

    return (
        '<section class="comments-section">'
        '  <div class="comments-header">'
        '    <div class="comments-title">全部留言(__TOTAL__)</div>'
        '    <div class="comments-tabs">'
        '      <span class="tab" data-tab="latest">最新</span>'
        '      <span class="tab active" data-tab="essence">精选</span>'
        '    </div>'
        '  </div>'
        '  <div class="comment-list" id="cmt-latest" style="display:none;">'
        + latest_html +
        '  </div>'
        '  <div class="comment-list" id="cmt-essence">'
        + essence_html +
        '  </div>'
        '</section>'
    ).replace('__TOTAL__', str(total))


def _render_course_body(item):
    """拼「课程介绍.html」的正文：副标题 / 元信息 / 讲师 / 封面 / 介绍 / 目录图。

    字段来自 POST /serv/v1/column/intro 的 data（column_intro 本身已是富文本 HTML，
    内含「你将获得」「讲师介绍」「课程介绍」等小节，直接嵌入即可）。
    """
    parts = []

    subtitle = (item.get('course_subtitle') or '').strip()
    if subtitle:
        parts.append(f'<p class="course-sub">{html.escape(subtitle)}</p>')

    # 元信息行：讲师 / 篇数（有就显示，没有就整行省略）
    metas = []
    if item.get('course_author_name'):
        metas.append('讲师：<b>{}</b>'.format(html.escape(str(item['course_author_name']))))
    if item.get('course_article_count'):
        metas.append('共 <b>{}</b> 篇'.format(item['course_article_count']))
    if metas:
        parts.append('<div class="course-meta">{}</div>'.format('　·　'.join(metas)))

    # 讲师卡片
    if item.get('course_author_name') and item.get('course_author_intro'):
        parts.append(
            '<div class="course-author">'
            + (f'<img src="{item["course_author_header"]}" alt="{html.escape(str(item["course_author_name"]))}">'
               if item.get('course_author_header') else '')
            + '<div><div class="who">{}</div><div class="bio">{}</div></div>'
            .format(html.escape(str(item['course_author_name'])),
                    html.escape(str(item['course_author_intro'])))
            + '</div>'
        )

    # 封面
    if item.get('course_poster'):
        parts.append(f'<img class="course-poster" src="{item["course_poster"]}" alt="课程封面">')

    # 介绍正文（接口返回的富文本）
    if item.get('course_description'):
        parts.append(str(item['course_description']))
    else:
        # 接口无介绍数据（如免费公开课）：用已有元信息拼一段自然说明，不显示生硬占位
        sub = (item.get('course_subtitle') or '').strip()
        author = (item.get('course_author_name') or '').strip()
        count = item.get('course_article_count')
        bits = []
        if sub:
            bits.append(f'本课程为「{html.escape(sub)}」，由极客时间出品。')
        if author:
            bits.append(f'讲师：{html.escape(author)}。')
        if count:
            bits.append(f'共 {count} 讲。')
        if not bits:
            bits.append('该课程暂未提供文字介绍，可直接查看下方目录与各讲内容。')
        parts.append('<p class="course-intro-fallback">{}</p>'.format(''.join(bits)))

    # 课程目录图
    if item.get('course_catalog_pic_url'):
        parts.append('<h3 class="course-h3">课程目录</h3>')
        parts.append(f'<img src="{item["course_catalog_pic_url"]}" alt="课程目录">')

    return '\n'.join(parts)


def _fmt_audio_size(size_bytes):
    """把音频字节数格式化成人类可读的大小（如 5.16 MB）。"""
    try:
        n = int(size_bytes)
    except (TypeError, ValueError):
        return ''
    if n <= 0:
        return ''
    mb = n / (1024 * 1024)
    if mb >= 1:
        return f'{mb:.2f} MB'
    return f'{n / 1024:.0f} KB'


_VTT_TS_RE = re.compile(
    r'((?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3})')


def _vtt_seconds(stamp):
    """把 VTT 时间戳（[HH:]MM:SS.mmm）转成秒。"""
    stamp = stamp.replace(',', '.')
    parts = stamp.split(':')
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    return sec


def _parse_vtt(text):
    """把 WebVTT 解析成 [[start, end, text], ...]（秒 / 秒 / 纯文本）。"""
    cues = []
    for block in re.split(r'\r?\n\s*\r?\n', text or ''):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        idx = next((i for i, ln in enumerate(lines) if '-->' in ln), None)
        if idx is None:
            continue
        m = _VTT_TS_RE.search(lines[idx])
        if not m:
            continue
        start, end = _vtt_seconds(m.group(1)), _vtt_seconds(m.group(2))
        body = ' '.join(lines[idx + 1:]).strip()
        body = re.sub(r'<[^>]+>', '', body)          # 去掉 <c>/<i>/<v> 等内联标签
        body = html.unescape(body).replace('\u200b', '').strip()
        if body and end > start:
            cues.append([round(start, 3), round(end, 3), body])
    return cues


def _sub_label(sub):
    """给一条字幕轨起个短名字：cn/zh -> 中文，en -> EN，其余用接口给的 name。"""
    lang = (sub.get('lang') or '').lower()
    if lang.startswith(('cn', 'zh', 'chi')):
        return '中文', '中'
    if lang.startswith(('en', 'eng')):
        return 'EN', 'EN'
    name = os.path.splitext(sub.get('name') or '')[0].strip()
    return (name or '字幕'), (name or '字幕')[:4]


def _render_video_block(video_rel_path, subtitles=None, default_on=True):
    """视频块：<video> + 工具条（字幕开关 / 倍速）+ 内嵌字幕数据。

    字幕不写成 <track src="xxx.vtt">：本地双击 HTML 是 file:// 协议，浏览器会以
    跨源为由拒绝加载同目录的 .vtt，字幕会静默失效。改成把 cue 数据内嵌进页面，
    运行时用 Blob URL 生成字幕轨，file:// 下同样可用（全屏也能显示）。
    """
    rates = ['0.75', '1', '1.25', '1.5', '2']
    rate_menu = ''.join(
        f'<button type="button" data-rate="{r}"'
        f'{" class=\"active\"" if r == "1" else ""}>{r}x</button>' for r in rates)
    tracks_payload = []
    for sub in (subtitles or []):
        cues = sub.get('cues') or []
        if not cues:
            continue
        label, short = _sub_label(sub)
        tracks_payload.append({'label': label, 'short': short,
                               'lang': sub.get('lang') or 'zh', 'cues': cues})

    sub_btn = ''
    data_script = ''
    if tracks_payload:
        payload = json.dumps({'tracks': tracks_payload, 'default_on': bool(default_on)},
                             ensure_ascii=False,
                             separators=(',', ':')).replace('</', '<\\/')
        sub_btn = ('<button type="button" class="vsub-btn off" '
                   'title="开关字幕">字幕 关</button>')
        data_script = (f'<script type="application/json" class="vsub-data">'
                       f'{payload}</script>')
    return (
        '<div class="video">\n'
        '  <h3>视频</h3>\n'
        f'  <video controls preload="none" src="{html.escape(str(video_rel_path), quote=True)}"></video>\n'
        '  <div class="vbar">\n'
        f'    {sub_btn}\n'
        '    <div class="rate-wrap">\n'
        '      <button type="button" class="rate-btn" title="播放速度">1.0x</button>\n'
        f'      <div class="rate-menu">{rate_menu}</div>\n'
        '    </div>\n'
        '  </div>\n'
        f'  {data_script}\n'
        '</div>'
    )


def _render_html(course_name, title, body_html, audio_rel_path=None, video_rel_path=None,
                 comments_html='', cover_url=None, course_id='', chapter_id='',
                 audio_dubber='', audio_size=0, audio_time='', video_subtitles=None,
                 video_subtitle_on=True):
    cover_block = ""
    if cover_url:
        # 封面图也带 data-cap，纳入正文同一个灯箱画廊（点击可放大、左右翻页）
        cover_block = (
            '<figure class="cover">'
            f'<img src="{html.escape(str(cover_url), quote=True)}" alt="封面图" data-cap="">'
            '</figure>'
        )
    audio_block = ""
    if audio_rel_path:
        # 元信息：讲述 / 大小 / 时长（接口早有数据，只是旧版没渲染）
        meta_bits = []
        if audio_dubber:
            meta_bits.append(
                f'<span class="au-field"><span class="au-label">讲述</span> '
                f'<span class="au-val">{html.escape(str(audio_dubber))}</span></span>')
        size_str = _fmt_audio_size(audio_size)
        if size_str:
            meta_bits.append(
                f'<span class="au-field"><span class="au-label">大小</span> '
                f'<span class="au-val">{size_str}</span></span>')
        if audio_time:
            meta_bits.append(
                f'<span class="au-field"><span class="au-label">时长</span> '
                f'<span class="au-val">{html.escape(str(audio_time))}</span></span>')
        # 分隔符用 CSS 伪元素挂在每项前面（第一项不显示），窄屏换行也不会留下孤立的点
        meta_html = '<div class="audio-meta">' + ''.join(meta_bits) + '</div>' if meta_bits else ''
        # 倍速菜单：点当前倍速展开，选一项后由 JS 设置 audio.playbackRate
        rates = ['0.75', '1', '1.25', '1.5', '2']
        rate_menu = ''.join(
            f'<button type="button" data-rate="{r}"'
            f'{" class=\"active\"" if r == "1" else ""}>{r}x</button>' for r in rates)
        audio_block = (
            '<div class="audio">\n'
            f'  {meta_html}\n'
            '  <div class="audio-player">\n'
            f'    <audio controls preload="none" src="{html.escape(str(audio_rel_path), quote=True)}"></audio>\n'
            '    <div class="rate-wrap">\n'
            '      <button type="button" class="rate-btn" title="播放语速">1.0x</button>\n'
            f'      <div class="rate-menu">{rate_menu}</div>\n'
            '    </div>\n'
            '  </div>\n'
            '</div>'
        )
    video_block = ""
    if video_rel_path:
        video_block = _render_video_block(video_rel_path, video_subtitles, video_subtitle_on)
    return (_HTML_TEMPLATE
            .replace("__COURSE__", html.escape(course_name or ""))
            .replace("__TITLE__", html.escape(title or ""))
            .replace("__COURSE_ID__", html.escape(str(course_id or ""), quote=True))
            .replace("__CHAPTER_ID__", html.escape(str(chapter_id or ""), quote=True))
            .replace("__COVER__", cover_block)
            .replace("__BODY__", body_html or "")
            .replace("__AUDIO__", audio_block)
            .replace("__VIDEO__", video_block)
            .replace("__COMMENTS__", comments_html))


# ---------------------------------------------------------------------------
# 课程阅读器：把一门课的所有讲渲染成「左目录 + 右正文」单页 HTML。
# ArticlePipeline 在爬完一门课后用它直接产出 <课程名>.html（每门课一个文档）。
# ---------------------------------------------------------------------------
_COURSE_LAYOUT_CSS = """
/* ===== 极客时间风：左目录 + 右正文 ===== */
body{margin:0;}
.oc-shell{display:flex;min-height:100vh;background:#fafafa;}
.sidebar{
  width:320px;flex:0 0 320px;background:#fff;border-right:1px solid #f0f0f0;
  height:100vh;position:sticky;top:0;overflow-y:auto;display:flex;flex-direction:column;
}
.sb-head{padding:22px 20px 14px;border-bottom:1px solid #f0f0f0;}
.sb-course{font-size:20px;font-weight:700;color:#1a1a1a;line-height:1.4;margin-bottom:6px;}
.sb-meta{font-size:13px;color:#999;}
.sb-search{margin:14px 16px 4px;padding:9px 14px;border:1px solid #eee;border-radius:8px;
  background:#f5f6f7;font-size:14px;color:#333;outline:none;transition:border-color .15s;}
.sb-search:focus{border-color:#FF6A00;}
.sb-catalog-title{display:flex;align-items:center;gap:8px;padding:14px 20px 8px;
  font-size:15px;font-weight:700;color:#1a1a1a;}
.sb-catalog-title::before{content:'';width:4px;height:16px;background:#FF6A00;border-radius:2px;}
.sb-catalog-title .cnt{margin-left:auto;font-weight:400;font-size:12px;color:#999;}
.sb-list{list-style:none;margin:0;padding:0 0 48px;}
/* 章节分组头：可折叠，带讲数 */
.sb-chapter{margin:6px 0 0;}
.sb-chapter-hd{display:flex;align-items:center;gap:8px;width:100%;padding:11px 18px;
  background:#f7f8fa;border:none;border-left:3px solid transparent;cursor:pointer;
  font-size:14px;font-weight:700;color:#222;text-align:left;line-height:1.4;}
.sb-chapter-hd:hover{background:#f0f1f3;}
.sb-chapter-hd .arrow{font-size:11px;color:#999;transition:transform .15s;flex-shrink:0;}
.sb-chapter.collapsed .sb-chapter-hd .arrow{transform:rotate(-90deg);}
.sb-chapter-hd .ch-name{flex:1;min-width:0;}
.sb-chapter-hd .ch-cnt{font-weight:400;font-size:12px;color:#999;flex-shrink:0;}
.sb-chapter-body{list-style:none;margin:0;padding:0;}
.sb-chapter.collapsed .sb-chapter-body{display:none;}
.sb-item{display:flex;align-items:flex-start;gap:10px;padding:11px 18px 11px 30px;cursor:pointer;
  font-size:14px;color:#333;line-height:1.5;border-left:3px solid transparent;}
.sb-item:hover{background:#fafafa;}
.sb-item .n{color:#b0b0b0;font-size:13px;flex-shrink:0;min-width:2em;text-align:right;line-height:1.5;}
.sb-item .t{flex:1;min-width:0;}
.sb-item.active{color:#FF6A00;border-left-color:#FF6A00;background:#fff7f0;font-weight:600;}
.sb-item.active .n{color:#FF6A00;}
/* 课程介绍单列一项 */
.sb-intro .sb-item{padding-left:18px;font-weight:600;}
.main{flex:1;min-width:0;padding:40px 40px 96px;}
/* 正文两侧的翻页按钮：固定垂直居中，紧贴正文栏两侧（仿极客时间）。
   位置必须按正文栏算，不能贴视口边：正文栏 max-width:860 在 .main 内居中，
   面板左边缘 = 320(侧栏) + max(40, (100vw - 320 - 860)/2)，
   按钮再往外只留 8px 间隙；窗口太窄时退回 max() 的保底值，避免跑到屏幕外。 */
.page-turn{position:fixed;top:50%;transform:translateY(-50%);z-index:40;
  width:38px;height:38px;border-radius:50%;border:1px solid rgba(0,0,0,.06);
  background:rgba(255,255,255,.92);box-shadow:0 2px 12px rgba(0,0,0,.1);
  color:#9a9a9a;font-size:23px;line-height:1;cursor:pointer;user-select:none;
  display:flex;align-items:center;justify-content:center;
  transition:background .15s,color .15s,box-shadow .15s,opacity .15s;}
.page-turn:hover{background:#fff;color:#FF6A00;box-shadow:0 3px 16px rgba(0,0,0,.16);}
.page-turn:disabled{opacity:.28;cursor:default;box-shadow:none;}
.page-turn:disabled:hover{background:rgba(255,255,255,.92);color:#9a9a9a;box-shadow:none;}
.page-turn.prev{
  left:max(324px, calc((100vw - 1180px)/2 + 274px));
}
.page-turn.next{
  right:max(20px, calc((100vw - 1180px)/2 - 46px));
}
.lecture-panel{
  --bg:#fff;--text:#1f2328;--muted:#8a8a8a;--code-bg:#f6f8fa;
  --border:#e5e5e5;--accent:#FF6A00;
  background:#fff;border-radius:12px;max-width:860px;margin:0 auto;
  padding:44px 52px 64px;box-shadow:0 1px 2px rgba(0,0,0,.05);color:#1f2328;
}
.lp-title{font-size:30px;font-weight:700;line-height:1.45;color:#1a1a1a;margin:0 0 22px;}
.lp-title a{color:inherit;text-decoration:none;}
.lecture-panel .cover{margin:0 0 26px;text-align:center;}
.lecture-panel .cover img{max-width:100%;width:100%;height:auto;display:block;margin:0 auto;
  border:1px solid #e5e5e5;border-radius:8px;cursor:zoom-in;}
[hidden]{display:none !important;}
"""

_COURSE_LAYOUT_JS = """<script>
(function(){
  var items = document.querySelectorAll('.sb-item');
  var panels = document.querySelectorAll('.lecture-panel');
  var prevBtn = document.querySelector('.page-turn.prev');
  var nextBtn = document.querySelector('.page-turn.next');
  var cur = 0;

  // 目录项与正文面板的对应一律走 data-idx，不能依赖 DOM 下标。
  // 目录按章节分组渲染，同一 chapter_id 的讲会被排在一起，顺序未必等于正文
  // 面板（按接口返回顺序）的顺序。早期版本用同一个下标同时索引两边，遇到这种
  // 课就整体错位一格：点「【直播回放】」显示的反而是「01｜xxx」的内容。
  function itemByIdx(k){
    for(var i=0;i<items.length;i++){
      if(items[i].getAttribute('data-idx') === String(k)) return items[i];
    }
    return null;
  }
  function titleOf(i){
    var it = itemByIdx(i);
    var t = it ? it.querySelector('.t') : null;
    return t ? t.textContent.trim() : '';
  }
  // 切讲时把所有音视频停掉：面板只是被 hidden（display:none），
  // 并不会自动暂停播放，不显式 pause 就会「翻到下一篇，上一篇还在响」。
  function stopAllMedia(except){
    var ms = document.querySelectorAll('audio, video');
    for(var i=0;i<ms.length;i++){
      if(except && ms[i] === except) continue;
      try{ ms[i].pause(); }catch(e){}
    }
  }
  function show(idx){
    idx = Math.max(0, Math.min(panels.length - 1, idx));
    cur = idx;
    stopAllMedia(null);                 // 换讲先停播，避免上一篇的声音跟过来
    for(var i=0;i<panels.length;i++)
      panels[i].hidden = (panels[i].getAttribute('data-idx') !== String(idx));
    for(var j=0;j<items.length;j++)
      items[j].classList.toggle('active', items[j].getAttribute('data-idx') === String(idx));
    // 侧边翻页按钮：到头置灰，tooltip 显示目标讲标题
    if(prevBtn){
      prevBtn.disabled = (idx === 0);
      prevBtn.title = idx > 0 ? ('上一篇：' + titleOf(idx - 1)) : '已经是第一篇';
    }
    if(nextBtn){
      nextBtn.disabled = (idx === panels.length - 1);
      nextBtn.title = idx < panels.length - 1 ? ('下一篇：' + titleOf(idx + 1)) : '已经是最后一篇';
    }
    var curItem = itemByIdx(idx);
    if(curItem) curItem.scrollIntoView({block:'nearest'});
    window.scrollTo(0, 0);
  }

  for(var k=0;k<items.length;k++){
    (function(el){ el.addEventListener('click', function(){ show(+el.getAttribute('data-idx')); }); })(items[k]);
  }
  if(prevBtn) prevBtn.addEventListener('click', function(){ show(cur - 1); });
  if(nextBtn) nextBtn.addEventListener('click', function(){ show(cur + 1); });

  // 章节头点击折叠/展开
  var chHds = document.querySelectorAll('.sb-chapter-hd');
  for(var c=0;c<chHds.length;c++){
    chHds[c].addEventListener('click', function(){
      this.parentNode.classList.toggle('collapsed');
    });
  }

  var sb = document.querySelector('.sb-search');
  if(sb){
    sb.addEventListener('input', function(){
      var q = sb.value.trim().toLowerCase();
      for(var m=0;m<items.length;m++){
        var t = items[m].textContent.toLowerCase();
        items[m].style.display = (q === '' || t.indexOf(q) >= 0) ? '' : 'none';
      }
      // 搜索时：章节组里有命中项的就展开并显示，否则整组隐藏
      var chapters = document.querySelectorAll('.sb-chapter');
      for(var g=0;g<chapters.length;g++){
        var vis = chapters[g].querySelectorAll('.sb-item:not([style*="display: none"])');
        chapters[g].style.display = vis.length ? '' : 'none';
        if(q !== '' && vis.length) chapters[g].classList.remove('collapsed');
      }
    });
  }

  document.addEventListener('keydown', function(e){
    if(e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA')) return;
    if(e.key === 'ArrowLeft') show(cur - 1);
    else if(e.key === 'ArrowRight') show(cur + 1);
  });

  show(0);
})();
</script>"""


def _fix_comment_ids(comments_html):
    """评论区 id 改成 class，避免多讲合并后撞 ID（配合按作用域的切换脚本）。"""
    comments_html = comments_html.replace(
        'class="comment-list" id="cmt-latest"',
        'class="comment-list cmt-latest"')
    comments_html = comments_html.replace(
        'class="comment-list" id="cmt-essence"',
        'class="comment-list cmt-essence"')
    return comments_html


def _lecture_sort_key(name):
    """给讲名排序：数字前缀优先，开篇词最前，加餐居中，结束语/结课最后。"""
    m = re.match(r'^(\d+)', name)
    if m:
        return (0, int(m.group(1)), name)
    if name.startswith('开篇词'):
        return (0, -1, name)
    if name.startswith(('结束语', '结课')):
        return (0, 10000, name)
    if '加餐' in name:
        return (0, 5000, name)
    return (0, 9000, name)


def _course_enhance_script():
    """抽出 _HTML_TEMPLATE 末尾的增强脚本，并把评论区切换改成按 .comments-section 作用域。"""
    m = re.search(r'<script>\s*\(function\(\)\{.*?\}\)\(\);\s*</script>',
                  _HTML_TEMPLATE, re.S)
    if not m:
        raise RuntimeError('模板里没找到增强 <script> 块')
    js = m.group(0)

    old = ("for(var k=0; k<cmtTabs.length; k++) cmtTabs[k].classList.remove('active');\n"
           "      this.classList.add('active');\n"
           "      var which = this.getAttribute('data-tab');\n"
           "      var latest = document.getElementById('cmt-latest');\n"
           "      var essence = document.getElementById('cmt-essence');\n"
           "      if(latest) latest.style.display = (which==='latest') ? '' : 'none';\n"
           "      if(essence) essence.style.display = (which==='essence') ? '' : 'none';")
    new = ("var sec = this.closest('.comments-section');\n"
           "      if(!sec) return;\n"
           "      var tabs = sec.querySelectorAll('.comments-tabs .tab');\n"
           "      for(var k=0; k<tabs.length; k++) tabs[k].classList.remove('active');\n"
           "      this.classList.add('active');\n"
           "      var which = this.getAttribute('data-tab');\n"
           "      var latest = sec.querySelector('.cmt-latest');\n"
           "      var essence = sec.querySelector('.cmt-essence');\n"
           "      if(latest) latest.style.display = (which==='latest') ? '' : 'none';\n"
           "      if(essence) essence.style.display = (which==='essence') ? '' : 'none';")
    if old not in js:
        raise RuntimeError('评论区切换脚本结构变了，请人工核对 _HTML_TEMPLATE')
    return js.replace(old, new)


def _render_course_reader(course_name, lectures):
    """把一门课的讲列表渲染成「左目录（按章节分组）+ 右正文」单页。

    lectures: 有序 list of dict，每项含 title / chapter_id / cover / audio / video /
              content / comments（除 chapter_id 外均为完整 HTML 片段）。
    目录 li 的 data-idx 与 lectures 索引严格一致，面板按同一索引显示。
    """
    head = re.search(r'<head>.*?</head>', _HTML_TEMPLATE, re.S).group(0)
    head = re.sub(r'<title>.*?</title>', '', head, flags=re.S)
    head = head.replace(
        '</head>',
        '<title>{}</title>\n<style>{}</style></head>'.format(html.escape(course_name), _COURSE_LAYOUT_CSS))

    hljs = '<script src="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/highlight.min.js"></script>'
    enhance = _course_enhance_script()

    # 课程 id 取第一讲携带的，用于查章节名映射
    course_id = next((l.get('course_id', '') for l in lectures if l.get('course_id')), '')
    ch_names = _load_chapter_names().get(str(course_id), {})

    def item_li(i, lec):
        title = lec['title']
        # 把标题里的「01｜xxx」数字前缀抽到序号列，剩余部分才是标题，避免「01 01｜」重复
        num = re.match(r'^(\d+)\s*[｜|]\s*(.*)$', title)
        if num:
            num_html = f'<span class="n">{num.group(1)}</span>'
            rest = num.group(2)
        else:
            num_html = '<span class="n"></span>'
            rest = title
        return (f'<li class="sb-item" data-idx="{i}">{num_html}'
                f'<span class="t">{html.escape(rest)}</span></li>')

    # ---- 左侧目录：按 chapter_id 分组 ----
    # 只合并「连续出现」的同章节，绝不把后面的讲拽回前面的组。
    # 早期版本用 group_index 做全局归并，于是「【直播回放】」这种 chapter_id
    # 挂在开篇词章节下、实际排在最后一篇的小节，被塞回「第 1 部分」，
    # 目录顺序变成 [0,1,15,2,3,...]，与正文面板顺序 [0,1,2,...] 错位一格。
    groups = []       # [(chapter_id, [idx, ...])]，顺序与 lectures 严格一致
    last_cid = None
    for i, lec in enumerate(lectures):
        cid = lec.get('chapter_id', '') or ''
        if not groups or cid != last_cid:
            groups.append((cid, []))
            last_cid = cid
        groups[-1][1].append(i)

    sidebar_chunks = []
    fallback_no = 0
    for cid, idxs in groups:
        if not cid:
            # 课程介绍（无章节）：单列置顶，不做成可折叠章节
            sidebar_chunks.append('<li class="sb-intro">' + '\n'.join(item_li(i, lectures[i]) for i in idxs) + '</li>')
            continue
        name = ch_names.get(str(cid), '')
        if not name:
            fallback_no += 1
            name = f'第 {fallback_no} 部分'
        hd = ('<li class="sb-chapter">'
              '<div class="sb-chapter-hd"><span class="arrow">▼</span>'
              f'<span class="ch-name">{html.escape(name)}</span>'
              f'<span class="ch-cnt">{len(idxs)} 讲</span></div>'
              '<ul class="sb-chapter-body">'
              + '\n'.join(item_li(i, lectures[i]) for i in idxs)
              + '</ul></li>')
        sidebar_chunks.append(hd)

    # ---- 右侧面板 ----
    panels = []
    for i, lec in enumerate(lectures):
        title = lec['title']
        panels.append(
            f'<article class="lecture-panel" data-idx="{i}"'
            f'{" hidden" if i else ""}>\n'
            f'  <h1 class="lp-title">{html.escape(title)}</h1>\n'
            f'  {lec.get("cover", "")}\n'
            f'  {lec["audio"]}\n'
            f'  {lec["video"]}\n'
            f'  {lec["content"]}\n'
            f'  {lec["comments"]}\n'
            f'</article>')

    body = (
        '<div class="oc-shell">\n'
        '  <aside class="sidebar">\n'
        '    <div class="sb-head">\n'
        f'      <div class="sb-course">{html.escape(course_name)}</div>\n'
        f'      <div class="sb-meta">共 {len(lectures)} 讲</div>\n'
        '    </div>\n'
        '    <input class="sb-search" type="text" placeholder="搜索课程内容">\n'
        '    <div class="sb-catalog-title">课程目录'
        f'<span class="cnt">共 {len(lectures)} 讲</span></div>\n'
        '    <ul class="sb-list">\n' + '\n'.join(sidebar_chunks) + '\n    </ul>\n'
        '  </aside>\n'
        '  <main class="main">\n'
        '    <button class="page-turn prev" type="button" title="上一篇">‹</button>\n'
        '    <button class="page-turn next" type="button" title="下一篇">›</button>\n'
        + '\n'.join(panels) +
        '\n  </main>\n'
        '</div>\n'
    )

    return ('<!DOCTYPE html>\n<html lang="zh-CN">\n'
            + head + '<body>\n' + body
            + hljs + '\n' + enhance + '\n' + _COURSE_LAYOUT_JS
            + '\n</body>\n</html>\n')


def _outer_html(el):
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
    course_id = (art.get('data-course-id') or '').strip()
    chapter_id = (art.get('data-chapter-id') or '').strip()

    audio = art.cssselect('.audio')
    video = art.cssselect('.video')
    cover = art.cssselect('figure.cover')
    content = art.cssselect('.content')
    comments = art.cssselect('section.comments-section')

    return {
        'title': title,
        'course_id': course_id,
        'chapter_id': chapter_id,
        'cover': _outer_html(cover[0]) if cover else '',
        'audio': _outer_html(audio[0]) if audio else '',
        'video': _outer_html(video[0]) if video else '',
        'content': _outer_html(content[0]) if content else '',
        'comments': _fix_comment_ids(_outer_html(comments[0])) if comments else '',
    }


def _extract_intro_content(html_text):
    """从「课程介绍.html」里取出正文块（课程介绍的富文本内容）。"""
    doc = LH.fromstring(html_text)
    content = doc.cssselect('article.article .content')
    return _outer_html(content[0]) if content else ''


def _relocate_media_paths(fragment, category=''):
    """把音频/视频片段里的相对路径，从「中间产物基准」改写成「最终 HTML 基准」。

    单讲 HTML 位于 <FILES_STORE>/.work/<课程名>/，那里的媒体路径写成
    `../../audio/<课程名>/xxx` 才能找到文件。合成后的 HTML 位置因分类而异：
      - 图文课：<FILES_STORE>/<分类>/<课程名>.html -> `../audio/<课程名>/xxx`（多一层）
      - 视频课/未分类：<FILES_STORE>/<课程名>.html -> `audio/<课程名>/xxx`（去前缀）
    所以把 `../../` 前缀替换成 `../`（有分类）或去掉（无分类）。
    """
    if not fragment:
        return fragment
    pre = '../' if category else ''
    fragment = (fragment
                .replace(f'src="../../{AUDIO_DIRNAME}/', f'src="{pre}{AUDIO_DIRNAME}/')
                .replace(f'src="../../{VIDEO_DIRNAME}/', f'src="{pre}{VIDEO_DIRNAME}/')
                .replace(f'src="../../{IMG_DIRNAME}/', f'src="{pre}{IMG_DIRNAME}/')
                .replace(f'poster="../../{IMG_DIRNAME}/', f'poster="{pre}{IMG_DIRNAME}/'))
    # lxml 序列化 src 时会把非 ASCII 路径百分号编码（如 课程 -> %E8%AF%BE...）。
    # 解码回原始文件名，使相对路径与磁盘上真实的中文文件名一致。
    # poster（视频封面）同理，它是正文内嵌视频本地化后才有的属性。
    return re.sub(r'(src|poster)="([^"]+)"',
                  lambda m: f'{m.group(1)}="{unquote(m.group(2))}"',
                  fragment)


# ---------------------------------------------------------------------------
# 正文媒体本地化：把文章 HTML 里引用的远程图片、内嵌视频抓成本地文件。
#
# 为什么要单独做这一层：课程级的音频（mp3）和视频（article_video_id -> mp4）走的是
# spider 的独立链路，而**图文课正文里嵌的图片和视频不属于任何一条**，原来是把远程
# URL 原样塞进 HTML。结果是离线打开一片空白；内嵌视频更惨，只留了个远程 m3u8，
# 播不了就退化成 poster 那张静态图。
#
# 内嵌视频与课程级视频的关键差别：课程级是阿里云 AliyunVoDEncryption 私有加密
# （TS 包级），必须让 Aliplayer 在 Chrome 里解密才能截获；而正文内嵌的基本是普通
# HLS，m3u8 里没有 EXT-X-KEY，ffmpeg -c copy 直接就能合成 mp4。所以这里不需要
# 起浏览器，ffmpeg 足够。
# ---------------------------------------------------------------------------

_IMG_EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.ico')


def _localize_image(url, file_dir, course_name):
    """下载一张正文图片到 img/<课程名>/<url哈希>.<ext>，返回相对路径；失败返回 ''。

    用 URL 的哈希命名，同一张图在几十讲里重复出现也只存一份，天然去重。
    下载失败不抛异常、也不改原地址——页面照旧能联网看，只是离线缺这张。
    """
    u = html.unescape(url or '').strip()
    if not u.startswith('http'):
        return ''
    ext = os.path.splitext(urlparse(u).path)[1].lower()
    if ext not in _IMG_EXTS:
        ext = '.jpg'
    digest = hashlib.md5(u.encode('utf-8')).hexdigest()[:20]
    safe_course = _safe_filename(course_name)
    folder = os.path.join(file_dir, IMG_DIRNAME, safe_course)
    dest = os.path.join(folder, digest + ext)
    rel = f'../../{IMG_DIRNAME}/{safe_course}/{digest}{ext}'
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return rel
    try:
        os.makedirs(folder, exist_ok=True)
        resp = requests.get(u, headers=MEDIA_HEADERS, timeout=30)
        if resp.status_code == 200 and resp.content:
            with open(dest, 'wb') as f:
                f.write(resp.content)
            return rel
        logger.warning("正文图片下载失败（status %s）：%s", resp.status_code, u)
    except Exception as exc:  # noqa: BLE001 - 单张图失败不该影响整讲落盘
        logger.warning("正文图片下载异常（%s）：%s", exc, u)
    return ''


def _hls_to_mp4(url, dest):
    """用 ffmpeg 把 HLS(m3u8) 直接合成 mp4。成功返回 True。

    普通 HLS 用 -c copy 就够了（不重编码，快）；带标准 AES-128 的 ffmpeg 会自己
    取 key，也能下。下不了的情况（阿里私有加密、鉴权失败）返回 False，由调用方
    降级保留远程地址。
    """
    exe = find_ffmpeg()
    if not exe:
        logger.warning("找不到 ffmpeg，正文内嵌视频无法本地化：%s", url)
        return False
    cmd = [
        exe, '-y', '-loglevel', 'error',
        '-referer', 'https://time.geekbang.org/',
        '-user_agent', MEDIA_HEADERS['User-Agent'],
        '-i', url,
        '-c', 'copy', '-bsf:a', 'aac_adtstoasc',
        dest,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=1800)
    except Exception as exc:  # noqa: BLE001
        logger.warning("正文内嵌视频下载异常（%s）：%s", exc, url)
        return False
    if proc.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        tail = (proc.stderr or b'').decode('utf-8', 'replace').strip().splitlines()
        logger.warning("正文内嵌视频下载失败（rc=%s）：%s | %s",
                       proc.returncode, url, (tail[-1] if tail else ''))
        try:
            if os.path.exists(dest) and os.path.getsize(dest) == 0:
                os.remove(dest)
        except OSError:
            pass
        return False
    return True


def _localize_embedded_video(url, file_dir, course_name, article_title, index):
    """把一个正文内嵌视频抓成本地 mp4，返回相对路径；失败返回 ''。"""
    u = html.unescape(url or '').strip()
    if not u.startswith('http'):
        return ''
    safe_course = _safe_filename(course_name)
    safe_title = _safe_filename(article_title)
    folder = os.path.join(file_dir, VIDEO_DIRNAME, safe_course)
    # 加 __emb<n> 后缀，避免和课程级视频（<讲标题>.mp4）撞名
    name = f'{safe_title}__emb{index}.mp4'
    dest = os.path.join(folder, name)
    rel = f'../../{VIDEO_DIRNAME}/{safe_course}/{name}'
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return rel
    os.makedirs(folder, exist_ok=True)
    if '.m3u8' in u.lower():
        ok = _hls_to_mp4(u, dest)
    else:
        # 直接给 mp4 的情况：普通下载
        try:
            resp = requests.get(u, headers=MEDIA_HEADERS, timeout=120, stream=True)
            ok = resp.status_code == 200
            if ok:
                with open(dest, 'wb') as f:
                    for chunk in resp.iter_content(1 << 16):
                        if chunk:
                            f.write(chunk)
                ok = os.path.getsize(dest) > 0
            else:
                logger.warning("正文内嵌 mp4 下载失败（status %s）：%s", resp.status_code, u)
        except Exception as exc:  # noqa: BLE001
            logger.warning("正文内嵌 mp4 下载异常（%s）：%s", exc, u)
            ok = False
    return rel if ok else ''


def _rel_to_abs(file_dir, rel):
    """把 `../../video/<课程>/<文件>` 这类「相对 .work/<课程>/ 基准」的路径还原成磁盘路径。"""
    parts = [p for p in (rel or '').replace('\\', '/').split('/') if p and p != '..']
    return os.path.join(file_dir, *parts) if parts else ''


def _localize_content_media(content, file_dir, course_name, article_title, promote_to=None):
    """正文 HTML 里的远程图片 / 内嵌视频 → 本地文件 + 相对路径。

    相对路径统一写成 `../../<dir>/<课程名>/<file>`（以 .work/<课程名>/ 为基准），
    合成到根目录时由 _relocate_media_paths 去掉 `../../`。
    任何一项失败都保持原样，不破坏页面结构。

    promote_to：给了就说明这一讲的「课程级 mp4」位还空着。此时正文里第一个
    可直接抓的 HLS 就是那支视频，直接落盘到该路径（由 .video 容器播放，带字幕
    和倍速条），并把正文里这一块删掉。不这样做会同一段视频存两份、页面上还
    多一个播放器——实测课程级抓流偶尔只拿到一半（44:00 vs 完整 1:28:30）。
    """
    if not content or not file_dir:
        return content

    # —— 1. 图片（含 <figure> 里的图，一律按 src 处理）——
    def _img_repl(m):
        whole, src = m.group(0), m.group(1)
        rel = _localize_image(src, file_dir, course_name)
        if not rel:
            return whole
        return whole.replace(f'src="{src}"', f'src="{rel}"')

    content = re.sub(r'<img\b[^>]*\bsrc="([^"]+)"[^>]*>', _img_repl, content)

    # —— 2. 内嵌视频 ——
    counter = [0]
    promoted = [False]          # 是否已经用正文里那份充当课程级视频

    def _video_repl(m):
        attrs, inner = m.group(1), m.group(2)
        src_m = re.search(r'\bsrc="([^"]+)"', attrs)
        from_source = False
        if not src_m:
            src_m = re.search(r'<source\b[^>]*\bsrc="([^"]+)"', inner)
            from_source = True          # 地址在 <source> 子标签里
        if not src_m:
            return m.group(0)
        src = src_m.group(1)
        if not src.startswith('http'):
            return m.group(0)          # 已经是本地路径，别重复处理

        # 课程级视频位空着，而正文里正好嵌着可直接抓的 HLS：这一份就是那支视频。
        if promote_to and not promoted[0] and '.m3u8' in src.lower():
            dest = _rel_to_abs(file_dir, promote_to)
            if dest and os.path.exists(dest) and os.path.getsize(dest) > 0:
                promoted[0] = True     # 之前已经下过，直接复用
                return ''
            if dest:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if _hls_to_mp4(src, dest):
                    promoted[0] = True
                    logger.info("正文内嵌 HLS 作为课程级视频落盘：%s", promote_to)
                    return ''

        counter[0] += 1
        rel = _localize_embedded_video(src, file_dir, course_name, article_title, counter[0])
        if not rel:
            return m.group(0)          # 抓不到就保留远程流，联网时还能播
        if from_source:
            # <video><source src=...></video>：地址在子标签上，必须提到 <video> 自身，
            # 否则待会儿删掉 <source> 就剩一个没有 src 的空播放器。
            new_attrs = f'{attrs} src="{rel}"'
        else:
            new_attrs = attrs.replace(f'src="{src}"', f'src="{rel}"')
        # poster 也一起本地化，否则离线时视频区是块空白
        pm = re.search(r'poster="([^"]+)"', new_attrs)
        if pm and pm.group(1).startswith('http'):
            prel = _localize_image(pm.group(1), file_dir, course_name)
            if prel:
                new_attrs = new_attrs.replace(f'poster="{pm.group(1)}"', f'poster="{prel}"')
        # 去掉 <source> 子标签：浏览器会优先选 source，留着就等于还用远程流
        inner = re.sub(r'<source\b[^>]*>\s*', '', inner)
        # 正文里的 <video> 常常没写 controls，点上去没反应，补一个
        if 'controls' not in new_attrs:
            new_attrs = ' controls' + new_attrs
        return f'<video{new_attrs}>{inner}</video>'

    content = re.sub(r'<video\b([^>]*)>([\s\S]*?)</video>', _video_repl, content)
    return content


def _drop_missing_video(fragment, output_dir):
    """视频块里的 mp4 不存在时，整块丢弃。

    视频课的视频是异步下载的，可能因为 ffmpeg/驱动/网络问题没落地。此时若仍把
    <video> 写进 HTML，打开就是「点了没反应」的坏播放器；不如直接不渲染，
    并在日志里说明缺哪一集。
    """
    if not fragment:
        return fragment
    m = re.search(r'<video[^>]*src="([^"]+)"', fragment)
    if not m:
        return fragment
    rel = unquote(m.group(1))
    disk_path = os.path.join(output_dir, *[p for p in rel.split('/') if p and p != '..'])
    if os.path.exists(disk_path):
        return fragment
    logger.warning("视频文件缺失，已从合成页里移除该播放器：%s", rel)
    return ''


def _finalize_course(work_dir, output_dir, course_name, category=''):
    """把「课程介绍 + 全部讲」合成 <FILES_STORE>/<分类>/<课程名>.html（图文课）
    或 <FILES_STORE>/<课程名>.html（视频课/未分类），并删除中间产物。

    work_dir：中间产物目录 <FILES_STORE>/.work/<课程名>/，含单讲 HTML、
              课程介绍.html、articles.json。合成后整个目录删除。
    output_dir：最终 HTML 的落盘目录（即 <FILES_STORE> 根目录）。

    返回 True 表示确实合成出了 html；False 表示没合成（目录不存在＝已经合并过，
    或一篇可收录的讲都没有）。调用方据此决定要不要记「已合并」。
    """
    work_dir = os.path.abspath(work_dir)
    output_dir = os.path.abspath(output_dir)

    # 目录不存在 = 这门课已经合并过（合并后 .work/<课程名>/ 会被整个删掉）。
    # 爬一门合一门之后，close_spider 的兜底遍历会再次走到这里，靠这句幂等退出。
    if not os.path.isdir(work_dir):
        return False

    # 课程介绍（作为右侧正文第一项，待遇与其它讲一致）
    intro = ''
    intro_path = os.path.join(work_dir, '课程介绍.html')
    if os.path.exists(intro_path):
        try:
            with open(intro_path, encoding='utf-8') as f:
                intro = _extract_intro_content(f.read())
            # 课程介绍的配图也本地化了（../../img/...），合成到根目录要一起去前缀
            intro = _relocate_media_paths(intro, category)
        except Exception as exc:  # noqa: BLE001
            logger.error("读取课程介绍失败（%s）：%s", intro_path, exc)

    # 收集各讲（中间产物目录里除「课程介绍.html」外都是单讲 HTML）
    html_files = [
        n for n in os.listdir(work_dir)
        if n.endswith('.html') and n != '课程介绍.html'
    ]
    html_files.sort(key=lambda n: _lecture_sort_key(n[:-5]))

    lectures = []
    for name in html_files:
        fpath = os.path.join(work_dir, name)
        try:
            with open(fpath, encoding='utf-8') as f:
                parts = _extract_lecture(f.read())
        except Exception as exc:  # noqa: BLE001
            logger.error("读取讲 HTML 失败（%s）：%s", fpath, exc)
            continue
        if parts and (parts['content'] or parts['video'] or parts['audio']):
            # 视频课有的讲正文是空的（只有视频），不能再以「正文非空」作为收录条件
            # 单讲 HTML 的音视频路径以 .work/<课程名>/ 为基准，合成后 HTML
            # 在 FILES_STORE 根目录，需要把 ../../ 前缀去掉才指向同一文件。
            parts['audio'] = _relocate_media_paths(parts['audio'], category)
            parts['video'] = _drop_missing_video(_relocate_media_paths(parts['video'], category),
                                                 output_dir)
            # 正文里的图片/内嵌视频同样带着 ../../ 前缀（以 .work/<课程名>/ 为基准），
            # 合成到根目录后要去掉，否则指向 .work 的上一层、找不到文件。
            parts['content'] = _relocate_media_paths(parts['content'], category)
            lectures.append(parts)

    if not lectures:
        logger.warning("课程「%s」没有可合成的讲，跳过", course_name)
        return False

    lectures.sort(key=lambda l: _lecture_sort_key(l['title']))
    # 课程介绍置顶（刻意设计：即使极客官网把介绍放在课程外，我们也放在开篇词之前）
    course_id = next((l.get('course_id', '') for l in lectures if l.get('course_id')), '')
    intro_item = {
        'title': '课程介绍', 'course_id': course_id, 'chapter_id': '',
        'cover': '', 'audio': '', 'video': '', 'content': intro, 'comments': '',
    }
    merged = [intro_item] + lectures

    html = _render_course_reader(course_name, merged)
    dest_dir = os.path.join(output_dir, category) if category else output_dir
    os.makedirs(dest_dir, exist_ok=True)
    out = os.path.join(dest_dir, f'{course_name}.html')
    with open(out, 'w', encoding='utf-8') as f:
        f.write(html)
    logger.info("课程「%s」已合成 %s.html（课程介绍 + %d 讲）", course_name, course_name, len(lectures))

    # 清理整个中间产物目录（单讲 HTML + 课程介绍.html + articles.json）
    try:
        shutil.rmtree(work_dir)
        # 若 .work 下已无其它课程的中间产物，连空壳一起清掉
        work_root = os.path.dirname(work_dir)
        if os.path.isdir(work_root) and not os.listdir(work_root):
            os.rmdir(work_root)
    except OSError as exc:
        logger.warning("删除中间产物目录失败（%s）：%s", work_dir, exc)
    return True


class CoursePipeline:
    def __init__(self, file_dir, spider=None, localize_media=True):
        self.file_dir = file_dir
        self.spider = spider
        self.localize_media = localize_media

    @classmethod
    def from_crawler(cls, crawler):
        return cls(file_dir=crawler.settings.get('FILES_STORE'),
                   spider=crawler.spider,
                   localize_media=crawler.settings.getbool('LOCALIZE_CONTENT_MEDIA', True))

    def _notify(self, method, *args):
        """回调 spider 上的进度钩子；spider 没实现或报错都不影响落盘。"""
        cb = getattr(self.spider, method, None)
        if not cb:
            return
        try:
            cb(*args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("进度回调 %s 失败：%s", method, exc)

    # 解析item里的内容
    def process_item(self, item):
        # 判断数据结构
        if isinstance(item, CourseItem):
            # 课程介绍.html 只是中间产物，放进隐藏工作目录，合成后随其它单讲一起删除
            folder_name = _safe_filename(item['course_name'])
            folder_path = os.path.join(self.file_dir, WORK_DIRNAME, folder_name)
            os.makedirs(folder_path, exist_ok=True)

            # 课程介绍里的讲师头像 / 封面 / 富文本配图同样是远程地址，一并本地化
            body_html = _render_course_body(item)
            if self.localize_media:
                body_html = _localize_content_media(
                    body_html, self.file_dir, item['course_name'], '课程介绍')
            html = _render_html(item['course_name'], item['course_name'],
                                body_html,
                                course_id=item.get('course_id', ''))
            file_path = os.path.join(folder_path, '课程介绍.html')
            with open(file_path, 'w+', encoding='utf-8') as f:
                f.write(html)
            if not item['course_description']:
                logger.warning(
                    "课程「%s」的介绍内容为空（接口没返回 column_intro），"
                    "课程介绍.html 只有目录部分", item['course_name'])
            # 课程介绍是合成页的置顶项：它落盘了，这门课才有资格「爬完即合并」。
            self._notify('_on_course_intro_saved', item['course_name'])
        return item


class ArticlePipeline:
    def __init__(self, file_dir, spider=None, localize_media=True):
        self.file_dir = file_dir
        self.spider = spider      # 断点续爬：把「讲已落盘 / 视频结果」回报给 spider
        self.localize_media = localize_media   # 正文图片/内嵌视频是否抓成本地
        # 本次爬到的课程（安全文件名），爬虫结束时统一合成 + 清理
        self._courses = set()
        self._course_ids = {}   # course_name -> set of article_id（写 articles.json 记录）
        self._course_cat = {}   # course_name -> category（合成落盘用；视频课/未分类为空）

    @classmethod
    def from_crawler(cls, crawler):
        return cls(file_dir=crawler.settings.get('FILES_STORE'),
                   spider=crawler.spider,
                   localize_media=crawler.settings.getbool('LOCALIZE_CONTENT_MEDIA', True))

    def _notify(self, method, *args):
        """回调 spider 上的进度钩子；spider 没实现或报错都不影响落盘。"""
        cb = getattr(self.spider, method, None)
        if not cb:
            return
        try:
            cb(*args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("进度回调 %s 失败：%s", method, exc)

    # 解析item里的内容
    def process_item(self, item):
        # 视频 item：下载 m3u8 + 用明文密钥解密合并为 mp4（离线可看）
        if isinstance(item, VideoItem):
            self._process_video(item)
            return item

        # 判断数据结构
        if isinstance(item, ArticleItem):
            course_name = _safe_filename(item['course_name'])
            self._course_cat.setdefault(course_name, item.get('category', '') or '')
            article_title = _safe_filename(item['article_title'])

            # 先下载音频；成功后拿到相对路径，稍后一起写进网页做成可播放音频条。
            # 音频落在 <FILES_STORE>/audio/<课程名>/；单讲 HTML 在 .work/<课程名>/，
            # 所以相对路径要上两级。合成到根目录时会去掉 ../../ 前缀。
            audio_rel = None
            if item['article_audio_url']:
                audio_dir = os.path.join(self.file_dir, AUDIO_DIRNAME, course_name)
                os.makedirs(audio_dir, exist_ok=True)
                extension = item['article_audio_url'].split('.')[-1]
                audio_file = os.path.join(audio_dir, f'{article_title}.{extension}')
                audio_rel = f'../../{AUDIO_DIRNAME}/{course_name}/{article_title}.{extension}'

                # 复用：音频已存在且非空则跳过网络请求（与视频的复用策略一致）。
                if os.path.exists(audio_file) and os.path.getsize(audio_file) > 0:
                    logger.info("音频已存在，复用：%s/%s", item['course_name'], item['article_title'])
                else:
                    try:
                        response = requests.get(item['article_audio_url'], timeout=30)
                        if response.status_code == 200:
                            with open(audio_file, 'wb') as af:
                                af.write(response.content)
                        else:
                            logger.error(
                                "Failed to download audio from %s (status %s)",
                                item['article_audio_url'], response.status_code)
                            audio_rel = None  # 下载失败则不写入播放器
                    except Exception as exc:  # noqa: BLE001 - 下载失败不应中断整条爬虫
                        logger.error("Failed to download audio from %s: %s",
                                     item['article_audio_url'], exc)
                        audio_rel = None

            # 视频课文章：正文里嵌入 <video> 指向 video/<课程名>/<标题>.mp4，
            # mp4 由 VideoItem 异步下载到同一路径；相对基准同上（.work/<课程名>/）。
            video_rel = None
            if item.get('article_video_id'):
                video_rel = f'../../{VIDEO_DIRNAME}/{course_name}/{article_title}.mp4'

            # 先写「单讲 HTML」（进度可见 + 断点续爬依据），爬虫结束时再合成并删除
            video_subs = []
            if video_rel and item.get('article_subtitles'):
                video_subs = self._fetch_subtitles(item)
            comments_html = _render_comments(item.get('comments'), item.get('comments_essence'))
            file_path = os.path.join(self.file_dir, WORK_DIRNAME, course_name, f'{article_title}.html')
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            # 正文里的远程图片 / 内嵌视频先抓成本地文件，再把地址改写成相对路径。
            # 不做这步，离线打开就是一片空白，内嵌视频只剩一张 poster 静态图。
            content_html = item['article_content']
            if self.localize_media:
                content_html = _localize_content_media(
                    item['article_content'], self.file_dir,
                    item['course_name'], item['article_title'],
                    promote_to=video_rel)
            # 这一讲用的是正文内嵌 HLS（spider 没走 Chrome 抓流），不会有 VideoItem
            # 回调。这里补一次，否则 _video_done 永远差一个，整门课卡着不合并。
            if item.get('video_from_content'):
                dest = _rel_to_abs(self.file_dir, video_rel) if video_rel else ''
                got = bool(dest and os.path.exists(dest) and os.path.getsize(dest) > 0)
                if not got:
                    # 课程级文件没落成，但正文里还有本地播放器的话内容并没丢
                    got = f'src="{VIDEO_DIRNAME}/' in content_html or \
                          f'src="../../{VIDEO_DIRNAME}/' in content_html
                self._notify('_on_video_result', item['course_name'],
                             item['article_title'], got,
                             '' if got else '正文 HLS 也未能下载')
            html = _render_html(item['course_name'], item['article_title'],
                                content_html, audio_rel_path=audio_rel,
                                video_rel_path=video_rel,
                                comments_html=comments_html,
                                cover_url=item.get('article_cover'),
                                course_id=item.get('course_id', ''),
                                chapter_id=item.get('chapter_id', ''),
                                audio_dubber=item.get('article_audio_dubber', ''),
                                audio_size=item.get('article_audio_size', 0),
                                audio_time=item.get('article_audio_time', ''),
                                video_subtitles=video_subs,
                                video_subtitle_on=bool(item.get('article_show_subtitle', True)))
            with open(file_path, 'w+', encoding='utf-8') as f:
                f.write(html)

            # 记录：articles.json（爬取过程中的进度记录，收尾时删除）
            self._courses.add(course_name)
            self._course_ids.setdefault(course_name, set()).add(item['article_id'])
            self._write_manifest(course_name)
            # 断点续爬：这一讲已完整落盘（正文+评论+音视频路径都写进 html 了）
            self._notify('_on_lecture_saved', item['course_name'], item['article_id'])
        return item

    def _fetch_subtitles(self, item):
        """下载并解析该讲的 .vtt 字幕，返回 [{label, lang, cues}]（下载失败就少一条）。"""
        out = []
        for sub in item.get('article_subtitles') or []:
            url = (sub.get('url') or '').strip()
            if not url:
                continue
            try:
                resp = requests.get(url, timeout=30,
                                    headers={'Referer': 'https://time.geekbang.org/'})
                if resp.status_code != 200:
                    logger.warning("字幕下载失败（%s，status %s）：%s",
                                   item['article_title'], resp.status_code, url)
                    continue
                # 字幕文件声明 utf-8；requests 可能猜成 ISO-8859-1，按内容重新解码
                text = resp.content.decode('utf-8', errors='replace')
            except Exception as exc:  # noqa: BLE001
                logger.warning("字幕下载异常（%s）：%s", item['article_title'], exc)
                continue
            cues = _parse_vtt(text)
            if not cues:
                logger.warning("字幕解析为空（%s，%s）", item['article_title'], url)
                continue
            logger.info("字幕已收录：%s（%s，%d 条）", item['article_title'],
                        sub.get('lang') or '?', len(cues))
            out.append({'label': sub.get('name') or '', 'lang': sub.get('lang') or '',
                        'cues': cues})
        return out

    def _write_manifest(self, course_name):
        """把当前课程的已抓文章 id 写成 articles.json（仅作爬取期间记录）。"""
        path = os.path.join(self.file_dir, WORK_DIRNAME, course_name, 'articles.json')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ids = sorted(self._course_ids.get(course_name, []))
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(ids, f)

    def close_spider(self, spider):
        """爬虫结束时：把每门课的「课程介绍 + 全部讲」合成根目录 <课程名>.html，并清理中间产物。"""
        # 抓视频用的 Chrome 是跨视频复用的，收尾时统一关掉（先关再合成，早点还内存）
        try:
            from jikeshijian.vod_grabber import close_browser
            close_browser()
        except Exception:  # noqa: BLE001 - 关不掉也不该影响合成
            pass
        for course_name in sorted(self._courses):
            _finalize_course(
                os.path.join(self.file_dir, WORK_DIRNAME, course_name),
                self.file_dir,
                course_name,
                self._course_cat.get(course_name, ''),
            )

    def _process_video(self, item):
        """把 VideoItem 用真实播放器（Chrome）解密抓取并合并为 mp4。

        极客时间视频课是阿里云 AliyunVoDEncryption 私有加密（TS 包级加密，ffmpeg 标准
        HLS 解密无效），唯一可靠解路径是让 Aliplayer 在 Chrome 里播放，截获其交给 MSE
        的解密后 fMP4 再合并。
        """
        course_name = _safe_filename(item['course_name'])
        self._course_cat.setdefault(course_name, item.get('category', '') or '')
        article_title = _safe_filename(item['article_title'])
        if not ffmpeg_available():
            logger.error(
                "【视频未下载】找不到 ffmpeg（PATH 无、常见目录也未发现），无法把 %s/%s 的视频合并为 mp4。"
                "可用环境变量 FFMPEG_BIN 指定其绝对路径，或把 ffmpeg 加入 PATH 后重跑"
                "（scrapy crawl jk -a courses=课程名 -a force=1）。",
                item['course_name'], item['article_title'])
            self._notify('_on_video_result', item['course_name'], item['article_title'],
                         False, '找不到 ffmpeg')
            return
        if not item.get('play_auth') and not item.get('m3u8_url'):
            logger.error("【视频未下载】%s/%s 缺少播放凭证", item['course_name'], item['article_title'])
            self._notify('_on_video_result', item['course_name'], item['article_title'],
                         False, '缺少播放凭证')
            return
        video_dir = os.path.join(self.file_dir, VIDEO_DIRNAME, course_name)
        os.makedirs(video_dir, exist_ok=True)
        out_mp4 = os.path.join(video_dir, f'{article_title}.mp4')

        # 复用策略：文件存在还要看「够不够清楚」。旧版本抓的是 540p，如果这次接口
        # 给出的最高档是 1080p，就必须重下（否则永远停在低画质）。
        from jikeshijian.vod_grabber import grab_mp4, _probe_dims
        want_h = int(item.get('video_height') or 0)
        if os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 0:
            cur_w, cur_h = _probe_dims(out_mp4)
            if not want_h or (cur_h and cur_h >= want_h * 0.95):
                logger.info("视频已存在且清晰度达标（%sx%s），跳过：%s/%s",
                            cur_w, cur_h, item['course_name'], item['article_title'])
                self._notify('_on_video_result', item['course_name'], item['article_title'], True)
                return
            logger.info("视频清晰度不足（现 %sx%s < 目标 %sp），重新下载：%s/%s",
                        cur_w, cur_h, want_h, item['course_name'], item['article_title'])

        ok, msg = grab_mp4(item.get('play_auth'), item['video_id'], out_mp4,
                           definition=item.get('definition') or None)
        if ok:
            got_w, got_h = _probe_dims(out_mp4)
            logger.info("视频下载完成：%s/%s -> %s（%s，%sx%s）",
                        item['course_name'], item['article_title'], out_mp4,
                        item.get('definition') or '默认清晰度', got_w, got_h)
            if want_h and got_h and got_h < want_h * 0.95:
                logger.warning(
                    "视频清晰度低于接口给出的最高档：实际 %sx%s，期望 %sp（%s）。"
                    "https://time.geekbang.org 上该讲可选档位受账号/网络影响，"
                    "若需要更高画质可稍后重跑（已存在的低画质文件会被自动替换）。",
                    got_w, got_h, want_h, item.get('definition') or '')
        else:
            logger.error("【视频下载失败】%s/%s：%s", item['course_name'], item['article_title'], msg)
        self._notify('_on_video_result', item['course_name'], item['article_title'], bool(ok), msg)
