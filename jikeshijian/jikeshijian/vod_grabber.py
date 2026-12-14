# -*- coding: utf-8 -*-
"""视频课 mp4 抓取器：真实 Chrome 播放 Aliplayer 视频，截获解密后的 fMP4 合并为 mp4。

背景：极客时间视频课使用阿里云 AliyunVoDEncryption **私有加密**——TS 包级加密
（容器/PAT/PMT 明文，音视频 PES payload 密文），算法与密钥封装在阿里云 jsvm
虚拟机里无法静态复现；ffmpeg 的标准 HLS AES-128 解密对它无效（还会被 m3u8 里
拼错成 MEATHOD 的假 KEY 行误导）。

唯一可靠的解路径：让真实播放器（Aliplayer 2.8.2 + hls.js）解密，再截获它交给
MSE 的**解密后**数据（SourceBuffer.appendBuffer 的参数，即 remux 后的 fMP4，
视频/音频各一个 SourceBuffer），分别保存后用 ffmpeg 无损合并为最终 mp4。

性能：每视频约 播放时长/4 + 启动开销（秒），全部 CPU 软解。
"""
import json
import os
import re
import subprocess
import tempfile
import time

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

_HERE = os.path.dirname(os.path.abspath(__file__))
_ALIPLAYER_JS = os.path.join(_HERE, "..", "_aliplayer_282.js")
_ALIPLAYER_VOD_JS = os.path.join(_HERE, "..", "_aliplayer_vod_282.js")

_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
               "http_proxy", "https_proxy", "all_proxy")


def _shield_local_connection():
    """临时摘掉代理环境变量，返回备份（用于事后恢复）。

    Selenium 连的是 127.0.0.1 上的 chromedriver，但它的 urllib3 请求会吃
    HTTP_PROXY/HTTPS_PROXY。本机若开着全局代理（Clash/V2Ray 之类，指向 127.0.0.1:xxxx），
    这些本该走环回地址的请求会被代理截走，chromedriver 收到的报文被改写，于是每个
    命令都返回 `WebDriverException: Message: unhandled request`。
    （requests 自带 localhost 直连白名单，所以 GetPlayInfo 不受影响，症状只在 Selenium 上出现。）
    """
    saved = {}
    for k in _PROXY_KEYS:
        if k in os.environ:
            saved[k] = os.environ.pop(k)
    saved["__NO_PROXY__"] = (os.environ.get("NO_PROXY"), os.environ.get("no_proxy"))
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    os.environ["no_proxy"] = "127.0.0.1,localhost"
    return saved


def _restore_proxy_env(saved):
    if not saved:
        return
    for k in _PROXY_KEYS:
        if k in saved:
            os.environ[k] = saved[k]
    no_proxy, no_proxy_lower = saved.get("__NO_PROXY__", (None, None))
    for key, val in (("NO_PROXY", no_proxy), ("no_proxy", no_proxy_lower)):
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


def _chrome_version():
    """返回 (chrome.exe 路径, 主版本号)，找不到返回 (None, None)。

    版本号直接读安装目录 `Application/<版本号>/` 的子目录名，不起子进程，快且稳。
    """
    import glob
    roots = [
        r"C:\Program Files\Google\Chrome\Application",
        r"C:\Program Files (x86)\Google\Chrome\Application",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application"),
    ]
    for root in roots:
        exe = os.path.join(root, "chrome.exe")
        if not os.path.exists(exe):
            continue
        vers = [os.path.basename(p) for p in glob.glob(os.path.join(root, "*"))
                if os.path.isdir(p) and os.path.basename(p)[:1].isdigit()]
        if vers:
            vers.sort(key=lambda v: [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v)],
                      reverse=True)
            return exe, vers[0].split(".")[0]
        return exe, None
    return None, None


def _cached_chromedriver():
    """在 selenium 缓存里找与本机 Chrome 主版本匹配的 chromedriver。

    直接指定路径可以完全绕开 Selenium Manager——它启动时会联网核对/下载驱动，
    在连不上 googlechromelabs 的网络里会静默卡住好几分钟，把整个爬虫阻塞在流水线上。
    """
    import glob
    _, major = _chrome_version()
    hits = sorted(glob.glob(os.path.expanduser(
        r"~/.cache/selenium/chromedriver/*/*/chromedriver.exe")), reverse=True)
    if not hits:
        return None
    if major:
        matched = [h for h in hits
                   if os.path.basename(os.path.dirname(h)).split(".")[0] == major]
        if matched:
            return matched[0]
    return hits[0]


def _ffmpeg_path():
    from jikeshijian.vod_helper import find_ffmpeg
    return find_ffmpeg()


def _grab_in_browser(play_auth, video_id, timeout=600, playback_rate=4, definition=None):
    """在 Chrome 里播放视频并截获解密后的 fMP4 数据。

    definition：GetPlayInfo 里最高画质的代号（LD/SD/HD/OD…）。Aliplayer 默认会按
    网速自适应，很可能只拉到 540p；显式指定 definition + qualitySort=desc 才能锁住
    最高画质（实测这门课 LD=540p、SD=720p、HD=1080p）。

    返回 (ok, data_dict|msg)。data_dict = {sb1: bytes, sb2: bytes, log: [...], width, height}
    """
    HOOK = """
window.__buffers = {};
window.__plog = [];
(function () {
  var origAppend = SourceBuffer.prototype.appendBuffer;
  SourceBuffer.prototype.appendBuffer = function (data) {
    try {
      if (!this.__id) {
        this.__id = 'sb' + (Object.keys(window.__buffers).length + 1);
        window.__buffers[this.__id] = [];
      }
      window.__buffers[this.__id].push(new Uint8Array(data));
    } catch (e) {}
    return origAppend.call(this, data);
  };
})();
"""
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--window-size=1000,700")
    opts.add_argument("--autoplay-policy=no-user-gesture-required")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")

    # 本机全局代理会劫持 selenium -> 127.0.0.1:chromedriver 的请求（症状：unhandled request），
    # 先把代理变量摘掉；同时禁用 Selenium Manager 的联网核对，避免无谓的分钟级卡顿。
    saved_proxy = _shield_local_connection()
    os.environ.setdefault("SE_OFFLINE", "true")
    os.environ.setdefault("SE_AVOID_STATS", "true")
    chrome_exe, _ = _chrome_version()
    if chrome_exe:
        opts.binary_location = chrome_exe
    drv = _cached_chromedriver()
    try:
        driver = webdriver.Chrome(options=opts, service=Service(drv) if drv else Service())
    except Exception:  # noqa: BLE001 - 起不来就把代理恢复回去，别污染后续流程
        _restore_proxy_env(saved_proxy)
        raise
    try:
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": HOOK})
        driver.get("https://example.com/")
        time.sleep(2)

        with open(_ALIPLAYER_JS, encoding="utf-8") as f:
            js1 = f.read()
        with open(_ALIPLAYER_VOD_JS, encoding="utf-8") as f:
            js2 = f.read()
        driver.execute_script(js1)
        driver.execute_script(js2)
        if driver.execute_script("return typeof Aliplayer;") != "function":
            return False, "Aliplayer 加载失败"

        # 强制最高清晰度：definition 指定档位，qualitySort=desc 让播放器按画质降序
        # 优先；autoSize 关掉，避免容器尺寸反过来影响选档。播放中 Aliplayer 还有
        # 可能自适应降档，所以轮询里会盯着 videoWidth，低了就立刻 setDefinition 拉回。
        cfg = {
            "id": "player-div",
            "vid": video_id,
            "playauth": play_auth,
            "encryptType": 1,
            "autoplay": True,
            "mediaType": "video",
            "qualitySort": "desc",
            "autoSize": False,
        }
        if definition:
            cfg["definition"] = definition

        init = """
        var div = document.createElement('div');
        div.id = 'player-div'; div.style.width='640px'; div.style.height='360px';
        document.body.appendChild(div);
        var cfg = %s;
        window.__player = new Aliplayer(cfg, function(){ window.__plog.push('cb:ready'); });
        window.__player.on('ready', function(){ window.__plog.push('ev:ready'); });
        window.__player.on('error', function(e){ window.__plog.push('ev:error:' + JSON.stringify(e)); });
        return 'init';
        """ % json.dumps(cfg)
        driver.execute_script(init)
        time.sleep(4)
        # 静音 + 倍速：静音避免 headless 环境下的音频节流，倍速决定抓取耗时（时长/倍速）。
        # Aliplayer 切换清晰度/起播时会把 playbackRate 重置回 1，所以轮询里要反复校准。
        _RATE_JS = ("try{var v=document.querySelector('video'); if(v){"
                    "v.muted=true; v.playbackRate=%d;"
                    "if(v.paused){v.play().catch(function(){});}}}catch(e){}") % playback_rate
        driver.execute_script(_RATE_JS)

        # 轮询等待播放到结尾（或超时）
        deadline = time.time() + timeout
        last_report = 0
        seen_w = seen_h = 0
        while time.time() < deadline:
            state = driver.execute_script(
                "try{var v=document.querySelector('video');"
                "return JSON.stringify({d:v.duration,c:v.currentTime,p:v.paused,"
                "w:v.videoWidth,h:v.videoHeight,r:v.playbackRate});}catch(e){return '{}';}")
            st = json.loads(state)
            d, c = st.get("d", 0) or 0, st.get("c", 0) or 0
            seen_w = max(seen_w, st.get("w") or 0)
            seen_h = max(seen_h, st.get("h") or 0)
            now = time.time()
            if now - last_report > 20:
                print(f"  播放进度 {c:.0f}/{d:.0f}s（{seen_w}x{seen_h}，"
                      f"{st.get('r')}x）", flush=True)
                last_report = now
            if d > 0 and c >= d * 0.95:
                break
            if "ev:error" in driver.execute_script("return JSON.stringify(window.__plog||[]);"):
                break
            driver.execute_script(_RATE_JS)
            time.sleep(2)

        log = driver.execute_script("return JSON.stringify(window.__plog);")
        keys = driver.execute_script("return Object.keys(window.__buffers);")
        if any("error" in k for k in json.loads(log or "[]")):
            return False, f"播放器报错: {log}"
        if len(keys) < 2:
            return False, f"未收集到完整音视频数据 (buffers={keys}, log={log})"

        data = {}
        for key in keys:
            total = driver.execute_script(
                "return window.__buffers['%s'].reduce(function(a,c){return a+c.length;},0);" % key)
            driver.execute_script(
                "var cs=window.__buffers['%s']; var t=cs.reduce(function(a,c){return a+c.length;},0);"
                "var o=new Uint8Array(t); var p=0;"
                "for(var i=0;i<cs.length;i++){o.set(cs[i],p);p+=cs[i].length;} window.__out=o;" % key)
            buf = bytearray()
            step = 2 * 1024 * 1024
            for off in range(0, total, step):
                part = driver.execute_script(
                    "var a=window.__out.slice(%d,%d); return Array.from(a);"
                    % (off, min(off + step, total)))
                buf.extend(bytes(part))
            data[key] = bytes(buf)
        if seen_w and seen_h:
            print(f"  播放器实际画质 {seen_w}x{seen_h}", flush=True)
        return True, {"buffers": data, "log": log, "width": seen_w, "height": seen_h}
    finally:
        try:
            driver.quit()
        finally:
            # 整个会话期间都要屏蔽代理（每条命令都走 127.0.0.1），结束后再恢复
            _restore_proxy_env(saved_proxy)


def _probe_streams(path):
    """ffmpeg 探测文件里的流：返回 (has_video, has_audio)。

    注意：ffmpeg -i 只探测不转码，退出码非 0 是正常的（没给输出文件），
    所以判断只能看 stderr 里的 `Stream #...: Video:` / `Audio:` 行。
    """
    ff = _ffmpeg_path()
    if not ff:
        return False, False
    proc = subprocess.run([ff, "-hide_banner", "-i", path],
                          capture_output=True, text=True, timeout=60,
                          encoding="utf-8", errors="replace")
    err = proc.stderr or ""
    has_video = any("Stream #" in line and "Video:" in line for line in err.splitlines())
    has_audio = any("Stream #" in line and "Audio:" in line for line in err.splitlines())
    return has_video, has_audio


def _probe_dims(path):
    """用 ffmpeg 探测视频分辨率，返回 (width, height)；探测不到返回 (0, 0)。"""
    ff = _ffmpeg_path()
    if not ff:
        return 0, 0
    try:
        proc = subprocess.run([ff, "-hide_banner", "-i", path],
                              capture_output=True, text=True, timeout=60,
                              encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return 0, 0
    for line in (proc.stderr or "").splitlines():
        if "Stream #" in line and "Video:" in line:
            m = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if m:
                return int(m.group(1)), int(m.group(2))
    return 0, 0


def grab_mp4(play_auth, video_id, out_mp4, timeout=600, playback_rate=4, definition=None):
    """抓取视频课 mp4。返回 (ok, msg)。

    play_auth: video_play_auth 接口返回的 play_auth（base64 JSON）。
    definition: 目标清晰度代号（来自 GetPlayInfo 的最高档），用于锁定画质。
    """
    ok, res = _grab_in_browser(play_auth, video_id, timeout=timeout,
                               playback_rate=playback_rate, definition=definition)
    if not ok:
        return False, res
    buffers = res["buffers"]
    ff = _ffmpeg_path()
    if not ff:
        return False, "未找到 ffmpeg，无法合并抓取到的音视频流"
    keep = os.environ.get("JK_KEEP_TEMP") not in (None, "", "0")
    tmp = tempfile.mkdtemp(prefix="jk_grab_")
    try:
        paths = []
        for key, data in buffers.items():
            p = os.path.join(tmp, f"{key}.mp4")
            with open(p, "wb") as f:
                f.write(data)
            paths.append((key, p))
        # 逐个探测：挑出真正的视频轨文件与音频轨文件（顺序不保证，按内容判断）
        video_path = audio_path = None
        for key, p in paths:
            has_v, has_a = _probe_streams(p)
            if keep:
                print(f"  [debug] {key}: {os.path.getsize(p)} bytes, video={has_v}, audio={has_a}")
            if has_a and not audio_path:
                audio_path = p
            if has_v and not video_path:
                video_path = p
        if not video_path:
            return False, f"抓取结果里没有视频流 (files={[k for k, _ in paths]})"
        os.makedirs(os.path.dirname(os.path.abspath(out_mp4)) or ".", exist_ok=True)

        # 合并策略（重要）：截获到的音频是 MSE 的 fMP4 分片，时间戳从 0.07s 起、
        # 且分片头信息不完整——`-c:a copy` 能读出声明的 AAC 轨，但一个采样点也写不出来
        # （ffmpeg 汇总行显示 audio:0KiB，产物只有视频轨）。所以先试无损 copy，
        # 探到没有音轨就立刻改用 `-c:a aac` 重编码音频（音频解码极快，几乎不增加耗时）。
        if audio_path:
            attempts = [
                ("copy", ["-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy"]),
                ("re-encode", ["-map", "0:v:0", "-map", "1:a:0",
                               "-c:v", "copy", "-c:a", "aac", "-b:a", "128k"]),
            ]
        else:
            attempts = [("video-only", ["-c", "copy"])]

        last_err = ""
        # 先写 .part.mp4，探测通过后再改名，避免中途失败/中断留下一个残缺的正式文件
        part_mp4 = out_mp4 + ".part.mp4"
        for tag, opts in attempts:
            cmd = [ff, "-hide_banner", "-i", video_path]
            if audio_path:
                cmd += ["-i", audio_path]
            cmd += opts + ["-y", part_mp4]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900,
                                  encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                last_err = (proc.stderr or "")[-400:]
                continue
            if not os.path.exists(part_mp4) or os.path.getsize(part_mp4) < 100000:
                last_err = "合并产物过小或缺失"
                continue
            has_v, has_a = _probe_streams(part_mp4)
            if has_v and (has_a or not audio_path):
                os.replace(part_mp4, out_mp4)
                w, h = _probe_dims(out_mp4)
                if keep:
                    print(f"  [debug] 合并方式={tag}, 视频={has_v}, 音频={has_a}")
                print(f"  已保存 {os.path.basename(out_mp4)}：{w}x{h}，"
                      f"{os.path.getsize(out_mp4) / 1048576:.1f} MB", flush=True)
                return True, out_mp4
            last_err = f"合并方式 {tag} 后仍缺音轨"
        if os.path.exists(part_mp4):
            try:
                os.remove(part_mp4)
            except OSError:
                pass
        return False, f"ffmpeg 合并失败: {last_err}"
    finally:
        if keep:
            print(f"  [debug] 临时缓冲保留在 {tmp}")
        else:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
