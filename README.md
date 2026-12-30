# twdaytrade-data

Daily after-hours open data snapshots used by the TWDayTrade iOS app.

A scheduled GitHub Actions workflow fetches public open-data endpoints on weekdays (Taipei 14:43 for the TAIFEX day session, 17:47, 21:13, next-morning 07:13 check incl. TAIFEX night session, and 09:17 backup; GitHub often starts them hours late) and stores the raw JSON (compact, gzip-compressed) under `data/raw/<source>/<YYYY-MM-DD>.json.gz`. Files are written only when the content changes. Company-profile sources are fetched weekly (Mondays). `STOCK_DAY_ALL` is published by TWSE around 05:20 Taipei the next morning, so it is only expected to reach the previous trading day; the 07:13 check picks it up.

TAIFEX OpenAPI also shows a new trading day only the next morning. After collecting, the 21:13 run therefore checks TAIFEX every 15 minutes until 09:00 (`scripts/wait_taifex.py`, normally one small request per check) and starts one more collection as soon as all six datasets have the new day.

## Data sources and license

All data comes from Taiwan Stock Exchange, Taipei Exchange and Taiwan Futures Exchange OpenAPI endpoints, published as government open data under the [Open Government Data License, version 1.0](https://data.gov.tw/license) (政府資料開放授權條款－第1版). TAIFEX rows are stored under the column names of the CSV edition of the same datasets (the collector read that edition until 2026-12-24; values are identical). Provider: Securities and Futures Bureau, Financial Supervisory Commission (金融監督管理委員會證券期貨局). Per-dataset license entries on data.gov.tw are being verified; sources that do not qualify will be removed.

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

## Disclaimer

The data is for reference only. Announcements by the Taiwan Stock Exchange, the Taipei Exchange and the Taiwan Futures Exchange prevail. Nothing here is investment advice.
