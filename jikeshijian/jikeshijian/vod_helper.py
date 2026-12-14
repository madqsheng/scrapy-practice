"""极客时间视频课播放链路辅助模块。

播放链路（与网页播放器一致）：
  1. video_play_auth  (POST time.geekbang.org/serv/v3/source_auth/video_play_auth)
       -> 返回 play_auth（base64 编码的 JSON，内含 STS 临时凭证 + 区域 + AuthInfo + VideoId）
  2. 从 play_auth 解析 STS 凭证，按阿里云 OpenAPI(RPC) 规范自签名，构造
     GetPlayInfo (GET vod.<region>.aliyuncs.com) 请求
       -> 返回 m3u8 播放地址 + 各档位清晰度（LD/SD/HD）+ Plaintext
  3. m3u8 分片是「AliyunVoDEncryption」私有加密的，不能直接下载解密（原因见
     文件末尾第 5 节），所以真正的取流交给 vod_grabber：在浏览器里播一遍，
     于 MSE 的 appendBuffer 处截获播放器解密后的明文，再拼成 mp4。

注意：play_auth / STS 令牌约 4 分钟过期，因此「鉴权 -> 取播放地址 -> 开始下载」
必须在同一次爬取内连续完成，不能先把地址存下来以后再下。
"""

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import uuid

try:
    import requests
except ImportError:  # pragma: no cover - requests 在运行环境一定存在
    requests = None


# --------------------------------------------------------------------------- #
# 1. play_auth 解析
# --------------------------------------------------------------------------- #
def parse_play_auth(play_auth):
    """把 play_auth（base64 编码的 JSON）解码成 dict。

    返回 dict 含：AccessKeyId / AccessKeySecret / SecurityToken / Region /
    ExpiryTime / MediaId / PlayDomain / AuthInfo(字符串) / VideoMeta 等。
    geekbang 的 play_auth 是**单层** base64(JSON)；这里做一点容错（含 URL-safe
    变体、以及偶尔出现的 JWT 三段式）。
    """
    if not play_auth:
        raise ValueError("play_auth 为空")
    raw = play_auth.strip()

    # 优先：标准 base64(JSON)
    try:
        return json.loads(_b64decode(raw))
    except Exception:
        pass

    # 兜底：JWT 三段式 header.payload.signature
    if raw.count(".") == 2:
        try:
            payload = raw.split(".")[1]
            return json.loads(_b64decode(payload))
        except Exception:
            pass

    raise ValueError("无法解析 play_auth（既不是 base64(JSON) 也不是 JWT）")


def _b64decode(s):
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)


# --------------------------------------------------------------------------- #
# 2. GetPlayInfo 签名与 URL 构造（阿里云 OpenAPI RPC 规范）
# --------------------------------------------------------------------------- #
def _percent_encode(s):
    """阿里云 percentEncode：除 A-Za-z0-9-_.~ 外全部按 RFC3986 编码（大写十六进制）。

    Python 标准库 urllib.parse.quote(safe='') 正好满足：保留字母数字与 -_.~，
    其余（含空格、/、=、+、{、}、:、,、" 等）都编码。
    """
    from urllib.parse import quote
    return quote(str(s), safe="")


def _locate_node():
    """定位 node 可执行文件：VOD_NODE_BIN 环境变量 > PATH > WorkBuddy managed node。"""
    env = os.environ.get("VOD_NODE_BIN")
    if env and os.path.exists(env):
        return env
    p = shutil.which("node")
    if p:
        return p
    import glob
    for cand in glob.glob(os.path.expanduser(
            "~/.workbuddy/binaries/node/versions/*/node.exe")):
        return cand
    return None


def _locate_jsdom():
    """定位 jsdom 包所在目录（作为 NODE_PATH）：VOD_JSDOM_PATH > 项目内 > WorkBuddy workspace。"""
    env = os.environ.get("VOD_JSDOM_PATH")
    if env and os.path.isdir(env):
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (
        os.path.join(here, "..", "node_modules"),
        os.path.join(here, "..", "..", "node_modules"),
        os.path.expanduser("~/.workbuddy/binaries/node/workspace/node_modules"),
    ):
        if os.path.isdir(os.path.join(cand, "jsdom")):
            return cand
    return None


def _gen_vod_rand():
    """生成阿里云 VOD 加密视频 GetPlayInfo 的 Rand 参数。

    关键：Rand 不是随机字节，而是 Aliplayer 2.8.2 加密分支
    `_sce_lgtcaygl(_sce_r_skjhfnck())` 的输出（64 字节随机数的加密结果，算法与密钥
    封装在阿里云 jsvm 虚拟机里，静态无法复现）。UUID、短 base64、随机 64 字节
    base64 都会被服务端拒绝（InvalidParameter: Rand is not valid）。
    这里通过 Node + jsdom 真实运行 Aliplayer 加密模块生成（约 2 秒/次）。
    """
    node = _locate_node()
    if not node:
        raise RuntimeError(
            "未找到 node：视频 Rand 需由 Aliplayer 的 jsvm 生成。"
            "请安装 Node.js，或用 VOD_NODE_BIN 指定路径。")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_gen_vod_rand.js")
    if not os.path.exists(script):
        raise RuntimeError("缺少 _gen_vod_rand.js（Aliplayer Rand 生成脚本）")
    env = os.environ.copy()
    jsdom_path = _locate_jsdom()
    if jsdom_path:
        env["NODE_PATH"] = jsdom_path
    try:
        proc = subprocess.run(
            [node, script], capture_output=True, text=True,
            timeout=60, env=env, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        raise RuntimeError("生成 Rand 超时（node 60s）")
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if "Cannot find module 'jsdom'" in err:
            raise RuntimeError(
                "生成 Rand 失败：node 找不到 jsdom 模块。"
                f"请在 {os.path.dirname(script)} 目录执行 `npm install jsdom`"
                "（或设置环境变量 VOD_JSDOM_PATH 指向已安装 jsdom 的 node_modules 目录）"
            )
        raise RuntimeError(f"生成 Rand 失败（node）：{err[:300]}")
    rand = proc.stdout.strip()
    if len(rand) != 88:
        raise RuntimeError(f"生成 Rand 格式异常（长度 {len(rand)}，应为 88）：{rand[:50]}")
    return rand


def build_get_play_info_url(play_auth_obj, video_id):
    """根据 play_auth 解析出的凭证，构造已签名的 GetPlayInfo GET URL。

    video_id 既可用文章里的 video_id，也可直接用 play_auth 里的 MediaId（两者一致）。
    返回的 URL 直接喂给 scrapy.Request(method='GET') 即可。
    """
    access_key_id = play_auth_obj["AccessKeyId"]
    access_key_secret = play_auth_obj["AccessKeySecret"]
    security_token = play_auth_obj["SecurityToken"]
    region = play_auth_obj.get("Region") or "cn-shanghai"
    auth_info = play_auth_obj.get("AuthInfo")
    if isinstance(auth_info, (dict, list)):
        auth_info = json.dumps(auth_info, separators=(",", ":"))

    params = {
        "Action": "GetPlayInfo",
        "AuthInfo": auth_info or "",
        "AuthTimeout": "7200",
        "Channel": "HTML5",
        "Definition": "",
        "Format": "JSON",
        "Formats": "",
        "PlayConfig": "{}",
        "PlayerVersion": "2.8.2",
        # Rand：阿里云播放器协议要求，加密视频必须是 Aliplayer jsvm 生成的
        # 64 字节加密串（88 字符 base64）。UUID/短 base64/纯随机字节都会被拒
        # （InvalidParameter: Rand is not valid），故用 Node 跑官方加密模块生成。
        "Rand": _gen_vod_rand(),
        "ReAuthInfo": "{}",
        "SecurityToken": security_token,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "StreamType": "video",
        "Version": "2017-03-21",
        "VideoId": video_id,
        "AccessKeyId": access_key_id,
    }
    # 若 play_auth 里带了 MediaId 且与 video_id 不同（一般相同），以 video_id 为准即可。

    # 1) 按 key 升序拼 canonical query
    ordered = sorted(params.items(), key=lambda kv: kv[0])
    canonical = "&".join(
        f"{_percent_encode(k)}={_percent_encode(v)}" for k, v in ordered
    )
    # 2) StringToSign
    string_to_sign = "GET&" + _percent_encode("/") + "&" + _percent_encode(canonical)
    # 3) Signature = Base64(HMAC-SHA1(AccessKeySecret + "&", StringToSign))
    signature = base64.b64encode(
        hmac.new(
            (access_key_secret + "&").encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
    ).decode("ascii")
    params["Signature"] = signature

    host = f"vod.{region}.aliyuncs.com"
    query = "&".join(
        f"{_percent_encode(k)}={_percent_encode(v)}" for k, v in params.items()
    )
    return f"https://{host}/?{query}"


# --------------------------------------------------------------------------- #
# 3. 清晰度选择
# --------------------------------------------------------------------------- #
# 阿里云清晰度代号由低到高：FD(流畅) < LD(标清) < SD(高清) < HD(超清) < OD(原画)
# < 2K < 4K。但代号与实际分辨率并不严格对应（实测「Agent Skill」这门课：
# LD=960x540、SD=1280x720、HD=1920x1080），所以以 Height/Width 为主排序依据，
# 代号只用来兜底/展示。
_DEF_RANK = {"FD": 0, "LD": 1, "SD": 2, "HD": 3, "OD": 4, "2K": 5, "4K": 6}


def pick_best_play_info(play_list):
    """从 GetPlayInfo 的 PlayInfoList 里挑「最清晰」的一路。

    返回 dict（definition/width/height/bitrate/size/format/play_url），
    play_list 为空或不含视频流时返回 None。
    """
    best = None
    best_key = None
    for info in play_list or []:
        if not isinstance(info, dict):
            continue
        if str(info.get("StreamType") or "video").lower() != "video":
            continue
        if not info.get("PlayURL"):
            continue
        try:
            h = int(info.get("Height") or 0)
        except (TypeError, ValueError):
            h = 0
        try:
            w = int(info.get("Width") or 0)
        except (TypeError, ValueError):
            w = 0
        try:
            br = float(info.get("Bitrate") or 0)
        except (TypeError, ValueError):
            br = 0.0
        def_code = str(info.get("Definition") or "").upper()
        key = (h, w, br, _DEF_RANK.get(def_code, -1))
        if best_key is None or key > best_key:
            best_key = key
            best = {
                "definition": def_code,
                "width": w,
                "height": h,
                "bitrate": br,
                "size": info.get("Size") or 0,
                "format": info.get("Format") or "",
                "play_url": info.get("PlayURL") or "",
            }
    return best


# --------------------------------------------------------------------------- #
# 4. 下载 m3u8 + 解密合并为 mp4
# --------------------------------------------------------------------------- #
def find_ffmpeg(preferred="ffmpeg"):
    """定位可用的 ffmpeg 可执行文件。

    优先级：
      1) 环境变量 FFMPEG_BIN（显式指定绝对路径最稳）
      2) PATH 里的 ffmpeg（shutil.which）
      3) 项目自带 tools/ffmpeg/bin/ffmpeg.exe
      4) pip 包 imageio-ffmpeg 自带的静态 ffmpeg（最省事：pip install imageio-ffmpeg）
      5) 常见「自带 ffmpeg」的第三方软件目录（剪映 JianyingPro、Krita、conda 等，
         用版本无关的通配符，避免写死版本号）。很多用户机器上已经躺着一个真 ffmpeg，
         只是没加进 PATH——这里自动找到它，省去用户手动安装。
    返回绝对路径；都找不到返回 None。
    """
    env = os.environ.get("FFMPEG_BIN")
    if env and os.path.exists(env):
        return env
    if preferred and preferred != "ffmpeg" and os.path.exists(preferred):
        return preferred
    p = shutil.which(preferred or "ffmpeg")
    if p:
        return p

    # 项目自带
    here = os.path.dirname(os.path.abspath(__file__))
    for rel in (("..", "tools", "ffmpeg", "bin", "ffmpeg.exe"),
                ("..", "tools", "ffmpeg.exe")):
        cand = os.path.normpath(os.path.join(here, *rel))
        if os.path.exists(cand):
            return cand

    # imageio-ffmpeg 自带静态 ffmpeg（当前解释器装了就能直接用）
    try:
        import imageio_ffmpeg  # type: ignore
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:  # noqa: BLE001 - 未安装/不可用都继续往下找
        pass

    import glob
    import sys
    candidates = [
        # 同解释器 site-packages 里 imageio-ffmpeg 的二进制（import 失败时的兜底）
        os.path.join(os.path.dirname(sys.executable), "Lib", "site-packages",
                     "imageio_ffmpeg", "binaries", "ffmpeg-*.exe"),
        os.path.expanduser(
            "~/miniconda3/Lib/site-packages/imageio_ffmpeg/binaries/ffmpeg-*.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\JianyingPro\Apps\*\ffmpeg.exe"),
        r"D:\software\Krita*\bin\ffmpeg.exe",
        r"D:\software\miniconda\Library\bin\ffmpeg.exe",
        r"D:\software\miniconda\Scripts\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ]
    for pat in candidates:
        for hit in sorted(glob.glob(pat), reverse=True):
            if os.path.exists(hit):
                return hit
    return None


def ffmpeg_available(ffmpeg_bin="ffmpeg"):
    return find_ffmpeg(ffmpeg_bin) is not None


def _proxy_dict():
    """从环境变量读取代理，供 requests / ffmpeg 使用。"""
    proxies = {}
    for proto in ("http", "https"):
        env = os.environ.get(proto.upper() + "_PROXY") or os.environ.get(
            proto.upper() + "_PROXY"
        )
        if env:
            proxies[proto] = env
    return proxies or None


# --------------------------------------------------------------------------- #
# 5. 为什么不做「直接下载 m3u8 分片」
# --------------------------------------------------------------------------- #
# 2026-12 实测结论（「Agent Skill 重构传统 SOP」，第 3 讲）：
#   - GetPlayInfo 三个档位都是 Format=m3u8 + Encrypt=1 +
#     EncryptType=AliyunVoDEncryption，没有未加密的 mp4 直链；
#   - 分片文件的 TS 头（0x47 / PID / PMT）是明文，看起来像没加密，
#     但取出 ES 后：视频 PID 里 1.5MB 数据找不到一个 00 00 01（AnnexB 起始码），
#     音频 PID 里也没有 ADTS 的 FF F?；ffmpeg 连 -an 只拷视频都写不出 mp4 头
#     （sample rate not set / incorrect codec parameters）——说明音视频 ES 被
#     整体加密，只有 TS 封装层没加密；
#   - Plaintext（base64 -> 32 字节）不是能直接用的 AES 密钥：
#     试过 AES-128/256 × CBC/CTR/CFB/OFB 共 21 种组合，都解不出起始码；
#     它和 Rand 一起喂给阿里私有播放器（encryptType=1）由 JS 内部解密，
#     不属于标准 HLS AES-128，硬啃等于逆向播放器混淆代码。
# 结论：视频只能按「浏览器里播一遍、在 MSE appendBuffer 处截获明文」的方式拿，
# 相关实现见 vod_grabber.py。改这里的下载逻辑之前，先看上面这几条。
