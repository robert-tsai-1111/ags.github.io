"""司法院法拍屋查詢 → BigQuery

流程: 開啟查詢頁 → 填入條件並查詢 → 讀取全部分頁 → 全部附加寫入 BigQuery estate_source_jud
      (不做重複檢查; 來源欄位的空值以空白字串 '' 寫入)

用法:
    python3 app-house-c103-keyword_bigquery.py                       # 關鍵字預設 "新北"
    python3 app-house-c103-keyword_bigquery.py 嘉義                   # 位置參數指定關鍵字
    python3 app-house-c103-keyword_bigquery.py -k "新北市 中和區"      # 含空白的關鍵字請加引號
    python3 app-house-c103-keyword_bigquery.py 桃園 --dry-run         # 只爬取與檢查, 不寫入 BigQuery
    python3 app-house-c103-keyword_bigquery.py 桃園 --project my-proj --dataset my_ds --table my_tbl
    python3 app-house-c103-keyword_bigquery.py -h                    # 顯示所有參數

BigQuery 目標未指定時, 依序使用環境變數 BQ_PROJECT / BQ_DATASET / BQ_TABLE, 再使用預設值。
認證: 使用 Application Default Credentials
      (gcloud auth application-default login, 或設定 GOOGLE_APPLICATION_CREDENTIALS)
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import datetime as dt
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode

from google.cloud import bigquery
from playwright.async_api import async_playwright


# ======================================================================
# 設定
# ======================================================================

SEARCH_URL = "https://aomp109.judicial.gov.tw/judbp/wkw/WHD1A02.htm"

# 查詢條件預設值 (皆可由命令列覆蓋; 關鍵字寫入 BigQuery 的 data_key, 拍賣標的寫入 data_type)
DEFAULT_KEYWORD = "新北"
DEFAULT_PROPTYPE = "C103"  # 拍賣標的: 房屋+土地

DEFAULT_PAGE_SIZE = 15
REQUEST_TIMEOUT_MS = 15000

# BigQuery
DEFAULT_BQ_PROJECT = os.getenv("BQ_PROJECT")  # 未設定時使用 ADC 的預設 project
DEFAULT_BQ_DATASET = os.getenv("BQ_DATASET", "apex_dataset_26")
DEFAULT_BQ_TABLE = os.getenv("BQ_TABLE", "estate_source_jud")
SOURCE_SYSTEM = "JUD"

# 司法院原始欄位 (名稱, 說明); 全部以 STRING 落地, 轉型交給後續 view / ETL
# 說明標示「待確認」的欄位, 是依欄位名稱推測, 請對照網站實際內容確認
SOURCE_COLUMNS = [
    # --- 原有欄位 ---
    ("hsimun", "縣市"),
    ("ctmd", "鄉鎮市區"),
    ("budadd", "房屋/土地地址"),
    ("crmyy", "年度"),
    ("crmid", "字軌"),
    ("crmno", "案號"),
    ("saleno", "拍次"),
    ("saledate", "拍賣日期 (原始格式, 可能為民國年)"),
    ("summinprc", "總底價(元)"),
    ("btotal", "總坪數/面積"),
    ("sec", "地段"),
    ("landno", "地號"),
    ("filenm", "公告文件"),
    # --- 網站回傳的其他欄位 (xxxstr 為對應欄位的顯示文字) ---
    ("area3", "區域代碼 (待確認)"),
    ("area3str", "area3 的顯示文字"),
    ("batchno", "批號 (待確認)"),
    ("checkyn", "是否點交 (待確認)"),
    ("checkynstr", "checkyn 的顯示文字"),
    ("comm_yn", "是否為共有 (待確認)"),
    ("commynstr", "comm_yn 的顯示文字"),
    ("crm", "案件識別 (待確認, 可能為年度+字軌+案號)"),
    ("crtid", "法院代碼 (待確認)"),
    ("crtnm", "法院名稱 (待確認)"),
    ("dpt", "股別代碼 (待確認)"),
    ("dptstr", "dpt 的顯示文字"),
    ("emptyyn", "是否空屋/騰空 (待確認)"),
    ("emptyynstr", "emptyyn 的顯示文字"),
    ("latitude", "緯度"),
    ("longitude", "經度"),
    ("minprice", "底價 (待確認, 與 summinprc 總底價不同)"),
    ("newareano", "新地區編號 (待確認)"),
    ("ordno", "序號 (待確認)"),
    ("para", "待確認"),
    ("pic_cnt", "照片數量 (待確認)"),
    ("qtystr", "數量/持分文字 (待確認)"),
    ("rmk", "備註"),
    ("rmkexcel", "備註 (匯出用版本, 待確認)"),
    ("rowid", "網站資料列識別碼"),
    ("rrange", "權利範圍 (待確認)"),
    ("saleamt", "拍賣金額 (待確認)"),
    ("saleamtstr", "saleamt 的顯示文字"),
    ("saledate1", "拍賣日期 (另一種格式, 待確認)"),
    ("salenostr", "拍次的顯示文字"),
    ("secstr", "地段的顯示文字"),
    ("subsec", "小段"),
    ("summinprcstr", "總底價的顯示文字"),
    ("sumprice", "總價 (待確認)"),
    ("sumpricestr", "sumprice 的顯示文字"),
]
SOURCE_FIELDS = [name for name, _ in SOURCE_COLUMNS]

# record_key = SHA256("crmyy|crmid|crmno|saleno") (案號 + 拍次)
# 僅供下游分組/去重參考, 寫入時不檢查重複, 因此 record_key 在 table 中不保證唯一
KEY_FIELDS = ["crmyy", "crmid", "crmno", "saleno"]

# 爬蟲實際提供的欄位
LOAD_COLUMNS = (
    ["record_key", "source_system"]
    + SOURCE_FIELDS
    + ["data_key", "data_type", "batch_id", "ingested_at"]
)

# 實際寫入 table 的欄位 (多一個 etl_status, 新增資料固定為 'NEW')
WRITE_COLUMNS = LOAD_COLUMNS + ["etl_status"]

# 由下游 ETL 回填的欄位 (爬蟲不寫入; 例外: 新增時 etl_status 明確寫入 'NEW')
ETL_COLUMNS = ["natural_key", "master_id", "etl_status", "processed_at"]
TIMESTAMP_COLUMNS = {"ingested_at", "processed_at"}

@dataclass(frozen=True)
class Config:
    """一次執行的所有參數 (由命令列解析而來)"""
    keyword: str
    proptype: str = DEFAULT_PROPTYPE
    project: str | None = DEFAULT_BQ_PROJECT
    dataset: str = DEFAULT_BQ_DATASET
    table: str = DEFAULT_BQ_TABLE
    dry_run: bool = False


# ======================================================================
# BigQuery 建表語法
# ======================================================================


def build_create_table_ddl(table: str) -> str:
    """由欄位清單產生 CREATE TABLE 語法 (與 SOURCE_COLUMNS 永遠一致)"""
    cols = (
        [("record_key", "STRING NOT NULL", "業務鍵雜湊: SHA256(crmyy|crmid|crmno|saleno), 不保證唯一, 供下游分組/去重使用"),
         ("source_system", "STRING", "來源系統, 固定為 JUD (司法院法拍屋)")]
        + [(name, "STRING", desc) for name, desc in SOURCE_COLUMNS]
        + [("data_key", "STRING", "查詢關鍵字, 例如 新北"),
           ("data_type", "STRING", "拍賣標的代碼, 例如 C103"),
           ("batch_id", "STRING", "爬蟲執行批次編號"),
           ("ingested_at", "TIMESTAMP NOT NULL", "寫入時間 (UTC)"),
           ("natural_key", "STRING", "ETL 正規化後的自然鍵, 與 estate_master.natural_key 同格式"),
           ("master_id", "STRING", "對應到 estate_master.master_id, 未比對成功為 NULL"),
           ("etl_status", "STRING DEFAULT 'NEW'", "NEW / MATCHED / REJECTED"),
           ("processed_at", "TIMESTAMP", "ETL 處理時間")]
    )
    lines = ",\n".join(
        f"  {name:<14} {typ} OPTIONS(description = '{desc}')" for name, typ, desc in cols
    )
    return (
        f"CREATE TABLE IF NOT EXISTS `{table}` (\n{lines}\n)\n"
        "PARTITION BY DATE(ingested_at)\n"
        "CLUSTER BY ctmd, etl_status, record_key\n"
        "OPTIONS (\n  description = '司法院法拍屋原始暫存資料 (Layer 1 landing), 尚未對應 Master ID'\n)"
    )


# ======================================================================
# 分頁 request 工具
# ======================================================================

def build_paged_payload(raw_post_data: str | None, page_num: int, page_size: int) -> str:
    """沿用原始 request payload, 僅更新 pageNum 與 pageSize"""
    params = parse_qsl(raw_post_data or "", keep_blank_values=True)
    updated = []
    has_page_num = has_page_size = False

    for key, val in params:
        if key == "pageNum":
            updated.append((key, str(page_num)))
            has_page_num = True
        elif key == "pageSize" and page_size > 0:
            updated.append((key, str(page_size)))
            has_page_size = True
        else:
            updated.append((key, val))

    if not has_page_num:
        updated.append(("pageNum", str(page_num)))
    if not has_page_size and page_size > 0:
        updated.append(("pageSize", str(page_size)))

    return urlencode(updated)


def build_forward_headers(orig_headers: dict[str, str]) -> dict[str, str]:
    """沿用原始 request headers, 移除不適合轉送的標頭"""
    skip_keys = {"content-length", "cookie", "host", "accept-encoding"}

    headers = {
        k: v
        for k, v in (orig_headers or {}).items()
        if k.lower() not in skip_keys
    }
    headers.setdefault(
        "Content-Type", "application/x-www-form-urlencoded; charset=UTF-8"
    )
    return headers


# ======================================================================
# BigQuery
# ======================================================================

def check_data_quality(records: list[dict]) -> None:
    """檢查網站回傳的欄位是否和 table 欄位相符
    - 網站多出的欄位: 不會寫入 (已無 raw_json 欄位), 先警告
    - 整欄全空的欄位: 通常是欄位名稱對不上, 否則會靜默寫入一整欄 NULL
    """
    seen = set().union(*(r.keys() for r in records))
    unknown = sorted(seen - set(SOURCE_FIELDS))
    if unknown:
        print(f"⚠️ 網站回傳了 table 沒有的欄位, 這些欄位不會寫入: {unknown}")

    total = len(records)
    filled = {
        k: sum(1 for r in records if r.get(k) not in (None, ""))
        for k in SOURCE_FIELDS
    }
    partial = {k: n for k, n in filled.items() if 0 < n < total}
    print(
        f"INFO 欄位填值檢查 ({total} 筆): 全部有值 {sum(n == total for n in filled.values())} 欄, "
        f"部分有值 {len(partial)} 欄, 全空 {sum(n == 0 for n in filled.values())} 欄"
    )
    if partial:
        print("INFO 部分有值的欄位: " + ", ".join(f"{k}={n}/{total}" for k, n in partial.items()))

    empty = [k for k, n in filled.items() if n == 0]
    if empty:
        print(f"⚠️ 以下欄位在全部 {len(records)} 筆資料中都是空值 (請確認欄位名稱): {empty}")


def validate_target_schema(client, target: str) -> dict[str, str]:
    """寫入前比對實際 table 的 schema, 不符就中止, 避免寫到一半才失敗
    回傳 {欄位名稱: 欄位模式 (REQUIRED / NULLABLE)}, 載入時的 schema 必須與 table 的模式一致"""
    table_schema = client.get_table(target).schema
    actual = {f.name: f.field_type for f in table_schema}
    expected = {
        c: "TIMESTAMP" if c in TIMESTAMP_COLUMNS else "STRING"
        for c in LOAD_COLUMNS + ETL_COLUMNS
    }

    missing = [c for c in expected if c not in actual]
    wrong = [
        f"{c} (table={actual[c]}, 程式={t})"
        for c, t in expected.items()
        if c in actual and actual[c] != t
    ]
    if missing or wrong:
        raise RuntimeError(
            f"BigQuery table schema 與程式不符: 缺少欄位={missing}, 型別不符={wrong}\n"
            "若為新增欄位, 請先執行 estate_source_jud_create_table.sql 中的 ALTER TABLE 段落"
        )

    extra = [c for c in actual if c not in expected]
    if extra:
        print(f"⚠️ table 有程式不認得的欄位 (不影響寫入): {extra}")

    return {f.name: f.mode for f in table_schema}


def build_bq_rows(records: list[dict], data_key: str, data_type: str, batch_id: str, ingested_at: str) -> list[dict]:
    """轉換成 BigQuery 資料列: 不去重、不略過任何一筆

    - 來源欄位的空值 (None / 空字串) 一律填入空白字串 ''
    - record_key = SHA256(業務鍵欄位), 僅供下游分組/去重參考, 不保證唯一
    """
    rows = []

    for rec in records:
        row = {
            k: "" if rec.get(k) is None else str(rec[k]).strip()
            for k in SOURCE_FIELDS
        }

        key_text = "|".join(row[k] for k in KEY_FIELDS)

        row.update(
            record_key=hashlib.sha256(key_text.encode("utf-8")).hexdigest(),
            source_system=SOURCE_SYSTEM,
            data_key=data_key,
            data_type=data_type,
            batch_id=batch_id,
            ingested_at=ingested_at,
            etl_status="NEW",  # 明確寫入, 不依賴欄位 DEFAULT; 下游以 etl_status = 'NEW' 撈取待處理資料
        )
        rows.append(row)

    return rows


def generate_to_bigquery_table(records: list[dict], cfg: Config, expected_total: int = 0) -> int:
    """將所有分頁彙總的資料「全部」附加寫入 BigQuery estate_source_jud

    - 不做重複檢查: 抓到幾筆就寫入幾筆 (每次執行都是新增, 重複執行會累積資料)
    - 同一次執行的資料以 batch_id 區分
    - 筆數 < 網站 totalNum 時丟出例外, 不寫入不完整的資料
    - 回傳寫入的筆數
    """
    if not records:
        print("⚠️ 無資料, 略過寫入 BigQuery")
        return 0

    if expected_total and len(records) < expected_total:
        raise RuntimeError(
            f"資料不完整 ({len(records)}/{expected_total} 筆), "
            "為避免寫入不完整資料, 已中止寫入 BigQuery"
        )

    check_data_quality(records)

    now = dt.datetime.now(dt.timezone.utc)
    batch_id = now.strftime("%Y%m%d%H%M%S")
    rows = build_bq_rows(records, cfg.keyword, cfg.proptype, batch_id, now.isoformat())

    print(f"INFO BigQuery 準備寫入 {len(rows)} 筆 (全部寫入, 不去重) batch_id={batch_id}")

    if cfg.dry_run:
        sample = {k: rows[0][k] for k in ("hsimun", "ctmd", "budadd", "saledate", "summinprc", "data_key", "data_type")}
        print(f"🧪 dry-run: 不寫入 BigQuery。範例資料: {sample}")
        return 0

    client = bigquery.Client(project=cfg.project)
    target = f"{client.project}.{cfg.dataset}.{cfg.table}"

    # 1. 確保 table 存在 (含分區、叢集、欄位說明), 並驗證 schema
    client.query(build_create_table_ddl(target)).result()
    modes = validate_target_schema(client, target)

    # 2. 直接附加 (Load Job: 批次載入, 單一工作要嘛全成功要嘛全失敗)
    #    欄位模式 (REQUIRED / NULLABLE) 取自實際 table, 否則 BigQuery 會回報 schema 不符
    schema = [
        bigquery.SchemaField(
            c, "TIMESTAMP" if c in TIMESTAMP_COLUMNS else "STRING", mode=modes[c]
        )
        for c in WRITE_COLUMNS
    ]
    job = client.load_table_from_json(
        rows,
        target,
        job_config=bigquery.LoadJobConfig(
            schema=schema, write_disposition="WRITE_APPEND"
        ),
    )
    job.result()

    written = getattr(job, "output_rows", None) or len(rows)
    print(f"✓ 已寫入 BigQuery `{target}`: {written} 筆 (batch_id={batch_id})")
    return written


# ======================================================================
# 網頁操作: 開啟頁面、填寫條件、送出查詢
# ======================================================================

async def goto_with_retry(page, url: str, retries: int = 5) -> None:
    """具備 DNS 重試功能的開啟網頁函數"""
    for attempt in range(1, retries + 1):
        try:
            print(f"Navigating to {url} (Attempt {attempt}/{retries})...")
            await page.goto(url, wait_until="domcontentloaded", timeout=REQUEST_TIMEOUT_MS)
            print("✓ Successfully connected!")
            return
        except Exception as e:
            print(f"⚠️ Connection failed ({e}). Retrying in 2 seconds...")
            await asyncio.sleep(2)

    raise RuntimeError(f"Failed to connect to {url} after {retries} attempts.")


async def find_form_frame(page):
    """搜尋包含查詢表單的 Frame, 找不到則使用主頁面"""
    for frame in page.frames:
        if await frame.locator("input[type='text']").count() > 0:
            print(f"Found input form in frame: {frame.url or 'inline-frame'}")
            return frame
    return page


async def fill_keyword(target, keyword: str) -> None:
    locator = target.locator(
        "input#kwd, input#txt_keyword, input[name='kwd'], input[type='text']"
    ).first
    try:
        await locator.wait_for(state="visible", timeout=10000)
        await locator.fill(keyword)
        print(f"✓ 成功填入關鍵字: {keyword}")
    except Exception as e:
        raise RuntimeError(f"關鍵字欄位填寫失敗 ({keyword}): {e}") from e


async def select_proptype(target, proptype: str) -> None:
    locator = target.locator(
        f'input[type="radio"][name="proptype"]#proptype_{proptype.lower()}'
    )
    try:
        await locator.wait_for(state="visible", timeout=10000)
        await locator.check()
        print(f"✓ 成功選取拍賣標的: {proptype}")
    except Exception as e:
        raise RuntimeError(f"拍賣標的選取失敗 ({proptype}), 請確認代碼是否正確: {e}") from e


async def select_scope_all(target) -> None:
    """權利範圍 = 全部 (下拉選單或 radio 兩種版面都支援)"""
    try:
        select = target.locator("select#sys_rgt, select[name='sys_rgt']").first
        if await select.count() > 0:
            await select.select_option(label="全部")
        else:
            radio = target.locator("label:has-text('全部') input, input[value='全部']").first
            if await radio.count() == 0:
                return
            await radio.check()
        print("✓ 已選擇權利範圍: 全部")
    except Exception as e:
        print(f"⚠️ 權利範圍選擇失敗: {e}")


async def submit_search(page, target):
    """點擊查詢並攔截第一頁的 Response"""
    button = target.locator(
        "button:has-text('查詢'), "
        "input[type='submit'][value='查詢'], "
        "input[type='button'][value='查詢'], "
        "a:has-text('查詢')"
    ).first

    if await button.count() == 0:
        raise RuntimeError("找不到查詢按鈕")

    async with page.expect_response(
        lambda res: res.status == 200 and "QUERY" in res.url,
        timeout=REQUEST_TIMEOUT_MS,
    ) as response_info:
        await button.click()

    return await response_info.value


# ======================================================================
# 讀取全部分頁
# ======================================================================

async def calc_last_page(target, total_num: int, page_size: int) -> int:
    """優先用 totalNum / pageSize 計算; 取不到時改讀頁面上的「第 x / y 頁」"""
    if total_num > 0 and page_size > 0:
        return (total_num + page_size - 1) // page_size

    label = target.locator(r"text=/第\s*\d+\s*\/\s*\d+\s*頁/")
    if await label.count() > 0:
        match = re.search(r"第\s*\d+\s*/\s*(\d+)\s*頁", await label.first.inner_text())
        if match:
            return int(match.group(1))

    return 1


async def fetch_all_records(context, target, first_response) -> tuple[list[dict], int]:
    """讀取第 1 頁, 再沿用其 request/payload 只更新 pageNum 讀取其餘分頁
    回傳 (全部資料, 網站回報的總筆數)"""
    first_json = json.loads(await first_response.text())
    records = list(first_json.get("data", []))

    page_info = first_json.get("pageInfo") or {}
    total_num = int(page_info.get("totalNum") or 0)
    page_size = int(page_info.get("pageSize") or DEFAULT_PAGE_SIZE)
    last_page = await calc_last_page(target, total_num, page_size)

    print(
        f"✓ 已抓取第 1 頁資料 ({len(records)} 筆), "
        f"總筆數 {total_num}, 每頁 {page_size} 筆, 共 {last_page} 頁"
    )

    first_req = first_response.request
    headers = build_forward_headers(first_req.headers)

    for page_num in range(2, last_page + 1):
        payload = build_paged_payload(first_req.post_data, page_num, page_size)

        try:
            res = await context.request.post(
                first_req.url, data=payload, headers=headers, timeout=REQUEST_TIMEOUT_MS
            )
            if res.status != 200:
                print(f"⚠️ 第 {page_num} 頁 HTTP 狀態碼異常: {res.status}")
                break

            page_records = json.loads(await res.text()).get("data", [])

        except Exception as err:
            print(f"⚠️ 讀取或解析第 {page_num} 頁資料失敗: {err}")
            break  # 已讀到的筆數不足 totalNum, 寫入 BigQuery 前會被擋下

        records.extend(page_records)
        print(f"  ✓ 第 {page_num}/{last_page} 頁 (+{len(page_records)} 筆, 累計 {len(records)} 筆)")
        await asyncio.sleep(0.5)

    return records, total_num


# ======================================================================
# main
# ======================================================================

async def main(cfg: Config) -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--ignore-certificate-errors"],
        )
        try:
            context = await browser.new_context(ignore_https_errors=True)
            page = await context.new_page()

            await goto_with_retry(page, SEARCH_URL)
            await page.wait_for_timeout(3000)

            target = await find_form_frame(page)
            await fill_keyword(target, cfg.keyword)
            await select_proptype(target, cfg.proptype)
            await select_scope_all(target)

            print("All conditions populated. Submitting search...")
            response = await submit_search(page, target)

            records, total_num = await fetch_all_records(context, target, response)

            # BigQuery client 為同步呼叫, 放到 thread 避免卡住 asyncio
            await asyncio.to_thread(
                generate_to_bigquery_table, records, cfg, total_num
            )
        finally:
            await browser.close()


def parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(
        description="司法院法拍屋查詢並寫入 BigQuery",
        epilog="BigQuery 參數未指定時, 依序使用環境變數 BQ_PROJECT / BQ_DATASET / BQ_TABLE。",
    )
    parser.add_argument(
        "keyword_pos", nargs="?", metavar="KEYWORD",
        help=f"查詢關鍵字 (預設: {DEFAULT_KEYWORD})",
    )
    parser.add_argument(
        "-k", "--keyword", dest="keyword_opt", metavar="KEYWORD",
        help="查詢關鍵字; 與位置參數擇一使用",
    )
    parser.add_argument(
        "-t", "--proptype", default=DEFAULT_PROPTYPE, metavar="CODE",
        help=f"拍賣標的代碼, 同時寫入 data_type (預設: {DEFAULT_PROPTYPE} 房屋+土地)",
    )
    parser.add_argument(
        "--project", default=DEFAULT_BQ_PROJECT, metavar="ID",
        help="BigQuery 專案 ID (預設: 環境變數 BQ_PROJECT, 未設定則用 ADC 的預設專案)",
    )
    parser.add_argument(
        "--dataset", default=DEFAULT_BQ_DATASET, metavar="NAME",
        help=f"BigQuery dataset (預設: {DEFAULT_BQ_DATASET})",
    )
    parser.add_argument(
        "--table", default=DEFAULT_BQ_TABLE, metavar="NAME",
        help=f"BigQuery table (預設: {DEFAULT_BQ_TABLE})",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只爬取並檢查資料, 不寫入 BigQuery (用來測試關鍵字與欄位)",
    )
    args = parser.parse_args(argv)

    if args.keyword_pos and args.keyword_opt and args.keyword_pos != args.keyword_opt:
        parser.error("位置參數與 -k/--keyword 同時指定了不同的關鍵字, 請擇一使用")

    keyword = (args.keyword_opt or args.keyword_pos or DEFAULT_KEYWORD).strip()
    if not keyword:
        parser.error("關鍵字不可為空白")

    proptype = args.proptype.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_]+", proptype):
        parser.error(f"拍賣標的代碼格式不正確: {args.proptype!r}")

    # 專案/資料集/資料表名稱會組進 SQL, 只允許安全字元
    for label, value, pattern in (
        ("--project", args.project, r"[\w\-]+"),
        ("--dataset", args.dataset, r"\w+"),
        ("--table", args.table, r"\w+"),
    ):
        if value is not None and not re.fullmatch(pattern, value):
            parser.error(f"{label} 含有不允許的字元: {value!r}")

    return Config(
        keyword=keyword, proptype=proptype, project=args.project,
        dataset=args.dataset, table=args.table, dry_run=args.dry_run,
    )


if __name__ == "__main__":
    cfg = parse_args()
    target = f"{cfg.project or '(ADC 預設專案)'}.{cfg.dataset}.{cfg.table}"
    print(
        f"查詢關鍵字: {cfg.keyword} | 拍賣標的: {cfg.proptype} | "
        + ("dry-run (不寫入)" if cfg.dry_run else f"寫入: {target}")
    )
    asyncio.run(main(cfg))


