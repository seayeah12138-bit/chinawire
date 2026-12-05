# ChinaWire

Machine-readable Chinese web content for AI agents, paid per call in **USDC on Base** via [x402](https://x402.org) — no API key, no signup.

Live endpoint: **https://api.seayeah.top**

## Endpoints

| Endpoint | Price | Returns |
|---|---|---|
| `GET /v1/wechat?url=<mp.weixin.qq.com article>` | $0.005 | title, account, published_at, markdown, images |
| `GET /v1/telegram/<channel>?limit=20` | $0.003 | recent posts from a public channel preview (text, date, views, photos) |
| `GET /demo/wechat?url=...` | free | same as above, 10 req/hour/IP |
| `GET /demo/telegram/<channel>?limit=5` | free | same as above, 10 req/hour/IP |
| `GET /health` | free | `{"ok":true}` |

## Pay with x402

```bash
curl -i "https://api.seayeah.top/v1/wechat?url=https://mp.weixin.qq.com/s/Lx4B349OlD49ihJPnB6YiA"
```

Without payment you get `HTTP 402` with a `payment-required` header describing an exact USDC transfer on Base (`eip155:8453`, asset `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`). Any x402 client can sign the payment and retry with the `PAYMENT-SIGNATURE` header. Settlement is handled by the public [PayAI facilitator](https://facilitator.payai.network).

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install fastapi 'uvicorn[standard]' httpx beautifulsoup4 lxml 'x402[evm,fastapi]'
PAY_TO=0xYourWallet BASE_URL=http://localhost:8091 uvicorn app:app --port 8091
```

## Notes

- WeChat pages are fetched with a WeChat mobile user-agent and parsed from `#js_content`.
- Telegram uses the public `t.me/s/<channel>` preview; channels with previews disabled return an empty list.
- Results are cached in-memory for 5 minutes.

## License

MIT
## Source

https://github.com/seayeah12138-bit/chinawire

## Writing

- [Serving Chinese web content to AI agents](https://dev.to/chinawire/serving-chinese-web-content-to-ai-agents-wechat-to-markdown-baidu-hot-search-and-x402-payments-hem)
- [Making a small API discoverable by AI agents](https://dev.to/chinawire/making-a-small-api-discoverable-by-ai-agents-what-worked-what-did-not-339a)

## Endpoints (current)

| Endpoint | Price | What it returns |
|---|---|---|
| `GET /v1/wechat?url=` | $0.005 | WeChat article: title, account, published_at, markdown, images |
| `POST /v1/wechat/batch` | $0.01 | Up to 10 WeChat URLs, one JSON response |
| `GET /v1/telegram/<channel>?limit=` | $0.003 | Recent posts from a public Telegram channel |
| `GET /v1/news?limit=` | $0.002 | ChainCatcher Chinese crypto headlines |
| `GET /v1/news/en?limit=` | $0.003 | The same headlines with English translations |
| `GET /v1/trending/baidu?limit=` | $0.002 | Baidu hot-search ranking |
| `GET /v1/trending/douyin?limit=` | $0.002 | Douyin hot-search ranking |
| `GET /v1/trending/bilibili?limit=` | $0.002 | Bilibili trending videos |
| `GET /v1/trending/toutiao?limit=` | $0.002 | Toutiao hot board |
| `GET /v1/trending/weibo?limit=` | $0.002 | Weibo hot search |
| `GET /v1/trending/all?limit=` | $0.005 | Baidu + Douyin + crypto headlines in one call |

Free: `/preview/wechat`, `/demo/*`, `/trial` (wallet-signed), `/china-pulse`, `/buy`, `/buy/batch`, `/for-analysts`, `/blog`.

## Datasets

- [Chinese Web Trends](https://www.kaggle.com/datasets/seayeah12138/chinese-web-trends) - daily Baidu/Douyin/Bilibili/crypto snapshots
- [Chinese Crypto News (EN)](https://www.kaggle.com/datasets/seayeah12138/chinese-crypto-news-en) - daily headlines with translations

## Blog / RSS

- https://api.seayeah.top/blog
- https://api.seayeah.top/feed.xml
