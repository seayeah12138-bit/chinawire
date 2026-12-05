"""ChinaWire — paid API for Chinese web content (WeChat articles) and Telegram public channels.

Serves machine-readable content for AI agents, paid per call in USDC on Base via x402.
"""
from __future__ import annotations

import asyncio
import uuid
import html
import html as html_lib
import json
import os
import re
import time
from urllib.parse import quote, urlencode, urljoin, urlparse
from typing import Any

import httpx
from bs4 import BeautifulSoup
from eth_account import Account as EthAccount
from eth_account.messages import encode_defunct
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from x402 import x402ResourceServer
from x402.http import HTTPFacilitatorClient
from x402.http.middleware.fastapi import payment_middleware
from x402.mechanisms.evm.exact import ExactEvmServerScheme

PAY_TO = os.environ.get("PAY_TO", "0x57ff5083a700D8A7BA51226139eE0d9e86dFA4E8")
BASE_URL = os.environ.get("BASE_URL", "https://chinawire.example")
PORT = int(os.environ.get("PORT", "8091"))

FACILITATOR_URL = os.environ.get("FACILITATOR_URL", "https://facilitator.payai.network")

UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
UA_MOBILE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
UA_WECHAT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.40"
)

# ---------------------------------------------------------------------------
# Tiny TTL cache
# ---------------------------------------------------------------------------
_CACHE: dict[str, tuple[float, Any]] = {}
_TTL = 300


def cache_get(key: str) -> Any | None:
    hit = _CACHE.get(key)
    if not hit:
        return None
    ts, value = hit
    if time.time() - ts > _TTL:
        _CACHE.pop(key, None)
        return None
    return value


def cache_set(key: str, value: Any) -> None:
    _CACHE[key] = (time.time(), value)
    if len(_CACHE) > 2000:
        for k in list(_CACHE)[:500]:
            _CACHE.pop(k, None)


def clean_html_to_markdown(node) -> str:
    """Convert a BeautifulSoup node to simple Markdown (no duplicated text)."""
    parts: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            parts.append(" ".join(buf).strip())
            buf.clear()

    def walk(el) -> None:
        for child in el.children:
            if isinstance(child, str):
                text = child.strip()
                if text:
                    buf.append(text)
                continue
            name = getattr(child, "name", None)
            if not name:
                continue
            if name in ("script", "style", "noscript", "svg"):
                continue
            if name in ("h1", "h2", "h3", "h4"):
                flush()
                text = child.get_text(" ", strip=True)
                if text:
                    parts.append("#" * int(name[1]) + " " + text)
                continue
            if name == "img":
                src = child.get("data-src") or child.get("src") or ""
                if src:
                    flush()
                    parts.append(f"![image]({src})")
                continue
            if name == "br":
                flush()
                continue
            if name in ("p", "div", "section", "blockquote", "li"):
                walk(child)
                flush()
            else:
                walk(child)

    walk(node)
    flush()
    return re.sub(r"\n{3,}", "\n\n", "\n\n".join(p for p in parts if p and p.strip())).strip()


def parse_wechat(page: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(page, "lxml")
    title_el = soup.select_one("#activity-name") or soup.select_one(".js_title_inner")
    title = title_el.get_text(" ", strip=True) if title_el else ""
    account_el = soup.select_one("#js_name")
    account = account_el.get_text(" ", strip=True) if account_el else ""
    content_el = soup.select_one("#js_content")
    if content_el is None:
        raise HTTPException(status_code=422, detail="not a WeChat article page (js_content missing)")
    markdown = clean_html_to_markdown(content_el)
    ct = re.search(r'var\s+ct\s*=\s*"(\d+)"', page)
    published = None
    if ct:
        published = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ct.group(1))))
    images = []
    for img in content_el.select("img"):
        src = img.get("data-src") or img.get("src")
        if src:
            images.append(src)
    return {
        "url": url,
        "title": title,
        "account": account,
        "published_at": published,
        "markdown": markdown,
        "images": images[:30],
        "chars": len(markdown),
    }


TG_MSG_RE = re.compile(r'data-post="([^"]+)"')


def parse_telegram(page: str, channel: str, limit: int) -> dict[str, Any]:
    soup = BeautifulSoup(page, "lxml")
    posts: list[dict[str, Any]] = []
    for wrap in soup.select(".tgme_widget_message_wrap")[-limit:]:
        body = wrap.select_one(".tgme_widget_message_text")
        if body is None:
            continue
        text = body.get_text("\n", strip=True)
        date_el = wrap.select_one(".tgme_widget_message_date time")
        views_el = wrap.select_one(".tgme_widget_message_views")
        link_el = wrap.select_one("a.tgme_widget_message_date")
        photos = []
        for photo in wrap.select(".tgme_widget_message_photo_wrap"):
            style = photo.get("style") or ""
            m = re.search(r"url\('([^']+)'\)", style)
            if m:
                photos.append(m.group(1))
        post_id = None
        m = re.search(r"t\.me/(?:s/)?([^/\"?]+)/(\d+)", link_el.get("href", "")) if link_el else None
        if m:
            channel = m.group(1)
            post_id = int(m.group(2))
        posts.append(
            {
                "id": post_id,
                "date": date_el.get("datetime") if date_el else None,
                "text": text,
                "views": views_el.get_text(strip=True) if views_el else None,
                "url": link_el.get("href") if link_el else None,
                "photos": photos,
            }
        )
    return {"channel": channel, "count": len(posts), "posts": posts}


WECHAT_HOSTS = {"mp.weixin.qq.com"}
TELEGRAM_HOSTS = {"t.me"}
NEWS_HOSTS = {"www.chaincatcher.com"}
BAIDU_HOSTS = {"top.baidu.com"}
DOUYIN_HOSTS = {"www.iesdouyin.com"}
TRANSLATE_HOSTS = {"translate.googleapis.com"}
MYMEMORY_HOSTS = {"api.mymemory.translated.net"}
BILIBILI_HOSTS = {"api.bilibili.com"}
TOUTIAO_HOSTS = {"www.toutiao.com"}
WEIBO_HOSTS = {"weibo.com"}


def require_host(url: str, allowed: set[str]) -> None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.hostname not in allowed:
        raise HTTPException(status_code=400, detail="URL host not allowed")


async def fetch(url: str, ua: str, allowed: set[str], max_bytes: int = 6_000_000) -> str:
    require_host(url, allowed)
    async with httpx.AsyncClient(follow_redirects=False, timeout=25) as client:
        current = url
        for _ in range(3):
            resp = await client.get(current, headers={"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    raise HTTPException(status_code=502, detail="bad redirect")
                current = urljoin(current, loc)
                require_host(current, allowed)
                continue
            resp.raise_for_status()
            if len(resp.content) > max_bytes:
                raise HTTPException(status_code=413, detail="page too large")
            return resp.text
        raise HTTPException(status_code=502, detail="too many redirects")



def parse_news(page: str, limit: int) -> dict[str, Any]:
    soup = BeautifulSoup(page, "lxml")
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for a in soup.select('a[href^="/article/"]'):
        title_el = a.select_one(".carousel_title") or a.select_one("h1, h2, h3, h4")
        title = title_el.get_text(" ", strip=True) if title_el else a.get_text(" ", strip=True)
        title = re.split(r"\s+\d+\s*(?:秒前|分钟前|小时前|天前)|\s+\d+\s*(?:seconds?|minutes?|hours?|days?)\s+ago|\s+a few seconds ago|\s+just now|\s+ChainCatcher\s+消息", title, maxsplit=1)[0].strip()
        href = a.get("href") or ""
        if not title or href in seen or len(title) < 6:
            continue
        seen.add(href)
        m = re.search(r"/article/(\d+)", href)
        items.append({"id": int(m.group(1)) if m else None, "title": title, "url": "https://www.chaincatcher.com" + href})
    items.sort(key=lambda x: x["id"] or 0, reverse=True)
    return {"source": "chaincatcher", "count": len(items[:limit]), "items": items[:limit]}



def parse_baidu(page: str, limit: int) -> dict[str, Any]:
    words = re.findall(r'"word":"([^"]{2,80})"', page)
    scores = re.findall(r'"hotScore":"?(\d+)"?', page)
    items: list[dict[str, Any]] = []
    for i, word in enumerate(words[:limit]):
        items.append({
            "rank": i + 1,
            "word": word,
            "hot": int(scores[i]) if i < len(scores) else None,
            "url": "https://www.baidu.com/s?wd=" + quote(word),
        })
    return {"source": "baidu", "count": len(items), "items": items}



def parse_douyin(page: str, limit: int) -> dict[str, Any]:
    d = json.loads(page)
    words = d.get("word_list") or []
    items: list[dict[str, Any]] = []
    for i, item in enumerate(words[:limit]):
        items.append({
            "rank": i + 1,
            "word": item.get("word"),
            "hot": item.get("hot_value"),
            "label": item.get("label"),
            "url": "https://www.douyin.com/search/" + quote(item.get("word") or ""),
        })
    return {"source": "douyin", "active_time": d.get("active_time"), "count": len(items), "items": items}



TRANS_CACHE: dict[str, str] = {}


async def translate_text(text: str) -> str:
    cached = TRANS_CACHE.get(text)
    if cached:
        return cached
    try:
        params = urlencode({"client": "gtx", "sl": "zh-CN", "tl": "en", "dt": "t", "q": text})
        page = await fetch("https://translate.googleapis.com/translate_a/single?" + params, UA_DESKTOP, TRANSLATE_HOSTS)
        data = json.loads(page)
        out = "".join(seg[0] for seg in data[0] if seg and seg[0])
    except Exception:
        out = ""
    if not out:
        try:
            page = await fetch(
                "https://api.mymemory.translated.net/get?"
                + urlencode({"q": text, "langpair": "zh-CN|en"}),
                UA_DESKTOP,
                MYMEMORY_HOSTS,
            )
            payload = json.loads(page)
            out = ((payload.get("responseData") or {}).get("translatedText") or "").strip()
        except Exception:
            out = ""
    if not out:
        return ""
    TRANS_CACHE[text] = out
    if len(TRANS_CACHE) > 5000:
        TRANS_CACHE.clear()
    return out



def parse_bilibili(page: str, limit: int) -> dict[str, Any]:
    d = json.loads(page)
    videos = (d.get("data") or {}).get("list") or []
    items: list[dict[str, Any]] = []
    for i, v in enumerate(videos[:limit]):
        items.append({
            "rank": i + 1,
            "title": v.get("title"),
            "author": (v.get("owner") or {}).get("name"),
            "views": (v.get("stat") or {}).get("view"),
            "likes": (v.get("stat") or {}).get("like"),
            "url": v.get("short_link_v2") or ("https://www.bilibili.com/video/" + (v.get("bvid") or "")),
            "cover": v.get("pic"),
        })
    return {"source": "bilibili", "count": len(items), "items": items}



def parse_toutiao(page: str, limit: int) -> dict[str, Any]:
    d = json.loads(page)
    rows = d.get("data") or []
    items: list[dict[str, Any]] = []
    for i, row in enumerate(rows[:limit]):
        hot = row.get("HotValue")
        try:
            hot = int(hot) if hot is not None else None
        except Exception:
            hot = None
        raw_url = row.get("Url") or ""
        url = raw_url
        m = re.search(r"[?&]topic_id=(\d+)", raw_url)
        if m:
            url = "https://www.toutiao.com/trending/" + m.group(1) + "/"
        items.append({
            "rank": i + 1,
            "title": row.get("Title"),
            "hot": hot,
            "label": row.get("Label"),
            "url": url,
        })
    return {"source": "toutiao", "count": len(items), "items": items}



def parse_weibo(page: str, limit: int) -> dict[str, Any]:
    d = json.loads(page)
    rows = ((d.get("data") or {}).get("realtime")) or []
    items: list[dict[str, Any]] = []
    for i, row in enumerate(rows[:limit]):
        word = row.get("word") or row.get("note") or ""
        items.append({
            "rank": i + 1,
            "word": word,
            "hot": row.get("num"),
            "note": row.get("note"),
            "url": "https://s.weibo.com/weibo?q=" + quote("#" + word + "#"),
        })
    return {"source": "weibo", "count": len(items), "items": items}



async def fetch_weibo() -> str:
    async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
        resp = await client.get(
            "https://weibo.com/ajax/side/hotSearch",
            headers={"User-Agent": UA_DESKTOP, "Referer": "https://weibo.com/"},
        )
        resp.raise_for_status()
        return resp.text

# ---------------------------------------------------------------------------
# x402 payment middleware
# ---------------------------------------------------------------------------
facilitator = HTTPFacilitatorClient({"url": FACILITATOR_URL})
server = x402ResourceServer(facilitator)
server.register("eip155:8453", ExactEvmServerScheme())

ROUTES = {
    "GET /v1/wechat": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.005",
            "network": "eip155:8453",
        },
        "description": "Read a WeChat public-account article and return clean Markdown with title, account and publish time.",
        "service_name": "ChinaWire",
        "tags": ["china", "wechat", "content", "markdown"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"url": {"type": "string", "description": "mp.weixin.qq.com article URL"}},
                    },
                    "output": {"type": "json", "example": {"title": "…", "account": "…", "published_at": "…", "markdown": "…"}},
                }
            }
        },
    },
    "POST /v1/wechat/batch": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.01",
            "network": "eip155:8453",
        },
        "description": "Batch-read up to 10 WeChat public-account articles in one call and return clean Markdown for each.",
        "service_name": "ChinaWire",
        "tags": ["china", "wechat", "batch", "markdown"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "POST",
                        "bodyType": "json",
                        "body": {"urls": ["https://mp.weixin.qq.com/s/…"]},
                    },
                    "output": {"type": "json", "example": {"results": [{"url": "…", "title": "…", "markdown": "…"}]}},
                }
            }
        },
    },
    "GET /v1/news": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.002",
            "network": "eip155:8453",
        },
        "description": "Headlines from ChainCatcher, a Chinese crypto/Web3 news outlet: id, title and URL for the latest articles.",
        "service_name": "ChinaWire",
        "tags": ["china", "crypto", "news", "headlines"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"source": "chaincatcher", "count": 20, "items": [{"id": 2309871, "title": "…"}]}},
                }
            }
        },
    },
    "GET /v1/trending/baidu": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.002",
            "network": "eip155:8453",
        },
        "description": "Live Baidu hot-search ranking (Chinese trending topics): rank, keyword, hot score and search URL.",
        "service_name": "ChinaWire",
        "tags": ["china", "trending", "baidu", "hot-search"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"source": "baidu", "count": 20, "items": [{"rank": 1, "word": "…", "hot": 7904159}]}},
                }
            }
        },
    },
    "GET /v1/trending/douyin": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.002",
            "network": "eip155:8453",
        },
        "description": "Live Douyin (TikTok China) hot-search ranking: rank, keyword, hot value and label.",
        "service_name": "ChinaWire",
        "tags": ["china", "trending", "douyin", "hot-search"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"source": "douyin", "count": 20, "items": [{"rank": 1, "word": "…", "hot": 11333831}]}},
                }
            }
        },
    },
    "GET /v1/trending/all": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.005",
            "network": "eip155:8453",
        },
        "description": "One-call China pulse: Baidu, Douyin, Bilibili, Toutiao and Weibo trending plus ChainCatcher crypto headlines in a single JSON response.",
        "service_name": "ChinaWire",
        "tags": ["china", "trending", "bundle", "hot-search"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"baidu": {"count": 20}, "douyin": {"count": 20}, "news": {"count": 20}}},
                }
            }
        },
    },
    "GET /v1/trending/weibo": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.002",
            "network": "eip155:8453",
        },
        "description": "Weibo hot search ranking: rank, keyword, hot value and search URL.",
        "service_name": "ChinaWire",
        "tags": ["china", "trending", "weibo", "hot-search"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"source": "weibo", "count": 20, "items": [{"rank": 1, "word": "…", "hot": 1075218}]}},
                }
            }
        },
    },
    "GET /v1/trending/toutiao": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.002",
            "network": "eip155:8453",
        },
        "description": "Toutiao hot board: rank, title, hot value, label and URL.",
        "service_name": "ChinaWire",
        "tags": ["china", "trending", "toutiao", "news"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"source": "toutiao", "count": 20, "items": [{"rank": 1, "title": "…", "hot": 123456}]}},
                }
            }
        },
    },
    "GET /v1/trending/bilibili": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.002",
            "network": "eip155:8453",
        },
        "description": "Bilibili trending video ranking: rank, title, author, views, likes, URL.",
        "service_name": "ChinaWire",
        "tags": ["china", "trending", "bilibili", "video"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"source": "bilibili", "count": 20, "items": [{"rank": 1, "title": "…", "views": 123456}]}},
                }
            }
        },
    },
    "GET /v1/news/en": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.003",
            "network": "eip155:8453",
        },
        "description": "ChainCatcher Chinese crypto headlines translated to English (original + translated titles).",
        "service_name": "ChinaWire",
        "tags": ["china", "crypto", "news", "translation", "english"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "queryParams": {"limit": {"type": "integer", "description": "1-20, default 10"}},
                    },
                    "output": {"type": "json", "example": {"source": "chaincatcher-en", "count": 10, "items": [{"id": 1, "title": "…", "title_en": "…"}]}},
                }
            }
        },
    },
    "GET /v1/telegram/:channel": {
        "accepts": {
            "scheme": "exact",
            "payTo": PAY_TO,
            "price": "$0.003",
            "network": "eip155:8453",
        },
        "description": "Read recent posts from a public Telegram channel preview (t.me/s/<channel>): text, date, views and photo URLs.",
        "service_name": "ChinaWire",
        "tags": ["telegram", "crypto", "social", "content"],
        "extensions": {
            "bazaar": {
                "info": {
                    "input": {
                        "type": "http",
                        "method": "GET",
                        "pathParams": {
                            "channel": {"type": "string", "description": "Telegram channel username"},
                        },
                        "queryParams": {"limit": {"type": "integer", "description": "1-50, default 20"}},
                    },
                    "output": {"type": "json", "example": {"channel": "cointelegraph", "count": 20, "posts": [{"id": 1, "text": "…"}]}},
                }
            }
        },
    },
}

app = FastAPI(
    title="ChinaWire",
    version="1.0.0",
    description="Pay-per-call Chinese web content API: WeChat articles to Markdown, Telegram channel posts, Chinese crypto headlines. x402 USDC on Base.",
    contact={"name": "ChinaWire", "email": "seayeah12138@gmail.com"},
)


TRIAL_WALLETS_FILE = os.environ.get("TRIAL_WALLETS_FILE", "/opt/zhuanqian/chinawire/trial_wallets.json")


def _load_wallets() -> set[str]:
    try:
        with open(TRIAL_WALLETS_FILE, encoding="utf-8") as fh:
            return set(json.load(fh))
    except Exception:
        return set()


TRIAL_WALLETS = _load_wallets()
TRIAL_NONCES: dict[str, float] = {}


def _save_wallets() -> None:
    try:
        with open(TRIAL_WALLETS_FILE, "w", encoding="utf-8") as fh:
            json.dump(sorted(TRIAL_WALLETS), fh)
    except Exception:
        pass


def trial_allowed(request: Request) -> bool:
    if request.query_params.get("trial") != "1":
        return False
    wallet = (request.headers.get("x-trial-wallet") or "").strip().lower()
    signature = (request.headers.get("x-trial-signature") or "").strip()
    nonce = (request.headers.get("x-trial-nonce") or "").strip()
    if not wallet or not signature or not nonce:
        return False
    expires = TRIAL_NONCES.pop(nonce, None)
    if expires is None or expires < time.time():
        return False
    try:
        recovered = EthAccount.recover_message(
            encode_defunct(text=f"ChinaWire trial {nonce}"), signature=signature
        )
    except Exception:
        return False
    if recovered.lower() != wallet:
        return False
    if wallet in TRIAL_WALLETS:
        return False
    TRIAL_WALLETS.add(wallet)
    _save_wallets()
    return True


@app.get("/trial/nonce")
async def trial_nonce() -> JSONResponse:
    nonce = uuid.uuid4().hex
    if len(TRIAL_NONCES) > 5000:
        TRIAL_NONCES.clear()
    TRIAL_NONCES[nonce] = time.time() + 600
    return JSONResponse({
        "nonce": nonce,
        "message": f"ChinaWire trial {nonce}",
        "expires_in": 600,
        "headers": ["x-trial-wallet", "x-trial-signature", "x-trial-nonce"],
    })


RATE_HITS: dict[str, list[float]] = {}
RATE_LIMIT = 120
RATE_WINDOW = 60


def rate_ok(ip: str) -> bool:
    now = time.time()
    hits = [t for t in RATE_HITS.get(ip, []) if now - t < RATE_WINDOW]
    if len(hits) >= RATE_LIMIT:
        RATE_HITS[ip] = hits
        return False
    hits.append(now)
    RATE_HITS[ip] = hits
    if len(RATE_HITS) > 20000:
        RATE_HITS.clear()
    return True


def _custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi as _get_openapi
    schema = _get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        contact={"name": "ChinaWire", "email": "seayeah12138@gmail.com"},
    )
    prices = {
        "/v1/wechat": "0.005",
        "/v1/wechat/batch": "0.01",
        "/v1/telegram/{channel}": "0.003",
        "/v1/news": "0.002",
        "/v1/news/en": "0.003",
        "/v1/trending/baidu": "0.002",
        "/v1/trending/douyin": "0.002",
        "/v1/trending/bilibili": "0.002",
        "/v1/trending/toutiao": "0.002",
        "/v1/trending/weibo": "0.002",
        "/v1/trending/all": "0.005",
    }
    for path, ops in schema.get("paths", {}).items():
        amount = prices.get(path)
        if not amount:
            continue
        for method, op in ops.items():
            if method in ("get", "post"):
                op["x-payment-info"] = {
                    "protocols": ["x402"],
                    "price": {"mode": "fixed", "currency": "USD", "amount": amount},
                }
                op["security"] = []
                params = op.get("parameters", [])
                props = {}
                for prm in params:
                    if prm.get("in") in ("query", "path"):
                        props[prm["name"]] = {"type": prm.get("schema", {}).get("type", "string")}
                op["extensions"] = {
                    "bazaar": {
                        "schema": {
                            "properties": {
                                "input": {"type": "object", "properties": props},
                                "output": {"type": "object", "description": "JSON result"},
                            }
                        }
                    }
                }
                responses = op.setdefault("responses", {})
                responses["402"] = {
                    "description": "Payment Required: x402 v2 challenge in the PAYMENT-REQUIRED header",
                    "headers": {
                        "PAYMENT-REQUIRED": {
                            "description": "base64-encoded x402 v2 payment challenge",
                            "schema": {"type": "string"},
                        }
                    },
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"error": {"type": "string"}},
                            }
                        }
                    },
                }
    schema["x-discovery"] = {"ownershipProofs": [PAY_TO]}
    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi


@app.middleware("http")
async def x402_mw(request: Request, call_next):
    if request.url.path != "/health" and not rate_ok(client_ip(request)):
        return JSONResponse({"error": "rate limit exceeded"}, status_code=429)
    paid_get = request.url.path in ("/v1/wechat", "/v1/news", "/v1/trending/baidu") or request.url.path.startswith("/v1/telegram/")
    if request.method.upper() == "GET" and paid_get and not request.headers.get("payment-signature"):
        if trial_allowed(request):
            response = await call_next(request)
            response.headers["x-china-wire-trial"] = "1"
            return response
        if request.query_params.get("trial") == "1":
            return JSONResponse(
                {
                    "error": "trial requires a wallet signature",
                    "nonce_endpoint": "/trial/nonce",
                    "headers": ["x-trial-wallet", "x-trial-signature", "x-trial-nonce"],
                    "message": "GET /trial/nonce, sign its message with your wallet (EIP-191 personal_sign), then retry with the three headers",
                },
                status_code=401,
            )
    return await payment_middleware(ROUTES, server)(request, call_next)


# ---------------------------------------------------------------------------
# Free demo / landing
# ---------------------------------------------------------------------------
DEMO_HITS: dict[str, list[float]] = {}
DEMO_LIMIT = 10
DEMO_WINDOW = 3600


def client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def demo_allowed(ip: str) -> bool:
    now = time.time()
    hits = [t for t in DEMO_HITS.get(ip, []) if now - t < DEMO_WINDOW]
    if len(hits) >= DEMO_LIMIT:
        DEMO_HITS[ip] = hits
        return False
    hits.append(now)
    DEMO_HITS[ip] = hits
    return True


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>ChinaWire — Chinese web content API for agents</title>
<meta property="og:title" content="ChinaWire - Chinese web content API for agents">
<meta property="og:description" content="WeChat articles to Markdown, Baidu and Douyin hot search, Telegram channels, Chinese crypto headlines. Pay per call in USDC on Base via x402 or a manual checkout.">
<meta property="og:type" content="website">
<meta property="og:url" content="{BASE_URL}/">
<style>body{{font-family:ui-sans-serif,system-ui;max-width:760px;margin:40px auto;padding:0 16px;line-height:1.6;color:#111}}code,pre{{background:#f3f4f6;padding:2px 4px;border-radius:4px}}pre{{padding:12px;overflow:auto}}h1{{margin-bottom:0}}</style>
</head><body>
<h1>ChinaWire</h1>
<p>Machine-readable Chinese web content for AI agents. Pay per call in USDC on Base via x402 — no API key, no signup.</p>
<h2>Endpoints</h2>
<ul>
<li><code>GET /v1/wechat?url=&lt;mp.weixin.qq.com article&gt;</code> — $0.005 → title, account, published_at, markdown, images</li>
<li><code>GET /v1/telegram/&lt;channel&gt;?limit=20</code> — $0.003 → recent public-channel posts (text, date, views, photos)</li>
</ul>
<h2>Free demo</h2>
<p><a href="/tools/wechat">Free browser tool: WeChat article → Markdown</a></p>
<p><a href="/buy">Buy with USDC — manual checkout (0.005 USDC on Base, paste the tx hash)</a></p>
<p><a href="/china-pulse">Live China Pulse: Baidu + Douyin hot search and Chinese crypto headlines</a></p>
<p><a href="/for-analysts">Chinese web signals for equity research</a></p>
<p><a href="/demo/wechat?url=https://mp.weixin.qq.com/s/Lx4B349OlD49ihJPnB6YiA">/demo/wechat</a> · <a href="/demo/telegram/cointelegraph?limit=5">/demo/telegram/cointelegraph</a> (10 req/hour/IP)</p>
<h2>Pay with x402</h2>
<pre>curl -i "{BASE_URL}/v1/wechat?url=https://mp.weixin.qq.com/s/Lx4B349OlD49ihJPnB6YiA"</pre>
<p>Without payment the API returns HTTP 402 with a <code>payment-required</code> header describing an exact USDC transfer on Base (eip155:8453). Pay it with any x402 client and retry with the <code>PAYMENT-SIGNATURE</code> header.</p>
<p>Source: <a href="https://github.com/seayeah12138-bit/chinawire">github.com/seayeah12138-bit/chinawire</a></p>
<p>Write-up: <a href="https://dev.to/chinawire/serving-chinese-web-content-to-ai-agents-wechat-to-markdown-baidu-hot-search-and-x402-payments-hem">Serving Chinese web content to AI agents</a></p>
<p>Guide: <a href="https://dev.to/chinawire/making-a-small-api-discoverable-by-ai-agents-what-worked-what-did-not-339a">Making a small API discoverable by AI agents</a></p>
</body></html>"""


@app.get("/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/demo/wechat", include_in_schema=False)
async def demo_wechat(request: Request, url: str) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    require_host(url, WECHAT_HOSTS)
    key = "wx:" + url
    data = cache_get(key)
    if data is None:
        page = await fetch(url, UA_WECHAT, WECHAT_HOSTS)
        data = parse_wechat(page, url)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/demo/telegram/{channel}", include_in_schema=False)
async def demo_telegram(request: Request, channel: str, limit: int = 5) -> JSONResponse:
    if not re.fullmatch(r"[A-Za-z0-9_]{3,64}", channel):
        raise HTTPException(status_code=400, detail="invalid channel name")
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 20))
    key = f"tg:{channel}:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch(f"https://t.me/s/{channel}", UA_DESKTOP, TELEGRAM_HOSTS)
        data = parse_telegram(page, channel, limit)
        cache_set(key, data)
    return JSONResponse(data)


PREVIEW_HITS: dict[str, list[float]] = {}
PREVIEW_LIMIT = 20
PREVIEW_WINDOW = 3600


def preview_allowed(ip: str) -> bool:
    now = time.time()
    hits = [t for t in PREVIEW_HITS.get(ip, []) if now - t < PREVIEW_WINDOW]
    if len(hits) >= PREVIEW_LIMIT:
        PREVIEW_HITS[ip] = hits
        return False
    hits.append(now)
    PREVIEW_HITS[ip] = hits
    return True


@app.get("/preview/wechat")
async def preview_wechat(request: Request, url: str) -> JSONResponse:
    require_host(url, WECHAT_HOSTS)
    if not preview_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="preview limit reached")
    key = "wx:" + url
    data = cache_get(key)
    if data is None:
        page = await fetch(url, UA_WECHAT, WECHAT_HOSTS)
        data = parse_wechat(page, url)
        cache_set(key, data)
    markdown = data["markdown"]
    return JSONResponse({
        "url": data["url"],
        "title": data["title"],
        "account": data["account"],
        "published_at": data["published_at"],
        "chars": data["chars"],
        "excerpt": markdown[:300],
        "full_endpoint": f"{BASE_URL}/v1/wechat?url={quote(url, safe='')}",
        "full_price": "$0.005",
    })


@app.get("/v1/wechat")
async def wechat(url: str) -> JSONResponse:
    require_host(url, WECHAT_HOSTS)
    key = "wx:" + url
    data = cache_get(key)
    if data is None:
        page = await fetch(url, UA_WECHAT, WECHAT_HOSTS)
        data = parse_wechat(page, url)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/telegram/{channel}")
async def telegram(channel: str, limit: int = 20) -> JSONResponse:
    if not re.fullmatch(r"[A-Za-z0-9_]{3,64}", channel):
        raise HTTPException(status_code=400, detail="invalid channel name")
    limit = max(1, min(limit, 50))
    key = f"tg:{channel}:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch(f"https://t.me/s/{channel}", UA_DESKTOP, TELEGRAM_HOSTS)
        data = parse_telegram(page, channel, limit)
        cache_set(key, data)
    return JSONResponse(data)



@app.get("/demo/news", include_in_schema=False)
async def demo_news(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"news:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://www.chaincatcher.com/", UA_DESKTOP, NEWS_HOSTS)
        data = parse_news(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/news")
async def news(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"news:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://www.chaincatcher.com/", UA_DESKTOP, NEWS_HOSTS)
        data = parse_news(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/.well-known/x402")
async def well_known_x402() -> JSONResponse:
    return JSONResponse({
        "version": 1,
        "resources": [
            f"{BASE_URL}/v1/wechat",
            f"{BASE_URL}/v1/wechat/batch",
            f"{BASE_URL}/v1/telegram/cointelegraph",
            f"{BASE_URL}/v1/news",
            f"{BASE_URL}/v1/news/en",
            f"{BASE_URL}/v1/trending/baidu",
            f"{BASE_URL}/v1/trending/douyin",
            f"{BASE_URL}/v1/trending/bilibili",
            f"{BASE_URL}/v1/trending/toutiao",
            f"{BASE_URL}/v1/trending/weibo",
            f"{BASE_URL}/v1/trending/all",
        ],
        "ownershipProofs": [PAY_TO],
        "instructions": "Paid x402 endpoints (USDC on Base). See /openapi.json for schemas and prices.",
    })


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots() -> str:
    return f"User-agent: *\nAllow: /\nSitemap: {BASE_URL}/sitemap.xml\n"


@app.get("/sitemap.xml")
async def sitemap() -> Response:
    urls = ["/", "/tools/wechat", "/demo/wechat", "/demo/telegram/cointelegraph", "/demo/news", "/demo/news/en", "/demo/trending/baidu", "/demo/trending/douyin", "/demo/trending/bilibili", "/preview/wechat", "/buy", "/trial", "/china-pulse", "/for-analysts", "/briefs", "/blog", "/blog/chinese-sources-equity-research", "/blog/chinese-web-trends-data", "/blog/zhongwen-resou-shuju", "/blog/sample-china-signal-brief", "/feed.xml", "/llms.txt"]
    body = "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n"
    body += "".join(f"  <url><loc>{BASE_URL}{u}</loc></url>\n" for u in urls)
    body += "</urlset>\n"
    return Response(content=body, media_type="application/xml")


@app.get("/tools/wechat", response_class=HTMLResponse)
async def tools_wechat() -> str:
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WeChat Article to Markdown - ChinaWire</title>
<meta name="description" content="Paste a WeChat public-account article link and get clean Markdown: title, account, publish time and body. Free demo of the ChinaWire API.">
<style>body{font-family:system-ui,sans-serif;max-width:780px;margin:40px auto;padding:0 16px;line-height:1.5}
input{width:100%;padding:10px;font-size:15px;box-sizing:border-box}button{padding:10px 18px;font-size:15px;margin-top:8px;cursor:pointer}
pre{background:#f5f5f5;padding:16px;white-space:pre-wrap;word-break:break-word;border-radius:8px}</style></head>
<body><h1>微信公众号文章 → Markdown</h1>
<p>粘贴 mp.weixin.qq.com 文章链接，免费转换（每小时 10 次）。API 客户可按次付费调用更多端点。</p>
<form id="f"><input id="u" placeholder="https://mp.weixin.qq.com/s/..." required><button type="submit">转换</button></form>
<p id="st"></p><pre id="out"></pre>
<script>
const f=document.getElementById('f'),u=document.getElementById('u'),out=document.getElementById('out'),st=document.getElementById('st');
f.addEventListener('submit',async e=>{e.preventDefault();st.textContent='加载中…';out.textContent='';
try{const r=await fetch('/demo/wechat?url='+encodeURIComponent(u.value));const j=await r.json();
if(!r.ok){st.textContent='失败：'+(j.detail||r.status);return;}
st.textContent='成功';out.textContent='# '+j.title+'\n\n> '+j.account+' · '+j.published_at+'\n\n'+j.markdown;}
catch(err){st.textContent='请求失败：'+err;}});
</script></body></html>"""



@app.get("/demo/trending/baidu", include_in_schema=False)
async def demo_baidu(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"baidu:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://top.baidu.com/board?tab=realtime", UA_DESKTOP, BAIDU_HOSTS)
        data = parse_baidu(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/trending/baidu")
async def baidu(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"baidu:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://top.baidu.com/board?tab=realtime", UA_DESKTOP, BAIDU_HOSTS)
        data = parse_baidu(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


BASE_RPC = os.environ.get("BASE_RPC", "https://mainnet.base.org")
USDC_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
USED_TX_FILE = os.environ.get("USED_TX_FILE", "/opt/zhuanqian/chinawire/used_tx.json")
PRICE_UNITS = 5000  # 0.005 USDC


def load_used_tx() -> set[str]:
    try:
        with open(USED_TX_FILE, encoding="utf-8") as fh:
            return set(json.load(fh))
    except Exception:
        return set()


USED_TX = load_used_tx()


def save_used_tx() -> None:
    try:
        with open(USED_TX_FILE, "w", encoding="utf-8") as fh:
            json.dump(sorted(USED_TX), fh)
    except Exception:
        pass


async def rpc_call(method: str, params: list) -> dict:
    async with httpx.AsyncClient(timeout=25) as client:
        resp = await client.post(BASE_RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        resp.raise_for_status()
        return resp.json()


async def verify_usdc(tx_hash: str, min_units: int) -> tuple[bool, str]:
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash or ""):
        return False, "invalid transaction hash"
    if tx_hash.lower() in USED_TX:
        return False, "this transaction was already used"
    data = await rpc_call("eth_getTransactionReceipt", [tx_hash])
    receipt = data.get("result")
    if not receipt:
        return False, "transaction not found or still pending"
    if int(receipt.get("status", "0x0"), 16) != 1:
        return False, "transaction failed on-chain"
    for log in receipt.get("logs", []):
        if (log.get("address") or "").lower() != USDC_ADDRESS.lower():
            continue
        topics = log.get("topics") or []
        if len(topics) < 3 or topics[0].lower() != TRANSFER_TOPIC:
            continue
        to_addr = "0x" + topics[2][-40:]
        if to_addr.lower() != PAY_TO.lower():
            continue
        try:
            amount = int(log.get("data", "0x0"), 16)
        except ValueError:
            continue
        if amount >= min_units:
            return True, str(amount)
    return False, "no matching USDC transfer to the payment address"


@app.get("/buy", response_class=HTMLResponse)
async def buy_page() -> str:
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Buy ChinaWire - WeChat article Markdown</title>
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.55}}
input,button{{font-size:15px}}input{{width:100%;padding:10px;box-sizing:border-box}}button{{padding:10px 18px;margin-top:8px;cursor:pointer}}
code{{background:#f3f3f3;padding:2px 6px;border-radius:4px}}pre{{background:#f5f5f5;padding:16px;white-space:pre-wrap;word-break:break-word;border-radius:8px}}</style></head>
<body><h1>ChinaWire — 公众号文章转 Markdown</h1>
<p>价格 <b>0.005 USDC</b>（Base 主网）。不需要 API key，也不需要 x402 客户端。</p>
<ol>
<li>用任意钱包向 <code>{PAY_TO}</code> 转账 <b>0.005 USDC</b>（Base 网络）。</li>
<li>把交易哈希粘贴到下面，提交后即可拿到全文 Markdown。</li>
</ol>
<form id="f"><input id="url" placeholder="公众号文章链接 https://mp.weixin.qq.com/s/..." required>
<input id="tx" placeholder="0x... 交易哈希" required><button type="submit">提交并获取全文</button></form>
<p id="st"></p><pre id="out"></pre>
<script>
const f=document.getElementById('f'),st=document.getElementById('st'),out=document.getElementById('out');
f.addEventListener('submit',async e=>{{e.preventDefault();st.textContent='正在链上核对…';out.textContent='';
try{{const r=await fetch('/buy/claim',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{url:document.getElementById('url').value,tx_hash:document.getElementById('tx').value}})}});
const j=await r.json();
if(!r.ok){{st.textContent='失败：'+(j.detail||r.status);return;}}
st.textContent='支付已确认';out.textContent='# '+j.title+'\n\n> '+j.account+' · '+j.published_at+'\n\n'+j.markdown;}}
catch(err){{st.textContent='请求失败：'+err;}}}});
</script></body></html>"""


@app.post("/buy/claim")
async def buy_claim(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")
    url = (body.get("url") or "").strip()
    tx_hash = (body.get("tx_hash") or "").strip()
    require_host(url, WECHAT_HOSTS)
    try:
        ok, detail = await verify_usdc(tx_hash, PRICE_UNITS)
    except Exception:
        raise HTTPException(status_code=502, detail="could not reach the Base RPC")
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    USED_TX.add(tx_hash.lower())
    save_used_tx()
    key = "wx:" + url
    data = cache_get(key)
    if data is None:
        page = await fetch(url, UA_WECHAT, WECHAT_HOSTS)
        data = parse_wechat(page, url)
        cache_set(key, data)
    return JSONResponse(data)


BATCH_PRICE_UNITS = 10000  # 0.01 USDC


@app.get("/buy/batch", response_class=HTMLResponse)
async def buy_batch_page() -> str:
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Buy ChinaWire batch - up to 10 articles</title>
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.55}}
textarea,input,button{{font-size:15px}}textarea{{width:100%;height:160px;padding:10px;box-sizing:border-box}}input{{width:100%;padding:10px;box-sizing:border-box}}button{{padding:10px 18px;margin-top:8px;cursor:pointer}}
code{{background:#f3f3f3;padding:2px 6px;border-radius:4px}}pre{{background:#f5f5f5;padding:16px;white-space:pre-wrap;word-break:break-word;border-radius:8px}}</style></head>
<body><h1>ChinaWire 批量购买（最多 10 篇）</h1>
<p>价格 <b>0.01 USDC</b>（Base 主网）。向 <code>{PAY_TO}</code> 转账后，粘贴交易哈希即可拿到每篇的 Markdown。</p>
<form id="f"><textarea id="urls" placeholder="每行一个公众号链接，最多 10 个"></textarea>
<input id="tx" placeholder="0x... 交易哈希" required><button type="submit">提交并获取全部</button></form>
<p id="st"></p><pre id="out"></pre>
<script>
const f=document.getElementById('f'),st=document.getElementById('st'),out=document.getElementById('out');
f.addEventListener('submit',async e=>{{e.preventDefault();st.textContent='正在链上核对…';out.textContent='';
const urls=document.getElementById('urls').value.split('\n').map(s=>s.trim()).filter(Boolean);
try{{const r=await fetch('/buy/batch/claim',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{urls:urls,tx_hash:document.getElementById('tx').value}})}});
const j=await r.json();
if(!r.ok){{st.textContent='失败：'+(j.detail||r.status);return;}}
st.textContent='支付已确认，共 '+j.results.length+' 篇';out.textContent=j.results.map(x=>'# '+(x.title||x.url)+'\n\n'+(x.markdown||('ERROR: '+x.error))).join('\n\n---\n\n');}}
catch(err){{st.textContent='请求失败：'+err;}}}});
</script></body></html>"""


@app.post("/buy/batch/claim")
async def buy_batch_claim(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")
    urls = body.get("urls") or []
    tx_hash = (body.get("tx_hash") or "").strip()
    if not isinstance(urls, list) or not (1 <= len(urls) <= 10):
        raise HTTPException(status_code=400, detail="urls must be a list of 1-10 URLs")
    for u in urls:
        require_host(u, WECHAT_HOSTS)
    try:
        ok, detail = await verify_usdc(tx_hash, BATCH_PRICE_UNITS)
    except Exception:
        raise HTTPException(status_code=502, detail="could not reach the Base RPC")
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    USED_TX.add(tx_hash.lower())
    save_used_tx()

    async def one(u: str) -> dict:
        key = "wx:" + u
        data = cache_get(key)
        if data is None:
            try:
                page = await fetch(u, UA_WECHAT, WECHAT_HOSTS)
                data = parse_wechat(page, u)
                cache_set(key, data)
            except HTTPException as exc:
                return {"url": u, "error": str(exc.detail)}
            except Exception:
                return {"url": u, "error": "fetch failed"}
        return data

    results = await asyncio.gather(*(one(u) for u in urls))
    return JSONResponse({"price": "$0.01", "results": results})



@app.get("/demo/trending/douyin", include_in_schema=False)
async def demo_douyin(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"douyin:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", UA_MOBILE, DOUYIN_HOSTS)
        data = parse_douyin(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/trending/douyin")
async def douyin(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"douyin:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", UA_MOBILE, DOUYIN_HOSTS)
        data = parse_douyin(page, limit)
        cache_set(key, data)
    return JSONResponse(data)



async def _trend_bundle(limit: int) -> dict[str, Any]:
    baidu_page = await fetch("https://top.baidu.com/board?tab=realtime", UA_DESKTOP, BAIDU_HOSTS)
    douyin_page = await fetch("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/", UA_MOBILE, DOUYIN_HOSTS)
    news_page = await fetch("https://www.chaincatcher.com/", UA_DESKTOP, NEWS_HOSTS)
    bili_page = await fetch("https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all", UA_DESKTOP, BILIBILI_HOSTS)
    toutiao_page = await fetch("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", UA_DESKTOP, TOUTIAO_HOSTS)
    weibo_page = await fetch_weibo()
    return {
        "baidu": parse_baidu(baidu_page, limit),
        "douyin": parse_douyin(douyin_page, limit),
        "bilibili": parse_bilibili(bili_page, limit),
        "toutiao": parse_toutiao(toutiao_page, limit),
        "weibo": parse_weibo(weibo_page, limit),
        "news": parse_news(news_page, limit),
    }


@app.get("/demo/trending/all", include_in_schema=False)
async def demo_trend_all(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"all:{limit}"
    data = cache_get(key)
    if data is None:
        data = await _trend_bundle(limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/trending/all")
async def trend_all(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"all:{limit}"
    data = cache_get(key)
    if data is None:
        data = await _trend_bundle(limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/trial", response_class=HTMLResponse)
async def trial_page() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ChinaWire free trial (wallet-signed)</title>
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.6}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 5px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}</style></head>
<body><h1>Free trial: one call per wallet</h1>
<p>The free trial is tied to a wallet, not an IP, so agents behind shared cloud egress each get their own call.</p>
<ol>
<li>Get a one-time nonce: <code>curl {BASE_URL}/trial/nonce</code></li>
<li>Sign the returned <code>message</code> with your wallet (EIP-191 personal_sign). Any EVM key works.</li>
<li>Call a paid GET endpoint with <code>?trial=1</code> and the headers below.</li>
</ol>
<pre>curl -s "{BASE_URL}/trial/nonce"
# -> {{"nonce":"...","message":"ChinaWire trial ...","expires_in":600}}

# sign the message with your wallet, then:
curl -s "{BASE_URL}/v1/news?limit=5&amp;trial=1" \
  -H "x-trial-wallet: 0x..." \
  -H "x-trial-signature: 0x..." \
  -H "x-trial-nonce: ..."</pre>
<p>Paid GET endpoints: <code>/v1/wechat</code>, <code>/v1/news</code>, <code>/v1/trending/baidu</code>, <code>/v1/trending/douyin</code>, <code>/v1/trending/all</code>, <code>/v1/telegram/&lt;channel&gt;</code>.</p>
<p>No wallet tooling? Send 0.005 USDC on Base to <code>{PAY_TO}</code> and paste the tx hash at <a href="/buy">/buy</a>.</p>
<p>Free samples: <a href="/demo/news?limit=5">/demo/news</a> · <a href="/demo/trending/baidu?limit=5">/demo/trending/baidu</a> · <a href="/demo/trending/douyin?limit=5">/demo/trending/douyin</a> · <a href="/demo/trending/all?limit=5">/demo/trending/all</a></p>
</body></html>"""


PULSE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


@app.get("/china-pulse", response_class=HTMLResponse)
async def china_pulse() -> str:
    now = time.time()
    if PULSE_CACHE["data"] is None or now - PULSE_CACHE["ts"] > 600:
        PULSE_CACHE["data"] = await _trend_bundle(10)
        PULSE_CACHE["ts"] = now
    data = PULSE_CACHE["data"]

    def rows(items: list[dict], key: str) -> str:
        out = []
        for it in items:
            label = it.get(key) or it.get("title") or ""
            href = it.get("url") or "#"
            hot = it.get("hot")
            extra = f' <span class="hot">{hot}</span>' if hot else ""
            out.append(f'<li><a href="{href}" rel="nofollow noopener">{label}</a>{extra}</li>')
        return "\n".join(out)

    baidu = rows(data["baidu"]["items"], "word")
    douyin = rows(data["douyin"]["items"], "word")
    bili = rows(data["bilibili"]["items"], "title")
    tt = rows(data["toutiao"]["items"], "title")
    wb = rows(data["weibo"]["items"], "word")
    news = rows(data["news"]["items"], "title")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>China Pulse - Baidu and Douyin hot search, Chinese crypto headlines</title>
<meta name="description" content="Live Chinese web trends: Baidu hot search, Douyin hot search and ChainCatcher Chinese crypto headlines. Updated continuously. Data API: ChinaWire.">
<style>body{{font-family:system-ui,sans-serif;max-width:1000px;margin:40px auto;padding:0 16px;line-height:1.5}}
h1{{margin-bottom:0}}.cols{{display:flex;gap:32px;flex-wrap:wrap}}.col{{flex:1 1 280px}}
ol{{padding-left:22px}}li{{margin:4px 0}}.hot{{color:#888;font-size:12px}}
footer{{margin-top:32px;color:#666;font-size:14px}}</style></head>
<body><h1>China Pulse</h1>
<p>Live snapshots from Baidu, Douyin and ChainCatcher. Served by <a href="/">ChinaWire</a>.</p>
<div class="cols">
<div class="col"><h2>Baidu hot search</h2><ol>{baidu}</ol></div>
<div class="col"><h2>Douyin hot search</h2><ol>{douyin}</ol></div>
<div class="col"><h2>Bilibili trending</h2><ol>{bili}</ol></div>
<div class="col"><h2>Toutiao hot board</h2><ol>{tt}</ol></div>
<div class="col"><h2>Weibo hot search</h2><ol>{wb}</ol></div>
<div class="col"><h2>Chinese crypto headlines</h2><ol>{news}</ol></div>
</div>
<footer>Updated {time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())} · <a href="/v1/trending/all?limit=20">JSON via API</a> · <a href="/openapi.json">OpenAPI</a></footer>
</body></html>"""



@app.get("/demo/news/en", include_in_schema=False)
async def demo_news_en(request: Request, limit: int = 5) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 10))
    data = cache_get("news:50")
    if data is None:
        page = await fetch("https://www.chaincatcher.com/", UA_DESKTOP, NEWS_HOSTS)
        data = parse_news(page, 50)
        cache_set("news:50", data)
    items = data["items"][:limit]
    translations = await asyncio.gather(*(translate_text(it["title"]) for it in items))
    out = [{**it, "title_en": (tr or it.get("title"))} for it, tr in zip(items, translations)]
    return JSONResponse({"source": "chaincatcher-en", "count": len(out), "items": out})


@app.get("/v1/news/en")
async def news_en(limit: int = 10) -> JSONResponse:
    limit = max(1, min(limit, 20))
    data = cache_get("news:50")
    if data is None:
        page = await fetch("https://www.chaincatcher.com/", UA_DESKTOP, NEWS_HOSTS)
        data = parse_news(page, 50)
        cache_set("news:50", data)
    items = data["items"][:limit]
    translations = await asyncio.gather(*(translate_text(it["title"]) for it in items))
    out = [{**it, "title_en": (tr or it.get("title"))} for it, tr in zip(items, translations)]
    return JSONResponse({"source": "chaincatcher-en", "count": len(out), "items": out})


INDEXNOW_KEY = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


@app.get("/a1b2c3d4e5f60718293a4b5c6d7e8f90.txt", response_class=PlainTextResponse)
async def indexnow_key() -> str:
    return INDEXNOW_KEY



@app.get("/demo/trending/bilibili", include_in_schema=False)
async def demo_bilibili(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"bili:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all", UA_DESKTOP, BILIBILI_HOSTS)
        data = parse_bilibili(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/trending/bilibili")
async def bilibili(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"bili:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all", UA_DESKTOP, BILIBILI_HOSTS)
        data = parse_bilibili(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/for-analysts", response_class=HTMLResponse)
async def for_analysts() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chinese web signals for equity research - ChinaWire</title>
<meta name="description" content="Add Chinese-language sources to your research: Baidu hot search (retail attention), WeChat articles as Markdown with timestamps, and Chinese crypto headlines. Pay per call or per batch, no account.">
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.65}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 5px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #eee;padding:8px;text-align:left}}</style></head>
<body><h1>Chinese web signals for equity research</h1>
<p>If your report covers a China-exposed name, the hard part is usually the Chinese-language web: WeChat articles, Baidu attention, local retail sentiment. ChinaWire turns those into clean JSON and Markdown you can cite.</p>
<h2>What you can pull</h2>
<ul>
<li><b>Baidu hot search</b> - whether a company or product is in front of Chinese retail attention right now: <code>GET {BASE_URL}/v1/trending/baidu?limit=50</code> ($0.002)</li>
<li><b>WeChat article to Markdown</b> - title, account, publish time, body, images, with a timestamp for citation: <code>GET {BASE_URL}/v1/wechat?url=&lt;article&gt;</code> ($0.005)</li>
<li><b>Batch of up to 10 WeChat URLs</b> - one flat price, one JSON response: <code>POST {BASE_URL}/buy/batch</code> ($0.01)</li>
<li><b>Chinese crypto headlines</b> - for crypto-exposed names, with English translations: <code>GET {BASE_URL}/v1/news/en?limit=20</code> ($0.003)</li>
</ul>
<h2>How a small brief looks</h2>
<pre>1. Pull the Baidu top 50, filter for the company name or product.
2. Pull 3-5 recent WeChat articles, convert to Markdown, keep the fetch timestamp.
3. Add Chinese crypto headlines if the name has token exposure.
4. Cite each row with its URL and the timestamp returned by the API.</pre>
<h2>No account, no subscription</h2>
<p>Paid endpoints answer HTTP 402 with an x402 USDC challenge on Base. If you do not run an x402 client, send 0.005 USDC on Base to <code>{PAY_TO}</code> and paste the transaction hash at <a href="/buy">/buy</a>; a batch of 10 is at <a href="/buy/batch">/buy/batch</a>.</p>
<h2>Check the schema first, free</h2>
<p><a href="/preview/wechat?url=https://mp.weixin.qq.com/s/Lx4B349OlD49ihJPnB6YiA">Preview a WeChat article</a> (300-char excerpt, title, account, publish time) or <a href="/demo/trending/baidu?limit=5">see a Baidu sample</a>. For a one-off research question, send one URL and I will run it free.</p>
<p><a href="/trial">Wallet-signed trial</a> - one free call per wallet, no signup.</p>
<p><a href="/blog/sample-china-signal-brief">See a worked example: Chinese retail attention on Tesla FSD and Nvidia</a> · <a href="/briefs">Order a custom brief (50 USDC)</a>.</p>
</body></html>"""


@app.get("/blog/chinese-sources-equity-research", response_class=HTMLResponse)
async def blog_equity() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Adding Chinese-language sources to equity research without a data vendor</title>
<meta name="description" content="How to cite WeChat coverage, Baidu retail attention and Chinese crypto headlines in an equity research note, using a pay-per-call API instead of an enterprise data vendor.">
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.65}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 5px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}</style></head>
<body><h1>Adding Chinese-language sources to equity research (without a data vendor)</h1>
<p>If your report covers a China-exposed company, the missing piece is usually the Chinese-language web: WeChat public-account coverage, Baidu attention, local retail sentiment. Most data vendors charge enterprise prices for it; most scrapers break every few weeks.</p>
<p>ChinaWire turns those sources into JSON and Markdown, with fields you can cite.</p>
<h2>1. Is the company in front of Chinese retail attention?</h2>
<p><code>GET {BASE_URL}/v1/trending/baidu?limit=50</code> returns the Baidu hot-search board: rank, keyword, hot score. Filter it for the company or product name. If it is not there, that is also a signal - no retail attention today.</p>
<h2>2. WeChat coverage, as Markdown you can quote</h2>
<p><code>GET {BASE_URL}/v1/wechat?url=&lt;article&gt;</code> returns title, account, published_at (ISO), markdown body, and image URLs. Every response can be cited with the fetch timestamp returned by the request.</p>
<p>If you have a list of URLs, <code>POST {BASE_URL}/buy/batch</code> takes up to 10 in one call for a flat 0.01 USDC and returns one JSON row per URL, including an error row with a reason if an article was deleted or restricted.</p>
<h2>3. Crypto-exposed names</h2>
<p><code>GET {BASE_URL}/v1/news/en?limit=20</code> returns ChainCatcher Chinese crypto headlines with English translations.</p>
<h2>4. Payment without an account</h2>
<p>Paid endpoints answer HTTP 402 with an x402 USDC challenge on Base. If you do not run an x402 client, send 0.005 USDC on Base to <code>{PAY_TO}</code> and paste the transaction hash at <a href="/buy">/buy</a>; the server checks the Base receipt, the USDC Transfer log, the recipient, the amount, and blocks replay.</p>
<h2>5. Check the schema before paying</h2>
<ul>
<li><a href="/preview/wechat?url=https://mp.weixin.qq.com/s/Lx4B349OlD49ihJPnB6YiA">Free preview</a> (300-char excerpt, title, account, publish time)</li>
<li><a href="/demo/trending/baidu?limit=5">Baidu sample</a></li>
<li><a href="/for-analysts">Analyst page</a> and <a href="/openapi.json">OpenAPI</a></li>
</ul>
<p>If you have one research question that needs a Chinese source, send the URL and I will run it free so you can judge the output before wiring anything.</p>
</body></html>"""


@app.get("/blog", response_class=HTMLResponse)
async def blog_index() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ChinaWire blog - notes on Chinese web data and agent payments</title>
<meta name="description" content="Notes on extracting Chinese web content for AI agents and researchers, and on selling a small API through x402.">
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;line-height:1.65}}
h1{{margin-bottom:0}}li{{margin:10px 0}}</style></head>
<body><h1>ChinaWire blog</h1>
<p>Notes on Chinese web data, WeChat extraction, and selling a small API through x402.</p>
<ul>
<li><a href="/blog/chinese-sources-equity-research">Adding Chinese-language sources to equity research (without a data vendor)</a> - what to pull, which fields to cite, and how the payment works.</li>
<li><a href="/blog/chinese-web-trends-data">Where to get Chinese trending data: Baidu, Douyin and Bilibili</a> - free daily snapshots vs. the live API.</li>
<li><a href="/blog/zhongwen-resou-shuju">百度/抖音/B站热搜数据怎么拿（中文）</a> - 免费快照与付费实时 API。</li>
<li><a href="/blog/sample-china-signal-brief">Sample brief: Chinese retail attention on Tesla FSD and Nvidia</a> - a worked research note.</li>
</ul>
<p><a href="/feed.xml">RSS</a> · <a href="/">ChinaWire</a> · <a href="/openapi.json">OpenAPI</a></p>
</body></html>"""


@app.get("/feed.xml")
async def feed() -> Response:
    base = BASE_URL
    items = [
        {
            "title": "Adding Chinese-language sources to equity research (without a data vendor)",
            "link": f"{base}/blog/chinese-sources-equity-research",
            "date": "Thu, 05 Dec 2026 00:40:00 +0000",
            "desc": "How to cite WeChat coverage, Baidu retail attention and Chinese crypto headlines in an equity research note.",
        },
        {
            "title": "Where to get Chinese trending data: Baidu, Douyin and Bilibili",
            "link": f"{base}/blog/chinese-web-trends-data",
            "date": "Thu, 05 Dec 2026 00:45:00 +0000",
            "desc": "Free daily snapshots and a pay-per-call API for Baidu, Douyin and Bilibili trending data.",
        },
        {
            "title": "Sample brief: Chinese retail attention on Tesla FSD and Nvidia",
            "link": f"{base}/blog/sample-china-signal-brief",
            "date": "Thu, 05 Dec 2026 01:10:00 +0000",
            "desc": "A worked research note built from Baidu, Weibo, Toutiao and ChainCatcher data.",
        }
    ]
    entries = "".join(
        f"<item><title>{i['title']}</title><link>{i['link']}</link><guid>{i['link']}</guid>"
        f"<pubDate>{i['date']}</pubDate><description>{i['desc']}</description></item>"
        for i in items
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>ChinaWire blog</title>'
        f"<link>{base}/blog</link><description>Notes on Chinese web data and agent payments.</description>"
        f"{entries}</channel></rss>"
    )
    return Response(content=xml, media_type="application/rss+xml")


@app.get("/blog/chinese-web-trends-data", response_class=HTMLResponse)
async def blog_trends() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Where to get Chinese trending data: Baidu, Douyin and Bilibili</title>
<meta name="description" content="Free daily snapshots and a pay-per-call API for Baidu hot search, Douyin hot search and Bilibili trending videos, with field descriptions.">
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.65}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 5px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #eee;padding:8px;text-align:left}}</style></head>
<body><h1>Where to get Chinese trending data: Baidu, Douyin and Bilibili</h1>
<p>Chinese platforms rarely publish clean trending APIs. Baidu hot search has no public API, Douyin's board is behind an unauthenticated endpoint that changes, and Bilibili's ranking is public but undocumented. If you just need the data, there are two free ways to start.</p>
<h2>Free: daily snapshots on Kaggle</h2>
<p>I publish a daily snapshot dataset with the top 50 from each source:</p>
<ul>
<li><a href="https://www.kaggle.com/datasets/seayeah12138/chinese-web-trends">Chinese Web Trends: Baidu + Douyin + Bilibili + Crypto News</a> - refreshed daily at 00:10 UTC</li>
<li><a href="https://www.kaggle.com/datasets/seayeah12138/chinese-crypto-news-en">Chinese Crypto News Headlines (EN)</a> - Chinese crypto headlines with English translations, refreshed daily</li>
</ul>
<p>Fields in the trends dataset:</p>
<table><tr><th>File</th><th>Fields</th></tr>
<tr><td>baidu_hotsearch.json</td><td>rank, word, hot, url</td></tr>
<tr><td>douyin_hotsearch.json</td><td>rank, word, hot, label, url</td></tr>
<tr><td>bilibili_trending.json</td><td>rank, title, author, views, likes, url, cover</td></tr>
<tr><td>toutiao_hotboard.json</td><td>rank, title, hot, label, url</td></tr>
<tr><td>weibo_hotsearch.json</td><td>rank, word, hot, note, url</td></tr>
<tr><td>toutiao_hotboard.json</td><td>rank, title, hot, label, url</td></tr>
<tr><td>weibo_hotsearch.json</td><td>rank, word, hot, note, url</td></tr>
<tr><td>chaincatcher_headlines.json</td><td>id, title, url</td></tr>
</table>
<h2>Paid: one call, current data</h2>
<p>The Kaggle file is a daily snapshot. If you need the board as it is now, the same sources are exposed as a pay-per-call API, no account or API key:</p>
<pre>GET {BASE_URL}/v1/trending/baidu?limit=50      $0.002
GET {BASE_URL}/v1/trending/douyin?limit=50     $0.002
GET {BASE_URL}/v1/trending/bilibili?limit=50   $0.002
GET {BASE_URL}/v1/trending/toutiao?limit=50    $0.002
GET {BASE_URL}/v1/trending/weibo?limit=50     $0.002
GET {BASE_URL}/v1/trending/all?limit=20        $0.005  (all six sources)
GET {BASE_URL}/v1/news/en?limit=20             $0.003  (Chinese crypto news, translated)</pre>
<p>Every paid endpoint answers HTTP 402 with an x402 USDC challenge on Base. If you do not run an x402 client, send the amount to the address on the 402 and paste the transaction hash at <a href="/buy">/buy</a>.</p>
<h2>Free samples before you pay</h2>
<ul>
<li><a href="/demo/trending/baidu?limit=5">Baidu sample</a></li>
<li><a href="/demo/trending/douyin?limit=5">Douyin sample</a></li>
<li><a href="/demo/trending/bilibili?limit=5">Bilibili sample</a></li>
<li><a href="/demo/trending/all?limit=5">All-in-one sample</a></li>
<li><a href="/china-pulse">Live China Pulse page</a></li>
</ul>
<p>Both datasets are CC BY 4.0 (trends) and CC0 (news). If you use them, linking back to <a href="/">ChinaWire</a> is appreciated.</p>
</body></html>"""


@app.get("/blog/zhongwen-resou-shuju", response_class=HTMLResponse)
async def blog_zh_trends() -> str:
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>百度/抖音/B站热搜数据怎么拿：免费快照与付费实时 API - ChinaWire</title>
<meta name="description" content="百度热搜、抖音热搜、B站热门视频的字段说明、免费每日快照（Kaggle）和按次付费的实时 API，含价格与调用方式。">
<style>body{{font-family:system-ui,"Microsoft YaHei",sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.75}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 6px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #eee;padding:8px;text-align:left}}</style></head>
<body><h1>百度/抖音/B站热搜数据怎么拿：免费快照与付费实时 API</h1>
<p>中文平台大多没有干净的公开接口：百度热搜没有公开 API，抖音的榜单接口没有文档且会变，B 站有接口但没有说明。如果你只是想拿数据做分析，有两种方式。</p>
<h2>免费：Kaggle 每日快照</h2>
<ul>
<li><a href="https://www.kaggle.com/datasets/seayeah12138/chinese-web-trends">Chinese Web Trends（百度/抖音/B站 + 加密新闻）</a>：每天 00:10 UTC 自动刷新</li>
<li><a href="https://www.kaggle.com/datasets/seayeah12138/chinese-crypto-news-en">中文加密新闻（含英文翻译）</a>：每天刷新</li>
</ul>
<p>趋势数据集的字段：</p>
<table><tr><th>文件</th><th>字段</th></tr>
<tr><td>baidu_hotsearch.json</td><td>rank, word, hot, url</td></tr>
<tr><td>douyin_hotsearch.json</td><td>rank, word, hot, label, url</td></tr>
<tr><td>bilibili_trending.json</td><td>rank, title, author, views, likes, url, cover</td></tr>
<tr><td>toutiao_hotboard.json</td><td>rank, title, hot, label, url</td></tr>
<tr><td>weibo_hotsearch.json</td><td>rank, word, hot, note, url</td></tr>
<tr><td>toutiao_hotboard.json</td><td>rank, title, hot, label, url</td></tr>
<tr><td>weibo_hotsearch.json</td><td>rank, word, hot, note, url</td></tr>
<tr><td>chaincatcher_headlines.json</td><td>id, title, url</td></tr>
</table>
<h2>付费：一次调用拿实时数据</h2>
<p>Kaggle 是每天的快照；如果要"此刻"的榜单，同样的数据源做成了按次付费 API，不需要账号或 API key：</p>
<pre>GET {BASE_URL}/v1/trending/baidu?limit=50      $0.002
GET {BASE_URL}/v1/trending/douyin?limit=50     $0.002
GET {BASE_URL}/v1/trending/bilibili?limit=50   $0.002
GET {BASE_URL}/v1/trending/toutiao?limit=50    $0.002
GET {BASE_URL}/v1/trending/weibo?limit=50     $0.002
GET {BASE_URL}/v1/trending/all?limit=20        $0.005  （六路数据）
GET {BASE_URL}/v1/news/en?limit=20             $0.003  （中文加密新闻 + 英文翻译）</pre>
<p>付费端点返回 HTTP 402 和 x402 的 USDC 支付挑战（Base 网络）。如果你没有 x402 客户端，也可以向 402 里的地址转账，然后在 <a href="/buy">/buy</a> 粘贴交易哈希。</p>
<h2>付费前先免费验样</h2>
<ul>
<li><a href="/demo/trending/baidu?limit=5">百度样例</a> · <a href="/demo/trending/douyin?limit=5">抖音样例</a> · <a href="/demo/trending/bilibili?limit=5">B站样例</a></li>
<li><a href="/demo/trending/all?limit=5">三合一示例</a> · <a href="/china-pulse">实时 China Pulse 页面</a></li>
</ul>
<p>两个数据集的许可分别是 CC BY 4.0 和 CC0；使用的时候链接一下 <a href="/">ChinaWire</a> 就好。</p>
</body></html>"""



@app.get("/demo/trending/toutiao", include_in_schema=False)
async def demo_toutiao(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"tt:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", UA_DESKTOP, TOUTIAO_HOSTS)
        data = parse_toutiao(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/trending/toutiao")
async def toutiao(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"tt:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc", UA_DESKTOP, TOUTIAO_HOSTS)
        data = parse_toutiao(page, limit)
        cache_set(key, data)
    return JSONResponse(data)



@app.get("/demo/trending/weibo", include_in_schema=False)
async def demo_weibo(request: Request, limit: int = 10) -> JSONResponse:
    if not demo_allowed(client_ip(request)):
        raise HTTPException(status_code=429, detail="demo limit reached")
    limit = max(1, min(limit, 50))
    key = f"wb:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch_weibo()
        data = parse_weibo(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/v1/trending/weibo")
async def weibo(limit: int = 20) -> JSONResponse:
    limit = max(1, min(limit, 50))
    key = f"wb:{limit}"
    data = cache_get(key)
    if data is None:
        page = await fetch_weibo()
        data = parse_weibo(page, limit)
        cache_set(key, data)
    return JSONResponse(data)


@app.get("/blog/sample-china-signal-brief", response_class=HTMLResponse)
async def blog_sample_brief() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sample brief: Chinese retail attention on Tesla FSD and Nvidia</title>
<meta name="description" content="A worked example of a Chinese-web signal brief built from Baidu, Weibo, Toutiao and ChainCatcher data with the ChinaWire API.">
<style>body{{font-family:system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 16px;line-height:1.65}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 6px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #eee;padding:8px;text-align:left}}</style></head>
<body><h1>Sample brief: Chinese retail attention on Tesla FSD and Nvidia</h1>
<p>This is a worked example of the brief a research note can include, built only from the ChinaWire API. Data below was collected on 2026-12-05 around 09:05 UTC; hot values are the platforms' own scores and move during the day.</p>
<h2>Tesla: FSD launch is the story</h2>
<table>
<tr><th>Board</th><th>Rank</th><th>Item</th><th>Hot</th></tr>
<tr><td>Toutiao</td><td>1</td><td>特斯拉中国辅助驾驶套件开放</td><td>12,512,111</td></tr>
<tr><td>Baidu</td><td>5</td><td>特斯拉FSD在华售价</td><td>7,523,095</td></tr>
<tr><td>Baidu</td><td>20</td><td>已有车主收到特斯拉FSD推送</td><td>6,081,766</td></tr>
<tr><td>Weibo</td><td>25</td><td>特斯拉FSD测试首撞</td><td>225,058</td></tr>
<tr><td>Weibo</td><td>38</td><td>特斯拉FSD多版本实测体验</td><td>138,967</td></tr>
</table>
<p>Reading: this is not a single headline but a cluster - pricing (Baidu #5), rollout (Baidu #20), and first crash tests (Weibo #25). On Toutiao the topic is the number one item of the day. For a Tesla note, the Chinese-language angle is <b>FSD pricing and real-world rollout</b>, not the US headlines.</p>
<h2>Nvidia: negative tone in both markets</h2>
<table>
<tr><th>Board</th><th>Rank</th><th>Item</th><th>Hot</th></tr>
<tr><td>Toutiao</td><td>4</td><td>美股三大指数收跌 英伟达大幅下挫</td><td>9,269,200</td></tr>
<tr><td>Baidu</td><td>16</td><td>美股收盘：纳指跌超2% 英伟达跌近8%</td><td>6,478,178</td></tr>
<tr><td>Baidu</td><td>43</td><td>AI交易遭重创 英伟达甲骨文暴跌</td><td>3,899,284</td></tr>
<tr><td>Toutiao</td><td>37</td><td>英伟达确认推迟提交季度10-Q文件</td><td>341,877</td></tr>
</table>
<p>Plus one ChainCatcher headline: "英伟达发现财务报告内部控制重大缺陷，但未导致此前发布的财务报表出错". The Chinese boards are amplifying the drawdown and the filing delay together, which is a different emphasis from a US-only feed.</p>
<h2>How to reproduce this</h2>
<pre>GET {BASE_URL}/v1/trending/all?limit=50   $0.005
GET {BASE_URL}/v1/news/en?limit=20        $0.003
# filter items for the company, keep the fetch timestamp</pre>
<p>For WeChat coverage of the same names, pass the article URL to <code>/v1/wechat</code> or a list of up to 10 to <code>/buy/batch</code>.</p>
<h2>What a deliverable looks like</h2>
<ul>
<li>one table per company with board, rank, item and hot value;</li>
<li>one paragraph on what the cluster means;</li>
<li>one ChainCatcher line if the name has crypto exposure;</li>
<li>the fetch timestamp, so the note is dated evidence rather than a live quote.</li>
</ul>
<p>If you want this for a specific name, send it and I will run one free brief: <a href="/for-analysts">/for-analysts</a>.</p>
</body></html>"""


@app.get("/briefs", response_class=HTMLResponse)
async def briefs() -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Custom China signal brief - ChinaWire</title>
<meta name="description" content="A one-off research brief on what the Chinese web says about a company or topic: Baidu, Weibo, Douyin, Toutiao, Bilibili hot search plus Chinese crypto headlines, with sources and fetch timestamps. 50 USDC.">
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;line-height:1.65}}
code,pre{{background:#f5f5f5;border-radius:6px}}code{{padding:2px 6px}}pre{{padding:14px;white-space:pre-wrap;word-break:break-word}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #eee;padding:8px;text-align:left}}</style></head>
<body><h1>Custom China signal brief</h1>
<p>One topic. One deliverable. What the Chinese web is actually saying, with sources you can cite.</p>
<h2>What you get</h2>
<ul>
<li>A Markdown/HTML brief on one company, product or topic;</li>
<li>Every hit from Baidu hot search, Weibo hot search, Douyin hot search, Toutiao hot board and Bilibili trending, with rank, hot value and link;</li>
<li>Matching Chinese crypto headlines if the name has token exposure;</li>
<li>The <b>fetch timestamp</b> on every row, so the brief is dated evidence, not a live quote;</li>
<li>If the topic is <b>not</b> in the Chinese top-50 today, the brief says so explicitly - that is also a signal.</li>
</ul>
<p><a href="/blog/sample-china-signal-brief">See a free sample brief (Tesla FSD / Nvidia)</a>.</p>
<h2>Price and delivery</h2>
<table><tr><th>Deliverable</th><th>Price</th><th>What it is</th></tr>
<tr><td>Signal brief (hot-search map)</td><td><b>50 USDC</b></td><td>Five boards + crypto headlines, per-row timestamp and link; 24h</td></tr>
<tr><td>Rush signal brief</td><td>80 USDC</td><td>Same, within 4h</td></tr>
<tr><td>Market intelligence report</td><td>from 150 USDC</td><td>Timeline, user feedback, sentiment, implications, evidence table; scoped per topic, 3-5 days</td></tr></table>
<p>Example of the deeper format: <a href="/samples/tesla-fsd-china">Tesla FSD in China (sample report)</a>.</p>
<p>Pay to <code>{PAY_TO}</code> on Base, then send the transaction hash and your topic to <b>zhuanqian.hunter@tutamail.com</b>. You get the brief as Markdown plus a hosted link.</p>
<h2>Order now</h2>
<form id="brief-form">
<input id="topic" placeholder="Topic, e.g. 特斯拉 or NIO or a product name" style="width:100%;padding:10px;box-sizing:border-box;margin-bottom:8px">
<input id="tx" placeholder="Base transaction hash (0x...)" style="width:100%;padding:10px;box-sizing:border-box;margin-bottom:8px">
<button type="submit" style="padding:10px 18px;cursor:pointer">Generate my brief</button>
</form>
<p id="status"></p><div id="result"></div>
<script>
document.getElementById('brief-form').addEventListener('submit', async function(e){{
  e.preventDefault();
  var st=document.getElementById('status'), out=document.getElementById('result');
  st.textContent='checking payment...'; out.innerHTML='';
  try{{
    var r=await fetch('/briefs/order',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{topic:document.getElementById('topic').value,tx_hash:document.getElementById('tx').value}})}});
    var j=await r.json();
    if(!r.ok){{ st.textContent='failed: '+(j.detail||r.status); return; }}
    st.textContent='paid and generated.';
    out.innerHTML='<p><a href="'+j.url+'">Open your brief</a></p><pre>'+j.markdown.replace(/</g,'&lt;')+'</pre>';
  }}catch(err){{ st.textContent='request failed: '+err; }}
}});
</script>
<p>Not sure it fits? Send one topic first and I will run a <a href="/preview/wechat">free preview</a>-level sample so you can judge the format before paying.</p>
<h2>Why this exists</h2>
<p>Most equity/research workflows cite English sources only. Chinese retail attention and WeChat coverage often move first, but are hard to collect and hard to date. This is the smallest paid unit of that data work.</p>
</body></html>"""


BRIEFS_FILE = os.environ.get("BRIEFS_FILE", "/opt/zhuanqian/chinawire/briefs.json")
BRIEFS: dict[str, dict[str, Any]] = {}


def _load_briefs() -> dict[str, dict[str, Any]]:
    try:
        with open(BRIEFS_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_briefs() -> None:
    try:
        with open(BRIEFS_FILE, "w", encoding="utf-8") as fh:
            json.dump(BRIEFS, fh, ensure_ascii=False)
    except Exception:
        pass


BRIEFS = _load_briefs()


async def _make_brief(topic: str) -> str:
    data = await _trend_bundle(50)
    try:
        page = await fetch("https://www.chaincatcher.com/", UA_DESKTOP, NEWS_HOSTS)
        data["news"] = parse_news(page, 50)
        cache_set("news:50", data["news"])
    except Exception:
        pass
    checked = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    boards = [("baidu", "Baidu hot search", "word"), ("douyin", "Douyin hot search", "word"),
              ("weibo", "Weibo hot search", "word"), ("toutiao", "Toutiao hot board", "title"),
              ("bilibili", "Bilibili trending", "title"), ("news", "ChainCatcher headlines", "title")]
    lines = [f"# China signal brief: {topic}", "", f"generated: {checked}", "",
             "| board | checked at | rank | item | hot | link |", "|---|---|---|---|---|---|"]
    hit_count = 0
    for key, label, field in boards:
        items = (data.get(key) or {}).get("items", [])
        hits = []
        for it in items:
            text = it.get(field) or ""
            if topic.lower() in text.lower():
                hits.append(it)
        if hits:
            hit_count += len(hits)
            for it in hits:
                lines.append(f"| {label} | {checked} | {it.get('rank','')} | {str(it.get(field,'')).replace('|','/')} | {it.get('hot','')} | {it.get('url','')} |")
        else:
            lines.append(f"| {label} | {checked} | - | no hit in the current top 50 | - | - |")
    lines += ["", f"checked {len(boards)} sources at {checked}; {hit_count} hits for this topic.",
              "A 'no hit' row means the term was absent from that board's current top 50, not that the platform was unchecked.",
              "Sources: Baidu/Weibo/Douyin/Toutiao/Bilibili hot boards + ChainCatcher."]
    return "\n".join(lines)


@app.post("/briefs/order")
async def briefs_order(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")
    topic = (body.get("topic") or "").strip()
    tx_hash = (body.get("tx_hash") or "").strip()
    if not topic or len(topic) > 80:
        raise HTTPException(status_code=400, detail="topic must be 1-80 characters")
    try:
        ok, detail = await verify_usdc(tx_hash, 50000000)  # 50 USDC
    except Exception:
        raise HTTPException(status_code=502, detail="could not reach the Base RPC")
    if not ok:
        raise HTTPException(status_code=400, detail=detail)
    USED_TX.add(tx_hash.lower())
    save_used_tx()
    markdown = await _make_brief(topic)
    brief_id = uuid.uuid4().hex[:12]
    BRIEFS[brief_id] = {"topic": topic, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "markdown": markdown}
    _save_briefs()
    return JSONResponse({"id": brief_id, "url": f"{BASE_URL}/briefs/{brief_id}", "markdown": markdown})


@app.get("/briefs/{brief_id}", response_class=HTMLResponse)
async def brief_view(brief_id: str) -> str:
    brief = BRIEFS.get(brief_id)
    if not brief:
        raise HTTPException(status_code=404, detail="brief not found")
    body = html_lib.escape(brief["markdown"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>China signal brief: {html_lib.escape(brief['topic'])}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 16px;line-height:1.6}}pre{{background:#f7f7f7;padding:16px;white-space:pre-wrap;word-break:break-word;border-radius:8px}}</style>
</head><body><h1>China signal brief: {html_lib.escape(brief['topic'])}</h1><p>generated {brief['created']}</p><pre>{body}</pre></body></html>"""


SAMPLES_DIR = os.environ.get("SAMPLES_DIR", "/opt/zhuanqian/chinawire/samples")


@app.get("/samples/tesla-fsd-china", response_class=HTMLResponse)
async def sample_tesla() -> str:
    path = os.path.join(SAMPLES_DIR, "tesla-fsd-china-deep-v1.md")
    try:
        with open(path, encoding="utf-8") as fh:
            body = fh.read()
    except Exception:
        raise HTTPException(status_code=404, detail="sample not found")
    import html as html_lib
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Tesla FSD in China - sample market intelligence report</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 16px;line-height:1.6}}pre{{background:#f7f7f7;padding:16px;white-space:pre-wrap;word-break:break-word;border-radius:8px}}</style>
</head><body><pre>{html_lib.escape(body)}</pre></body></html>"""


@app.get("/llms.txt", response_class=HTMLResponse)
async def llms() -> str:
    text = """# ChinaWire

ChinaWire is a pay-per-call API for Chinese web content, built for AI agents.

## Endpoints

- GET __BASE__/buy - manual USDC checkout (0.005 USDC on Base, paste the tx hash) for the full article
- GET __BASE__/preview/wechat?url=<mp.weixin.qq.com article> - free - title, account, published_at and a 300-char excerpt
- GET __BASE__/v1/wechat?url=<mp.weixin.qq.com article> - $0.005 - title, account, published_at, markdown, images

Free trial: `GET /trial/nonce`, sign the returned message with your wallet (EIP-191), then call a paid GET endpoint with `?trial=1` plus `x-trial-wallet`, `x-trial-signature`, `x-trial-nonce` for one free call per wallet.
- POST __BASE__/v1/wechat/batch - $0.01 - JSON body {"urls": [...]} up to 10 articles
- GET __BASE__/v1/telegram/<channel>?limit=20 - $0.003 - recent posts from a public Telegram channel preview
- GET __BASE__/v1/news?limit=20 - $0.002 - ChainCatcher Chinese crypto news headlines
- GET __BASE__/v1/news/en?limit=10 - $0.003 - the same headlines translated to English
- GET __BASE__/v1/trending/baidu?limit=20 - $0.002 - Baidu hot-search ranking (Chinese trending topics)
- GET __BASE__/v1/trending/douyin?limit=20 - $0.002 - Douyin hot-search ranking
- GET __BASE__/v1/trending/all?limit=20 - $0.005 - Baidu + Douyin hot search and crypto headlines in one call
- Custom brief: GET __BASE__/briefs - a one-off China signal brief for 50 USDC (self-serve order at POST __BASE__/briefs/order)
- GET __BASE__/v1/trending/bilibili?limit=20 - $0.002 - Bilibili trending videos
- GET __BASE__/v1/trending/toutiao?limit=20 - $0.002 - Toutiao hot board
- GET __BASE__/v1/trending/weibo?limit=20 - $0.002 - Weibo hot search
- GET __BASE__/demo/wechat?url=... and /demo/telegram/<channel> - free, 10 req/hour/IP
- GET __BASE__/health - free

## Payment

Protected endpoints answer HTTP 402 with a payment-required header (x402 v2) describing an exact USDC transfer on Base (eip155:8453, asset 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913). Pay with any x402 client and retry with the PAYMENT-SIGNATURE header. No API key or signup.

## Source

https://github.com/seayeah12138-bit/chinawire
"""
    return text.replace("__BASE__", BASE_URL)

@app.post("/v1/wechat/batch")
async def wechat_batch(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    urls = body.get("urls") if isinstance(body, dict) else None
    if not isinstance(urls, list) or not (1 <= len(urls) <= 10):
        raise HTTPException(status_code=400, detail="urls must be a list of 1-10 URLs")

    async def one(u: str) -> dict[str, Any]:
        if not isinstance(u, str):
            return {"url": str(u), "error": "invalid URL"}
        try:
            require_host(u, WECHAT_HOSTS)
        except HTTPException:
            return {"url": u, "error": "only mp.weixin.qq.com URLs"}
        key = "wx:" + u
        data = cache_get(key)
        if data is None:
            try:
                page = await fetch(u, UA_WECHAT)
                data = parse_wechat(page, u)
                cache_set(key, data)
            except HTTPException as e:
                return {"url": u, "error": str(e.detail)}
            except Exception:
                return {"url": u, "error": "fetch failed"}
        return data

    results = await asyncio.gather(*(one(u) for u in urls))
    return JSONResponse({"results": results})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT)