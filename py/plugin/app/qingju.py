"""
青橘放映室 org.xnm.cinema 2.4.3 精简 py 源
按 APK 反编译（WebView + assets JS）出的接口编写:
  主机 https://xnm.gzykzy.top
  POST /api/xnm/raw，body=base64url(IV16+AES-128-CBC(JSON{method,data,csrf}))
  method: video_list{pg,tid,class,area,lang,year,order,token}
          search{pg,text,token} / video_detail{id,sign_md5,apk_path,apk_length,token}
          secret_parse_api_url{url,player_code,token}
  响应是混淆串: base64(0x..表)+base64(密文)+尾巴，AES-CBC 零 IV 解出 JSON
  播放: 直连 m3u8 直接交；独家 YKTX 走 GET /api/jx?url=token 取直链；
        加密专线(BBA/NBY/co/co_egg/zy1080_01)走 secret_parse_api_url 取候选
        再 GET /api/parse/{btjson|xmy|kafei|ck}?url=候选，JSON url 才算成功。
        2026-12-25 实测专线解析只回加密串/400（官方 JS 同逻辑也解不出），
        故静态移到详情最后，线保留、各线各的，服务端恢复后改版恢复顺序。
  parse=0 不嗅探，播放头不带 Referer，失败返回空不换线。
"""
import base64
import gzip
import json
import math
import os
import re
import ssl
import time
import urllib.parse
import urllib.request

try:
    from base.spider import Spider as _BaseSpider
except Exception:
    _BaseSpider = object

BASE = "https://xnm.gzykzy.top"
KEY = bytes.fromhex("ec4a942193a76dbdeb25362c9bb6a1f4")
SIGN_MD5 = "1dda11e52ac41872c38e906c12f8d67c"
APK_PATH = ("/data/app/~~evykSgV77RBHeiDrRMCf0g==/"
            "com.jinrisyxj.measure.xnme-R6OKVqr3PYJASERNu09GJA==/base.apk")
APK_LEN = 44084746
UA = ("Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36 XNMMobile")
PAGE_LIMIT = 21
CATS = [("21", "电影"), ("20", "电视剧"), ("22", "综艺"),
        ("23", "动漫"), ("24", "儿童"), ("26", "短剧")]
# 服务端解析已坏的加密专线，静态移后（不动态探测）
DEAD = {"BBA", "NBY", "co", "co_egg", "zy1080_01"}
PARSE_SEG = {"BBA": "btjson", "NBY": "xmy", "co": "kafei",
             "co_egg": "kafei", "YKTX": "jx"}
# 官方 APP 对这些 CDN 走站内 /api/stream 代理（直连常 403/404），照此交代理直链
PROXY = {"svip.tyghyj.com": "/api/stream/svip",
         "omts.tc.qq.com": "/api/stream/qq",
         "log.alibabacloud.vip": "/api/stream/ali",
         "1f.youku.icu": "/api/stream/yk",
         "v.cdnlz14.com": "/api/stream/cdnlz",
         "vip.ffzy-plays.com": "/api/stream/ffzy",
         "43.248.96.62:9090": "/api/stream/nby",
         "111.170.9.17:9090": "/api/stream/nby",
         "111.170.141.203:9090": "/api/stream/nby"}


def _proxify(url):
    u = urllib.parse.urlparse(url)
    proxy = PROXY.get(u.netloc) or PROXY.get(u.hostname or "")
    if not proxy and u.port == 9090 and re.fullmatch(
            r"\d+\.\d+\.\d+\.\d+", u.hostname or ""):
        proxy = "/api/stream/nby"
    if not proxy:
        return url
    out = BASE + proxy + u.path
    return out + ("?" + u.query if u.query else "")

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE
_opener = urllib.request.build_opener(
    urllib.request.ProxyHandler(),
    urllib.request.HTTPSHandler(context=_ctx))


# ---- 纯 Python AES-128（客户端无 Crypto 库）----
def _gf(a, b):
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        a = (a << 1 & 255) ^ (27 if a & 128 else 0)
        b >>= 1
    return r


def _inv(a):
    if not a:
        return 0
    n = 1
    for _ in range(254):
        n = _gf(n, a)
    return n


_SBOX = []
_INV = [0] * 256
for _e in range(256):
    _n = _inv(_e)
    _a = _n
    for _o in range(1, 5):
        _a ^= ((_n << _o) | (_n >> (8 - _o))) & 255
    _a ^= 99
    _SBOX.append(_a)
    _INV[_a] = _e
_RCON = [1, 2, 4, 8, 16, 32, 64, 128, 27, 54]
_MUL = {c: [_gf(x, c) for x in range(256)] for c in (1, 2, 3, 9, 11, 13, 14)}


def _expand(key):
    w = bytearray(176)
    w[:16] = key
    a, o = 16, 0
    while a < 176:
        s, c, u, f = w[a - 4], w[a - 3], w[a - 2], w[a - 1]
        if a % 16 == 0:
            s, c, u, f = _SBOX[c] ^ _RCON[o], _SBOX[u], _SBOX[f], _SBOX[s]
            o += 1
        w[a] = w[a - 16] ^ s
        w[a + 1] = w[a - 15] ^ c
        w[a + 2] = w[a - 14] ^ u
        w[a + 3] = w[a - 13] ^ f
        a += 4
    return w


_W = _expand(KEY)


def _enc_block(blk):
    e = [blk[i] ^ _W[i] for i in range(16)]
    for rnd in range(1, 11):
        e = [_SBOX[x] for x in e]
        e = _shift(e, 1)
        if rnd < 10:
            e = _mix(e, (2, 3, 1, 1))
        e = [e[i] ^ _W[rnd * 16 + i] for i in range(16)]
    return bytes(e)


def _shift(e, left):
    out = [0] * 16
    for r in range(4):
        for c in range(4):
            src = (c + r) % 4 if left else (c - r) % 4
            out[r + 4 * c] = e[r + 4 * src]
    return out


def _mix(e, coef):
    out = [0] * 16
    for c in range(4):
        col = e[4 * c:4 * c + 4]
        for r in range(4):
            v = 0
            for k in range(4):
                v ^= _MUL[coef[(k - r) % 4]][col[k]]
            out[4 * c + r] = v
    return out


def _dec_block(blk):
    e = [blk[i] ^ _W[160 + i] for i in range(16)]
    for rnd in range(9, 0, -1):
        e = _shift(e, 0)
        e = [_INV[x] for x in e]
        e = [e[i] ^ _W[rnd * 16 + i] for i in range(16)]
        e = _mix(e, (14, 11, 13, 9))
    e = _shift(e, 0)
    e = [_INV[x] for x in e]
    return bytes(e[i] ^ _W[i] for i in range(16))


def _aes_cbc_enc(data, iv):
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    out, prev = b"", iv
    for i in range(0, len(data), 16):
        blk = bytes(data[i + j] ^ prev[j] for j in range(16))
        prev = _enc_block(blk)
        out += prev
    return out


def _aes_cbc_dec(data, iv=b"\0" * 16):
    out, prev = b"", iv
    for i in range(0, len(data) - 15, 16):
        blk = data[i:i + 16]
        dec = _dec_block(blk)
        out += bytes(dec[j] ^ prev[j] for j in range(16))
        prev = blk
    return out


def _unpad(b):
    if b and 1 <= b[-1] <= 16 and len(b) > b[-1] \
            and all(x == b[-1] for x in b[-b[-1]:]):
        return b[:-b[-1]]
    return b


def _b64d(s):
    s = re.sub(r"[^A-Za-z0-9+/]", "", s.replace("-", "+").replace("_", "/"))
    s += "=" * ((4 - len(s) % 4) % 4)
    try:
        return base64.b64decode(s)
    except Exception:
        return None


def _fetch(url, data=None, timeout=12, headers=None):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with _opener.open(req, timeout=timeout) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8", "ignore")


def _extract_json(s):
    n = s.find("{")
    if n < 0:
        return None
    depth, instr, esc = 0, False, False
    for i in range(n, len(s)):
        ch = s[i]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[n:i + 1])
                except Exception:
                    return None
    return None


def _partial(txt):
    a = {}
    o = txt.find('"vod_info"')
    if o >= 0:
        h = _extract_json("{" + txt[o:])
        if h and h.get("vod_info"):
            return h
    s = txt.find('"data":[')
    if s >= 0:
        f = txt[s + 7:]
        h = f.rfind('],"total"')
        if h > 0:
            try:
                a["data"] = json.loads(f[:h + 1])
            except Exception:
                a["data"] = []
    m = re.search(r'"total":(\d+)', txt)
    if m:
        a["total"] = int(m.group(1))
    m = re.search(r'"page":(\d+),"pagecount":(\d+)', txt)
    if m:
        a["page"], a["pagecount"] = int(m.group(1)), int(m.group(2))
    if a.get("vod_info") or a.get("data") or a.get("total"):
        return a
    o = txt.find("{")
    if o >= 0:
        s2 = _extract_json(txt[o:])
        if isinstance(s2, dict):
            return s2
    return a


def _decode_resp(n):
    """混淆响应 -> dict（照官方 JS 的 B6/F6 逻辑）。"""
    n = (n or "").strip()
    if n.startswith("{"):
        try:
            return json.loads(n)
        except Exception:
            return {}
    if len(n) < 40:
        return {}
    o = n[:-24]
    rest = None
    for c in range(4, min(len(o) - 32, 8192) + 1):
        u = _b64d(o[:c])
        if not u or len(u) < 2 or u[:2] != b"0x":
            continue
        if not re.fullmatch(r"(0x[0-9a-f]+)+", u.decode("utf-8","ignore")):
            continue
        h = _b64d(o[c:])
        if not h or len(h) <= 28 or (len(h) - 12) % 16:
            continue
        g = (len(h) - 12) // 16 * 16
        if g < 16:
            continue
        v = _unpad(_aes_cbc_dec(h[12:12 + g])).decode("utf-8","ignore")
        if '"vod' in v or '"page"' in v or '"total"' in v \
                or re.match(r'\s*\{"code"', v):
            rest = h
            break
    if rest is None:
        return {}
    a = len(rest) % 16
    cand = [12] + ([16, 0, a] if a == 0 else [a])
    seen = []
    for s_ in cand:
        if s_ in seen or (len(rest) - s_) % 16:
            continue
        seen.append(s_)
        c = (len(rest) - s_) // 16 * 16
        if c <= 0:
            continue
        txt = _unpad(_aes_cbc_dec(rest[s_:s_ + c])).decode("utf-8","ignore")
        res = _partial(txt)
        if res.get("vod_info") or res.get("data") \
                or res.get("total") or res.get("code"):
            return res
    return {}


def _decode_fb(n):
    """secret_parse_api_url 响应 -> 候选串列表（照官方 JS FB）。"""
    n = (n or "").strip()
    out = []
    if len(n) <= 40:
        return out
    o = n[:-24]
    for s_ in range(4, len(o) - 32):
        c = _b64d(o[:s_])
        if not c or c[:2] != b"0x":
            continue
        if not re.fullmatch(r"(0x[0-9a-f]+)+", c.decode("utf-8","ignore")):
            continue
        f = _b64d(o[s_:])
        if not f or len(f) < 32:
            continue
        hs = [len(f) % 16]
        if len(f) % 16 == 0:
            hs.append(16)
        for g in hs:
            y = (len(f) - g) // 16 * 16
            if y < 32:
                continue
            out.append(_unpad(_aes_cbc_dec(f[g:g + y])).decode("utf-8","ignore"))
    return out


def _api(method, data, timeout=12):
    iv = os.urandom(16)
    plain = json.dumps({"method": method, "data": data,
                        "csrf": int(time.time() * 1000)},
                       separators=(",", ":"), ensure_ascii=False).encode()
    body = base64.urlsafe_b64encode(
        iv + _aes_cbc_enc(plain, iv)).decode().rstrip("=")
    txt = _fetch(BASE + "/api/xnm/raw", data=body.encode(),
                 timeout=timeout,
                 headers={"Content-Type": "text/plain; charset=latin1"})
    return txt


def _item(v):
    return {"vod_id": str(v.get("vod_id") or ""),
            "vod_name": v.get("vod_name") or "",
            "vod_pic": v.get("vod_pic") or "",
            "vod_remarks": v.get("vod_remarks") or "",
            "vod_year": str(v.get("vod_year") or ""),
            "vod_area": v.get("vod_area") or "",
            "vod_actor": v.get("vod_actor") or ""}


def _filters():
    def opts(vals):
        return [{"n": v, "v": v} for v in vals]
    f = [
        {"key": "order", "name": "排序",
         "value": [{"n": "最新", "v": "最新"}, {"n": "最热", "v": "最热"},
                   {"n": "好评", "v": "好评"}]},
        {"key": "class", "name": "类型",
         "value": [{"n": "全部", "v": ""}] + opts(
             ["喜剧", "爱情", "动作", "科幻", "恐怖", "剧情", "战争",
              "犯罪", "动画", "古装", "悬疑", "国产"])},
        {"key": "area", "name": "地区",
         "value": [{"n": "全部", "v": ""}] + opts(
             ["大陆", "香港", "台湾", "美国", "韩国", "日本",
              "泰国", "英国", "法国", "印度", "内地"])},
        {"key": "year", "name": "年份",
         "value": [{"n": "全部", "v": ""}] + opts(
             [str(y) for y in range(2026, 2017, -1)])},
        {"key": "lang", "name": "语言",
         "value": [{"n": "全部", "v": ""}] + opts(
             ["国语", "粤语", "英语", "韩语", "日语"])},
    ]
    return {tid: f for tid, _ in CATS}


class Spider(_BaseSpider):
    def getName(self):
        return "青橘放映室┃[py]"

    def init(self, extend=""):
        pass

    def homeContent(self, filter):
        items = []
        try:
            j = _decode_resp(_api("video_list", {
                "pg": 1, "tid": 21, "class": "", "area": "", "lang": "",
                "year": "", "order": "最热", "token": ""}))
            items = [_item(v) for v in j.get("data") or []]
        except Exception:
            pass
        return {"class": [{"type_id": t, "type_name": n} for t, n in CATS],
                "filters": _filters(), "list": items}

    def homeVideoContent(self):
        return self.homeContent(False)

    def categoryContent(self, tid, pg, filter, extend):
        try:
            page_no = max(1, int(pg))
        except Exception:
            page_no = 1
        ext = extend or {}
        try:
            j = _decode_resp(_api("video_list", {
                "pg": page_no, "tid": int(tid),
                "class": ext.get("class") or "",
                "area": ext.get("area") or "",
                "lang": ext.get("lang") or "",
                "year": ext.get("year") or "",
                "order": ext.get("order") or "最新", "token": ""}))
        except Exception:
            j = {}
        items, seen = [], set()
        for v in j.get("data") or []:
            it = _item(v)
            if it["vod_id"] and it["vod_id"] not in seen:
                seen.add(it["vod_id"])
                items.append(it)
        total = int(j.get("total") or len(items))
        pc = int(j.get("pagecount") or 0) or \
            max(page_no, math.ceil(total / PAGE_LIMIT))
        return {"list": items, "page": page_no, "pagecount": pc,
                "limit": PAGE_LIMIT, "total": total}

    def detailContent(self, array):
        vid = str(array[0]) if isinstance(array, (list, tuple)) else str(array)
        try:
            j = _decode_resp(_api("video_detail", {
                "id": int(vid), "sign_md5": SIGN_MD5, "apk_path": APK_PATH,
                "apk_length": APK_LEN, "token": ""}, timeout=20))
        except Exception:
            return {"list": []}
        v = j.get("vod_info") or {}
        if not v:
            return {"list": []}
        entries = []
        for line in v.get("vod_url_with_player") or []:
            code = line.get("code") or ""
            name = line.get("name") or code or "在线播放"
            m = re.match(r"https?://[^/]+/([a-z0-9_]+)",
                         line.get("parse_api") or "", re.I)
            seg = m.group(1).lower() if m else PARSE_SEG.get(code, "")
            secret = "1" if line.get("parse_secret") else "0"
            eps = []
            for part in str(line.get("url") or "").split("#"):
                if "$" not in part:
                    continue
                ep_name, token = part.split("$", 1)
                eid = "@@".join([code, seg, secret,
                                 urllib.parse.quote(token.strip(), safe="")])
                eps.append("{}${}".format(ep_name.strip() or "播放", eid))
            if eps:
                entries.append((name, "#".join(eps), code))
        entries = ([e for e in entries if e[2] not in DEAD]
                   + [e for e in entries if e[2] in DEAD])
        item = _item(v)
        item.update({
            "type_name": "", "vod_director": v.get("vod_director") or "",
            "vod_content": v.get("vod_content") or v.get("vod_blurb") or "",
            "vod_play_from": "$$$".join(e[0] for e in entries),
            "vod_play_url": "$$$".join(e[1] for e in entries),
        })
        return {"list": [item]}

    def searchContent(self, key, quick, pg="1"):
        try:
            page_no = max(1, int(pg))
        except Exception:
            page_no = 1
        try:
            j = _decode_resp(_api("search", {
                "pg": page_no, "text": str(key), "token": ""}))
        except Exception:
            j = {}
        items, seen = [], set()
        for v in j.get("data") or []:
            it = _item(v)
            if it["vod_id"] and it["vod_id"] not in seen:
                seen.add(it["vod_id"])
                items.append(it)
        total = int(j.get("total") or len(items))
        return {"list": items, "page": page_no,
                "pagecount": max(page_no, math.ceil(total / 20)),
                "limit": 20, "total": total}

    def _parse_get(self, seg, cand):
        endpoint = "/api/jx" if seg == "jx" else "/api/parse/" + seg
        txt = _fetch(BASE + endpoint + "?url=" +
                     urllib.parse.quote(cand, safe=""), timeout=10)
        j = json.loads(txt)
        url = str(j.get("url") or "")
        return url if url.startswith("http") else ""

    def _resolve(self, code, seg, secret, token):
        if token.startswith("http"):
            return token
        if not seg:
            seg = PARSE_SEG.get(code, "")
        if not seg:
            return ""
        if secret != "1":
            # 独家等非加密线：token 直传解析接口（官方 H6 重试逻辑收紧）
            for _ in range(3):
                try:
                    url = self._parse_get(seg, token)
                    if url:
                        return url
                except Exception:
                    pass
            return ""
        # 加密专线：secret 取候选再解析，只认 JSON url（官方 HB 12 次收紧到 2 次）
        for _ in range(2):
            try:
                txt = _api("secret_parse_api_url", {
                    "url": token, "player_code": code, "token": ""},
                    timeout=10)
            except Exception:
                continue
            cands = set()
            for f in _decode_fb(txt):
                for m in re.finditer(r'"data":"([A-Za-z0-9+/=_-]{40,})"', f):
                    cands.add(m.group(1))
                for m in re.finditer(r"[A-Za-z0-9+/]{40,}={0,2}", f):
                    cands.add(m.group(0))
            for cand in sorted(cands, key=len, reverse=True)[:3]:
                try:
                    url = self._parse_get(seg, cand)
                    if url:
                        return url
                except Exception:
                    pass
        return ""

    def playerContent(self, flag, id, vipFlags):
        # 取直链 parse=0，不嗅探；各线各的，只解析所选线，失败返回空
        raw = str(id).strip()
        if "$" in raw and "@@" in raw.split("$", 1)[1]:
            raw = raw.split("$", 1)[1].strip()
        parts = raw.split("@@")
        if len(parts) != 4:
            if raw.startswith("http"):
                return {"parse": 0, "url": raw,
                        "header": {"User-Agent": UA}}
            return {"parse": 0, "url": ""}
        code, seg, secret, token = parts
        token = urllib.parse.unquote(token)
        try:
            url = _proxify(self._resolve(code, seg, secret, token))
        except Exception:
            url = ""
        if not url:
            return {"parse": 0, "url": ""}
        return {"parse": 0, "url": url, "header": {"User-Agent": UA}}

    def localProxy(self, param):
        return None

    def isVideoFormat(self, url):
        return bool(re.search(r"\.(m3u8|mp4|mpd)(\?|$)", url or "", re.I))

    def manualVideoCheck(self):
        return False
