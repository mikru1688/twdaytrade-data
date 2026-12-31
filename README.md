# twdaytrade-data

Daily after-hours open data snapshots used by the TWDayTrade iOS app.

A scheduled GitHub Actions workflow fetches public open-data endpoints on weekdays (Taipei 14:43 for the TAIFEX day session, 17:47, 21:13, next-morning 07:13 check incl. TAIFEX night session, and 09:17 backup, the last two also on Saturday for Friday's data; GitHub often starts them hours late) and stores the raw JSON (compact, gzip-compressed) under `data/raw/<source>/<YYYY-MM-DD>.json.gz`. Files are written only when the content changes. Company-profile sources are fetched weekly (Mondays). `STOCK_DAY_ALL` is published by TWSE around 05:20 Taipei the next morning, so it is only expected to reach the previous trading day; the 07:13 check picks it up.

TAIFEX publishes each dataset at two addresses. The collector asks the CSV first, which has a trading day the same evening, and falls back to the OpenAPI, which has it only the next morning, when the CSV fails or is behind. A refusal (HTTP 403, as from 2026-12-25 to about 2026-12-31) is not retried, and the CSV is not asked again in that run. A stored day is never replaced by an older one. The note column of the status comment names the address used.

If a TAIFEX dataset still lacks the day after collecting, the 21:13 run checks the OpenAPI every 15 minutes until 09:00 (`scripts/wait_taifex.py`, normally one small request per check) and starts one more collection as soon as all six datasets have the new day.

## Data sources and license

All data comes from Taiwan Stock Exchange, Taipei Exchange and Taiwan Futures Exchange open-data endpoints, published as government open data under the [Open Government Data License, version 1.0](https://data.gov.tw/license) (政府資料開放授權條款－第1版). TAIFEX rows are stored under the CSV column names, whichever address was read; the OpenAPI URLs below are the fallback, and the CSV is `https://www.taifex.com.tw/data_gov/taifex_open_data.asp?data_name=<the last part of the OpenAPI URL>`. Provider: Securities and Futures Bureau, Financial Supervisory Commission (金融監督管理委員會證券期貨局). Per-dataset license entries on data.gov.tw are being verified; sources that do not qualify will be removed.

| Source | Endpoint |
|---|---|
| 上櫃股票三大法人買賣明細資訊 | `https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading` |
| 上櫃股票投信買賣超彙總表 | `https://www.tpex.org.tw/openapi/v1/tpex_3insti_trading` |
| 上市公司基本資料 | `https://openapi.twse.com.tw/v1/opendata/t187ap03_L` |
| 上櫃股票基本資料 | `https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O` |
| 上市個股日成交資訊 | `https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL` |
| 上櫃股票收盤行情 | `https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes` |
| 集中市場漲跌證券數統計表（追蹤是否恢復更新） | `https://openapi.twse.com.tw/v1/opendata/twtazu_od` |
| 臺指選擇權Put/Call比（data.gov.tw 11322） | `https://openapi.taifex.com.tw/v1/PutCallRatio` |
| 期貨市場三大法人-區分各期貨契約-依日期（11596） | `…/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate` |
| 期貨大額交易人未沖銷部位資料（11337） | `…/v1/OpenInterestOfLargeTradersFutures` |
| 期貨每日交易行情（11319，含一般／盤後交易時段） | `…/v1/DailyMarketReportFut` |
| 期貨市場三大法人-選擇權買賣權分計-依日期（11600） | `…/v1/MarketDataOfMajorInstitutionalTradersDetailsOfCallsAndPutsBytheDate` |
| 選擇權每日交易行情（11320，含一般／盤後交易時段） | `…/v1/DailyMarketReportOpt` |

## Derived data

`data/derived/retail_long_short.json.gz` is **derived data**: totals computed from the daily files of two datasets above, rebuilt from the whole history by `scripts/derive_retail_long_short.py` after each collection (offline; the file changes only when its content does).

| Field | Meaning |
|---|---|
| `schemaVersion` | `1`. Adding an optional field keeps the version; renaming a field or changing its type or meaning raises it |
| `attribution` | Source datasets, provider, year, license and license URL |
| `days[].date` | Trading day (`YYYY-MM-DD`), ascending, from the first to the last day that has both daily files |
| `days[].MTX`, `days[].TMF` | Mini (小型臺指) and micro (微型臺指) TAIEX futures; `null` when that day's data is missing or incomplete |
| `openInterest` | Total open interest, regular session, all expiries including weekly contracts, spreads excluded |
| `institutionalLong`, `institutionalShort` | Long and short open interest summed over the three institutional investor types |
| `close`, `closeContractMonth` | Last traded price (最後成交價) of the nearest monthly contract in the regular session, and its `YYYYMM`; both `null` when there is no price |

All numbers are strings (contract counts without separators; prices as published) or `null`. Trading days are taken from the dates listed in dataset 11322 (臺指選擇權Put/Call比): a listed day inside the range without both daily files has `null` for both products. A missing day is not interpolated. A daily file that has no row at all for either product is treated as a source change: the derived file is not updated.

Sources: Securities and Futures Bureau, Financial Supervisory Commission (金融監督管理委員會證券期貨局), 2015, [期貨每日交易行情 (11319)](https://data.gov.tw/dataset/11319) and [期貨市場三大法人-區分各期貨契約-依日期 (11596)](https://data.gov.tw/dataset/11596), under the [Open Government Data License, version 1.0](https://data.gov.tw/license). For reference only.

## After-hours push

`.github/workflows/push.yml` runs after every collection, successful or not. (The morning collection started by the waiting job raises no `workflow_run`, so `collect.yml` starts the check itself with `repository_dispatch`.) It also runs at 02:23 Taipei from Tuesday to Saturday and waits for 07:30, because no collection may end in the early morning when the data was complete the evening before. When the five TAIFEX folders the app reads all have a new trading day, it sends one push to an FCM topic at 07:30 Taipei or later (never from 23:00 to 07:30, never on the evening of the trading day itself). The rules are in `scripts/after_hours_push.py`.

| Repository variable | Meaning |
|---|---|
| `PUSH_MODE` | `record`: store when a push would be sent, send nothing. `send`: send. Missing or anything else: do nothing |
| `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_PUSH_SERVICE_ACCOUNT` | Identifiers for the short-lived FCM token. There is no stored key; only `main` of this repository can get a token |

- `state/after_hours_push.json` holds the last day per topic and mode. The very first run only stores the current day as the starting point; after switching from `record` to `send`, the first day sent is the one after the last recorded day.
- The state is stored before sending. `sending` that stays there means the outcome is unknown: that day is not sent again and a comment appears on the status issue. `failed` is sent again by the next run.
- **Stop**: set `PUSH_MODE` to `off`, and cancel a run of "After-hours push" that is already waiting.
- **Resume**: set it back to `send`. A day already stored is not repeated; if several days were missed, only the newest is sent.
- **Remove**: delete `push.yml`, the script, its tests, the state file and the "Start the push check" step in `collect.yml`. Collection does not depend on them.
- Running the workflow by hand only checks the permission (`validate_only`); it delivers nothing.

## Disclaimer

The data is for reference only. Announcements by the Taiwan Stock Exchange, the Taipei Exchange and the Taiwan Futures Exchange prevail. Nothing here is investment advice.
