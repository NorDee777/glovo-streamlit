import csv
import hashlib
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from pathlib import Path
from typing import Any
import json
import pandas as pd
import streamlit as st


# Высокая точность, чтобы промежуточные деления не сводились к 2 знакам.
getcontext().prec = 50


st.set_page_config(page_title="CSV — firmy", layout="wide")

st.markdown(
    """
    <style>
      .block-container {
        max-width: 100% !important;
        padding-top: 0.8rem;
        padding-bottom: 1rem;
        padding-left: 1.5rem;
        padding-right: 1.5rem;
      }
      section[data-testid="stSidebar"] {
        min-width: 320px !important;
        width: 320px !important;
      }
      textarea { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
    </style>
    """,
    unsafe_allow_html=True,
)


# ============================================================
# Настройки
# ============================================================
FIRM_ORDER = ["1_bank", "3_bank", "4_bank"]
GROUP_COL_IDX_DEFAULT = 18  # 19-я колонка, 1-indexed
COURIER_ID_COL = "Courier ID"
GENERATED_COLUMNS_TO_DROP = [
    "Commission",
    "Net_after_commission",
    "Net_to_pay",
    "Gross_to_pay",
]


# ============================================================
# Базовые helper-функции
# ============================================================
def sniff_delimiter(text: str) -> str:
    try:
        return csv.Sniffer().sniff(text[:5000], delimiters=[",", ";", "\t", "|"]).delimiter
    except Exception:
        return ","


def decode_csv_bytes(raw: bytes) -> tuple[str, str]:
    for enc in ("utf-8-sig", "utf-8", "cp1251", "windows-1250", "latin1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def make_unique_headers(values: list[Any]) -> list[str]:
    """Делает заголовки уникальными и убирает пустые имена колонок."""
    headers: list[str] = []
    seen: dict[str, int] = {}
    for i, v in enumerate(values, start=1):
        name = str(v).strip() if v is not None and str(v).strip().lower() != "nan" else f"col_{i}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        headers.append(name)
    return headers


def normalize_leading_empty_column(df: pd.DataFrame, summary: pd.Series | None = None) -> tuple[pd.DataFrame, pd.Series | None]:
    """
    В файлах Glovo первая колонка часто пустая. Для совпадения с фактурой
    её лучше убрать, чтобы col1 = Courier ID, col6 = Total Glovo after VAT,
    col14 = Total courier, col15 = Delivery fee.
    """
    if df.shape[1] == 0:
        return df, summary

    first_name = str(df.columns[0]).strip().lower()
    first_values_empty = df.iloc[:, 0].fillna("").astype(str).str.strip().eq("").mean() > 0.95
    if first_name.startswith("col_") and first_values_empty:
        df = df.iloc[:, 1:].copy()
        if summary is not None:
            summary = summary.iloc[1:].copy()
            summary.index = df.columns
    return df, summary


def read_csv_with_invoice_summary(raw_text: str, delimiter: str) -> tuple[pd.DataFrame, pd.Series | None, bool]:
    """
    Читает CSV Glovo в формате:
      строка 1 — итоги для фактуры,
      строка 2 — настоящие заголовки,
      дальше — курьеры.

    Если такой формат не найден, читает CSV обычным способом.
    Возвращает: dataframe, invoice_summary_row, used_glovo_layout.
    """
    raw_df = pd.read_csv(io.StringIO(raw_text), sep=delimiter, dtype=str, header=None)

    if raw_df.shape[0] >= 2:
        row0 = "|".join(raw_df.iloc[0].fillna("").astype(str).tolist()).lower()
        row1 = "|".join(raw_df.iloc[1].fillna("").astype(str).tolist()).lower()
        looks_like_glovo = ("vat number" in row0) and ("courier id" in row1 or "glover name" in row1)
        if looks_like_glovo:
            headers = make_unique_headers(raw_df.iloc[1].tolist())
            data = raw_df.iloc[2:].copy().reset_index(drop=True)
            data.columns = headers
            summary = raw_df.iloc[0].copy()
            summary.index = headers
            data, summary = normalize_leading_empty_column(data, summary)
            return data, summary, True

    data = pd.read_csv(io.StringIO(raw_text), sep=delimiter, dtype=str)
    data, _ = normalize_leading_empty_column(data, None)
    return data, None, False


def value_from_summary_or_sum(df: pd.DataFrame, idx: int, summary: pd.Series | None) -> Decimal:
    if summary is not None and idx < len(summary):
        return to_dec(summary.iloc[idx])
    return col_sum(df, idx)


def to_dec(x: Any) -> Decimal:
    if x is None:
        return Decimal("0")

    s = str(x).strip()
    if s == "" or s.lower() in ("nan", "none", "null"):
        return Decimal("0")

    s = s.replace("−", "-").replace("\u2212", "-")

    neg_parens = False
    if s.startswith("(") and s.endswith(")"):
        neg_parens = True
        s = s[1:-1].strip()

    s = s.replace("\u00a0", "").replace(" ", "")

    # Если есть и точка, и запятая, считаем, что последний знак — десятичный разделитель.
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    else:
        s = s.replace(",", ".")

    s = re.sub(r"[^0-9.\-]", "", s)

    if s in ("", "-", ".", "-."):
        return Decimal("0")

    if s.endswith("-") and s.count("-") == 1:
        s = "-" + s[:-1]

    try:
        d = Decimal(s)
        return -d if neg_parens else d
    except InvalidOperation:
        return Decimal("0")


def fmt_num(x: Decimal | float | int) -> str:
    """Формат для UI/Google: округление до 2 знаков, десятичная запятая, без пробелов и тысячных разделителей."""
    return decimal_to_plain_no_round(round_money(Decimal(str(x)))).replace(".", ",")


def round_money(d: Decimal, places: str = "0.01") -> Decimal:
    """Округление денежных сумм до 2 знаков."""
    return Decimal(d).quantize(Decimal(places), rounding=ROUND_HALF_UP)


def fmt_vat(x: Decimal | float | int) -> str:
    """VAT показываем округлённым до 2 знаков."""
    return fmt_num(x)


def fmt_for_sheet(x: Any) -> str:
    if isinstance(x, Decimal):
        return fmt_num(x)
    if isinstance(x, (float, int)):
        return fmt_num(x)
    return str(x)


def col_sum(df: pd.DataFrame, idx: int) -> Decimal:
    if df.empty:
        return Decimal("0")
    return sum((to_dec(v) for v in df.iloc[:, idx]), Decimal("0"))


def series_dec(df: pd.DataFrame, idx: int) -> pd.Series:
    if df.empty:
        return pd.Series(dtype=object)
    return df.iloc[:, idx].map(to_dec)


def ensure_min_cols(df: pd.DataFrame, n: int) -> pd.DataFrame:
    while df.shape[1] < n:
        df[f"col_{df.shape[1] + 1}"] = ""
    return df


def parse_okres_from_filename(filename: str, default_year: int | None = None) -> str:
    """
    Ищет период в имени файла:
    26_01-01_02, 26.01-01.02, 26_01-01_02_2026.
    Возвращает: 26.01-01.02.2026
    """
    if default_year is None:
        default_year = datetime.now().year

    name = Path(filename).stem if filename else ""
    m = re.search(
        r"(\d{1,2})[._](\d{1,2})\s*[-–]\s*(\d{1,2})[._](\d{1,2})(?:[._](\d{2,4}))?",
        name.replace("__", "_"),
    )
    if not m:
        return f"unknown_{default_year}"

    d1, m1, d2, m2, y = m.groups()
    year = int(y) if y else int(default_year)
    if year < 100:
        year += 2000

    return f"{int(d1):02d}.{int(m1):02d}-{int(d2):02d}.{int(m2):02d}.{year}"


def canonical_firm_label(value: str) -> str:
    s = str(value).strip().lower()
    for n in ("1", "3", "4"):
        if s == n or s == f"{n}_bank" or s.startswith(f"{n}_"):
            return f"{n}_bank"
    return str(value).strip()


def firm_mask(df: pd.DataFrame, group_col: str, firm: str) -> pd.Series:
    n = firm.split("_", 1)[0]
    s = df[group_col].fillna("").astype(str).str.strip().str.lower()
    return (s == firm.lower()) | (s == n) | (s.str.startswith(f"{n}_"))


# ============================================================
# Calc_21 — единственная добавочная колонка в выгрузке
# ============================================================
def drop_previous_generated_columns(df: pd.DataFrame) -> pd.DataFrame:
    to_drop = [c for c in GENERATED_COLUMNS_TO_DROP if c in df.columns]
    return df.drop(columns=to_drop) if to_drop else df


def decimal_to_plain_no_round(d: Decimal) -> str:
    """Строка Decimal без округления, без экспоненты и лишних нулей справа."""
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def compute_calc21(df: pd.DataFrame) -> pd.DataFrame:
    """
    Calc_21 = col14 - (col6 - col5)
    Колонки считаются по позиции, с 1.
    Результат пишется в 21-ю колонку с названием Calc_21 без округления.
    """
    if df.shape[1] < 14:
        raise ValueError(f"В файле только {df.shape[1]} колонок. Нужно минимум 14.")

    c5 = df.iloc[:, 4].map(to_dec)
    c6 = df.iloc[:, 5].map(to_dec)
    c14 = df.iloc[:, 13].map(to_dec)

    res = c14 - (c6 - c5)
    res_str = res.map(decimal_to_plain_no_round)

    if df.shape[1] < 21:
        df = ensure_min_cols(df, 20)
        df.insert(20, "Calc_21", res_str)
    else:
        df.iloc[:, 20] = res_str
        cols = list(df.columns)
        cols[20] = "Calc_21"
        df.columns = cols

    return df


def make_download_csv(df: pd.DataFrame, delimiter: str, excel_bom: bool) -> bytes:
    buf = io.StringIO()
    df.to_csv(buf, index=False, sep=delimiter)
    text = buf.getvalue()
    return text.encode("utf-8-sig") if excel_bom else text.encode("utf-8")


# ============================================================
# Расчёты по фирмам
# ============================================================
def count_couriers(df: pd.DataFrame) -> int:
    if df.empty:
        return 0
    if COURIER_ID_COL in df.columns:
        return int(df[COURIER_ID_COL].fillna("").astype(str).str.strip().replace("", pd.NA).dropna().nunique())
    return int(len(df))


def calc_firm_block(
    df: pd.DataFrame,
    doplata_per_courier: Decimal,
    zus_net_multiplier: Decimal,
    summary: pd.Series | None = None,
    include_commission: bool = True,
) -> dict[str, Any]:
    """
    Формулы после удаления первой пустой колонки:
    - baza Wartość faktury brutto = col6 - col15 = Total Glovo after VAT - Delivery fee
    - Dopłata ZUS partneru brutto = col8 - col14 = Total 3PL - Total courier
    - Dopłata ZUS partneru netto = (col8 - col14) * mnożnik netto ZUS, domyślnie 0,77
    - Wartość faktury brutto = (col6 - col15) + Dopłata ZUS partneru netto
    - Opłaty za dostawę = col15 = Delivery fee
    - Płatność za materiały = col9 = Material Fee
    - Opłata za platformę = col10 = Platform Fee
    - Skomp. należności = col7 = Cash Adjustments
    - Pozostałe zmiany = col13 = Other adjustments
    - Napiwki = col12 = Tips
    - Kwota do zapłaty = suma pozycji z faktury

    Dla firm дополнительно:
    - prowizja pełna = abs(col10) + dopłata 1,08 zł/kurier = 6 zł/kurier
      (w tabeli pokazujemy ją ze znakiem minus, informacyjnie)
    - do Przelew odejmujemy tylko dopłatę 1,08 zł/kurier, bo col10/platforma
      jest już odjęta w Kwota do zapłaty
    - Przelew = Kwota do zapłaty - dopłata 1,08 zł/kurier - abs(col13)
    """
    c6 = value_from_summary_or_sum(df, 5, summary)
    c15_delivery = value_from_summary_or_sum(df, 14, summary)
    c8_total_3pl = value_from_summary_or_sum(df, 7, summary)
    c14_total_courier = value_from_summary_or_sum(df, 13, summary)
    c9_material = value_from_summary_or_sum(df, 8, summary)
    c10_platform = value_from_summary_or_sum(df, 9, summary)
    c7_skomp = value_from_summary_or_sum(df, 6, summary)
    c13_other = value_from_summary_or_sum(df, 12, summary)
    c12_tips = value_from_summary_or_sum(df, 11, summary)

    faktura_base = c6 - c15_delivery
    zus_brutto = c8_total_3pl - c14_total_courier
    zus_netto = zus_brutto * zus_net_multiplier

    faktura = faktura_base + zus_netto
    dostawa = c15_delivery
    materialy = c9_material
    platforma = c10_platform
    skomp = c7_skomp
    pozostale = c13_other
    napiwki = c12_tips
    kwota_do_zaplaty = faktura + dostawa + materialy + platforma + skomp + pozostale + napiwki

    values: dict[str, Decimal] = {
        "Wartość faktury brutto (col6-col15+ZUS netto)": faktura,
        "Opłaty za dostawe (col15)": dostawa,
        "Płatność za materiały (col9)": materialy,
        "Opłata za platformę (col10)": platforma,
        "Skomp. należności... (col7)": skomp,
        "Pozostałe zmiany (col13)": pozostale,
        "Napiwki (col12)": napiwki,
        "Kwota do zapłaty": kwota_do_zaplaty,
    }

    couriers = count_couriers(df)
    doplata = Decimal(couriers) * doplata_per_courier
    prowizja_pelna = abs(platforma) + doplata

    # Kwota do zapłaty już zawiera Opłatę za platformę (col10), zwykle ujemną.
    # Dlatego w Przelew NIE odejmujemy całej prowizji pełnej, bo abs(col10) zostałby
    # odjęty drugi raz. Odejmujemy tylko dopłatę do 6 zł/kurier, czyli różnicę:
    # prowizja_pelna - abs(col10) = dopłata 1,08 zł/kurier.
    # Col13 w raporcie najczęściej jest ujemny, więc odejmujemy abs(col13).
    col13_transfer_abs = abs(pozostale)
    prowizja_do_odjecia = doplata
    przelew = kwota_do_zaplaty - prowizja_do_odjecia

    if include_commission:
        values["prowizja pełna (-abs(col10)-dopłata 1,08 zł/kurier)"] = -prowizja_pelna
        values["Przelew (Kwota do zapłaty-dopłata 1,08 zł/kurier)"] = przelew

    return {
        "rows": int(len(df)),
        "couriers": int(couriers),
        "faktura_base_col6_col15": faktura_base,
        "zus_brutto": zus_brutto,
        "zus_netto": zus_netto,
        "col9_materialy": c9_material,
        "col13_other": c13_other,
        "col13_for_transfer": col13_transfer_abs,
        "prowizja": prowizja_pelna,
        "prowizja_do_odjecia": prowizja_do_odjecia,
        "kwota_do_zaplaty": kwota_do_zaplaty,
        "przelew": przelew,
        "values": values,
    }


def firm_block_to_df(block: dict[str, Any]) -> pd.DataFrame:
    rows = []
    for name, value in block["values"].items():
        detail = ""
        if name.startswith("Wartość faktury brutto"):
            detail = (
                f"col6-col15={fmt_num(block['faktura_base_col6_col15'])};"
                f"ZUS brutto={fmt_num(block['zus_brutto'])};"
                f"ZUS netto={fmt_num(block['zus_netto'])}"
            )
        if name.startswith("Płatność za materiały"):
            detail = f"col9={fmt_num(block['col9_materialy'])}"
        if name.startswith("Pozostałe zmiany"):
            detail = f"col13={fmt_num(block['col13_other'])}"
        if name.startswith("prowizja pełna"):
            detail = f"abs(col10)={fmt_num(abs(block['values']['Opłata za platformę (col10)']))};dopłata={fmt_num(block['prowizja_do_odjecia'])}"
        if name.startswith("Przelew"):
            detail = f"dopłata={fmt_num(block['prowizja_do_odjecia'])}"
        rows.append({"Pozycja": name, "Suma": fmt_num(value), "Szczegóły": detail})
    return pd.DataFrame(rows)


def compute_vat_by_firms(df: pd.DataFrame, group_col: str, vat_mult: Decimal) -> dict[str, dict[str, Decimal]]:
    """
    VAT po firmach — старая формула из первого скрипта:
      gross_brutto_15 = SUM(col15) по фирме
      net_no_vat      = gross_brutto_15 / 1.23
      vat_amount      = gross_brutto_15 - net_no_vat

    В текущем рапорте после нормализации col15 = Delivery fee.
    Суммы округляются только при выводе в UI/Google, внутри хранится Decimal без округления.
    """
    if vat_mult == 0:
        vat_mult = Decimal("1.23")

    result: dict[str, dict[str, Decimal]] = {}
    for firm in FIRM_ORDER:
        part = df[firm_mask(df, group_col, firm)].copy()
        gross_brutto_15 = col_sum(part, 14)  # col15, 1-indexed
        net_no_vat = gross_brutto_15 / vat_mult
        vat_amount = gross_brutto_15 - net_no_vat
        result[firm] = {
            "gross_brutto_15": gross_brutto_15,
            "net_no_vat": net_no_vat,
            "vat_amount": vat_amount,
        }
    return result


def compute_zus_stats(df: pd.DataFrame, zus_net_multiplier: Decimal) -> dict[str, Decimal]:
    col8 = series_dec(df, 7)
    col14 = series_dec(df, 13)
    col6 = series_dec(df, 5)
    col5 = series_dec(df, 4)
    col7 = series_dec(df, 6)

    if df.empty:
        return {
            "Dopłata ZUS partneru brutto (col8-col14)": Decimal("0"),
            "Dopłata ZUS partneru netto ((col8-col14)*mnożnik)": Decimal("0"),
            "VAT (col6-col5)": Decimal("0"),
            "ZUS do 26 ((col7-VAT)*0,1925)": Decimal("0"),
            "ZUS po 26 ((col7-VAT)*0,2775)": Decimal("0"),
        }

    zus_brutto_col = col8 - col14
    vat_col = col6 - col5
    zus_base = col7 - vat_col

    zus_brutto = sum(zus_brutto_col, Decimal("0"))
    zus_netto = zus_brutto * zus_net_multiplier

    return {
        "Dopłata ZUS partneru brutto (col8-col14)": zus_brutto,
        "Dopłata ZUS partneru netto ((col8-col14)*mnożnik)": zus_netto,
        "VAT (col6-col5)": sum(vat_col, Decimal("0")),
        "ZUS do 26 ((col7-VAT)*0,1925)": sum((x * Decimal("0.1925") for x in zus_base), Decimal("0")),
        "ZUS po 26 ((col7-VAT)*0,2775)": sum((x * Decimal("0.2775") for x in zus_base), Decimal("0")),
    }

# ============================================================
# ZUS по каждому курьеру
# ============================================================
ZUS_RATE_PO_26 = Decimal("0.4501563411")
ZUS_RATE_DO_26 = Decimal("0.3653601145")

ZUS_FULL_RATE_PO_26 = Decimal("0.5275")
ZUS_FULL_RATE_DO_26 = Decimal("0.4425")


def fmt_pct(x: Decimal) -> str:
    return fmt_num(x * Decimal("100")) + "%"


def pick_col_name(df: pd.DataFrame, names: list[str]) -> str | None:
    lowered = {str(c).strip().lower(): c for c in df.columns}
    for name in names:
        key = name.strip().lower()
        if key in lowered:
            return lowered[key]
    return None


def compute_courier_zus_table(df: pd.DataFrame, group_col: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Выводит ZUS по каждому курьеру.

    Формулы по строке:
    VAT = col6 - col5
    Cash = abs(col7), потому что в твоей таблице минусы убраны для удобства
    Suma ogólna = Cash + VAT - Total courier(col14)

    ZUS pracodawcy = Total 3PL(col8) - Total courier(col14)
    ZUS pełny dopłacony = Total courier(col14) - VAT

    ZUS faktyczny po 26 = Suma ogólna * 45,12%
    ZUS faktyczny do 26 = Suma ogólna * 36,61%

    ZUS zostaje po 26 = ZUS pełny dopłacony - ZUS faktyczny po 26
    ZUS zostaje do 26 = ZUS pełny dopłacony - ZUS faktyczny do 26
    """
    id_col = pick_col_name(df, ["Courier ID", "Courier id", "courier_id"])
    name_col = pick_col_name(df, ["Glover Name", "Courier Name", "Name"])

    raw_rows: list[dict[str, Any]] = []

    for _, r in df.iterrows():
        col5_total_glovo = to_dec(r.iloc[4])      # col5 — Total Glovo
        col6_after_vat = to_dec(r.iloc[5])        # col6 — Total Glovo after VAT
        col7_cash = to_dec(r.iloc[6])             # col7 — Cash Adjustments / cash
        col8_total_3pl = to_dec(r.iloc[7])        # col8 — Total 3PL
        col14_total_courier = to_dec(r.iloc[13])  # col14 — Total courier

        vat = col6_after_vat - col5_total_glovo
        cash_abs = abs(col7_cash)

        netto_total_courier = col14_total_courier - vat
        suma_ogolna = cash_abs + netto_total_courier

        zus_pracodawcy = col8_total_3pl - col14_total_courier

        if round_money(zus_pracodawcy) == Decimal("0.00"):
            continue

        # Полный ZUS, который нам прислали / рассчитали от суммы
        zus_pelny_po_26 = suma_ogolna * ZUS_FULL_RATE_PO_26
        zus_pelny_do_26 = suma_ogolna * ZUS_FULL_RATE_DO_26

        # Фактический ZUS
        zus_faktyczny_po_26 = suma_ogolna * ZUS_RATE_PO_26
        zus_faktyczny_do_26 = suma_ogolna * ZUS_RATE_DO_26

        # То, что остаётся у нас
        zus_zostaje_po_26 = zus_pelny_po_26 - zus_faktyczny_po_26
        zus_zostaje_do_26 = zus_pelny_do_26 - zus_faktyczny_do_26


        raw_rows.append(
            {
                "Courier ID": str(r[id_col]).strip() if id_col else "",
                "Glover Name": str(r[name_col]).strip() if name_col else "",
                "Firma": str(r[group_col]).strip() if group_col in df.columns else "",
                "Cash abs col7": cash_abs,
                "VAT col6-col5": vat,
                "Total courier col14": col14_total_courier,
                "Netto total courier-VAT": netto_total_courier,
                "Suma ogólna cash+netto": suma_ogolna,
                "ZUS faktyczny po 26": zus_faktyczny_po_26,
                "ZUS faktyczny do 26": zus_faktyczny_do_26,
                "ZUS pełny po 26": zus_pelny_po_26,
                "ZUS pełny do 26": zus_pelny_do_26,
                "Dopłata ZUS pracodawcy total3PL-total courier": zus_pracodawcy,
                "ZUS zostaje po 26": zus_zostaje_po_26,
                "ZUS zostaje do 26": zus_zostaje_do_26,
                "% zostaje po 26 od sumy": (zus_zostaje_po_26 / suma_ogolna) if suma_ogolna != 0 else Decimal("0"),
                "% zostaje do 26 od sumy": (zus_zostaje_do_26 / suma_ogolna) if suma_ogolna != 0 else Decimal("0"),
            }
        )

    raw_df = pd.DataFrame(raw_rows)

    money_cols = [
        "Cash abs col7",
        "VAT col6-col5",
        "Total courier col14",
        "Netto total courier-VAT",
        "Suma ogólna cash+netto",
        "ZUS faktyczny po 26",
        "ZUS faktyczny do 26",
        "ZUS pełny po 26",
        "ZUS pełny do 26",
        "Dopłata ZUS pracodawcy total3PL-total courier",
        "ZUS zostaje po 26",
        "ZUS zostaje do 26",
    ]

    totals: dict[str, Any] = {
        "Courier ID": "SUMA",
        "Glover Name": "",
        "Firma": "",
    }

    for c in money_cols:
        totals[c] = sum(raw_df[c], Decimal("0")) if not raw_df.empty else Decimal("0")

    suma_total = totals["Suma ogólna cash+netto"]
    totals["% zostaje po 26 od sumy"] = (
        totals["ZUS zostaje po 26"] / suma_total if suma_total != 0 else Decimal("0")
    )
    totals["% zostaje do 26 od sumy"] = (
        totals["ZUS zostaje do 26"] / suma_total if suma_total != 0 else Decimal("0")
    )

    raw_with_total = pd.concat([raw_df, pd.DataFrame([totals])], ignore_index=True)

    show_df = raw_with_total.copy()

    for c in money_cols:
        show_df[c] = show_df[c].map(fmt_num)

    show_df["% zostaje po 26 od sumy"] = raw_with_total["% zostaje po 26 od sumy"].map(fmt_pct)
    show_df["% zostaje do 26 od sumy"] = raw_with_total["% zostaje do 26 от sumy"].map(fmt_pct) if False else raw_with_total["% zostaje do 26 od sumy"].map(fmt_pct)

    summary_df = pd.DataFrame(
        [
            {
                "Pozycja": "Suma ogólna cash+netto",
                "Suma": fmt_num(totals["Suma ogólna cash+netto"]),
            },
            {
                "Pozycja": "ZUS faktyczny po 26",
                "Suma": fmt_num(totals["ZUS faktyczny po 26"]),
            },
            {
                "Pozycja": "ZUS faktyczny do 26",
                "Suma": fmt_num(totals["ZUS faktyczny do 26"]),
            },
            {
                "Pozycja": "ZUS pełny po 26",
                "Suma": fmt_num(totals["ZUS pełny po 26"]),
            },
            {
                "Pozycja": "ZUS pełny do 26",
                "Suma": fmt_num(totals["ZUS pełny do 26"]),
            },
            {
                "Pozycja": "Dopłata ZUS pracodawcy total3PL-total courier",
                "Suma": fmt_num(totals["Dopłata ZUS pracodawcy total3PL-total courier"]),
            },
            {
                "Pozycja": "ZUS zostaje po 26",
                "Suma": fmt_num(totals["ZUS zostaje po 26"]),
            },
            {
                "Pozycja": "ZUS zostaje do 26",
                "Suma": fmt_num(totals["ZUS zostaje do 26"]),
            },
            {
                "Pozycja": "% zostaje po 26 od sumy",
                "Suma": fmt_pct(totals["% zostaje po 26 od sumy"]),
            },
            {
                "Pozycja": "% zostaje do 26 od sumy",
                "Suma": fmt_pct(totals["% zostaje do 26 od sumy"]),
            },
        ]
    )

    return show_df, summary_df

def compute_report(
    df: pd.DataFrame,
    filename: str,
    doplata_per_courier: Decimal,
    zus_net_multiplier: Decimal,
    vat_mult: Decimal,
    group_col_idx: int,
) -> dict[str, Any]:
    if df.shape[1] <= group_col_idx:
        raise ValueError(f"В файле только {df.shape[1]} колонок. Для разбивки нужна колонка {group_col_idx + 1}.")
    if df.shape[1] < 15:
        raise ValueError("Для VAT-таблицы нужна минимум 15-я колонка.")

    group_col = df.columns[group_col_idx]
    okres = parse_okres_from_filename(filename)

    all_block = calc_firm_block(df, doplata_per_courier=doplata_per_courier, zus_net_multiplier=zus_net_multiplier, summary=None, include_commission=False)
    vat_by_firm = compute_vat_by_firms(df, group_col, vat_mult=vat_mult)
    zus_stats = compute_zus_stats(df, zus_net_multiplier=zus_net_multiplier)

    firm_blocks = {}
    for firm in FIRM_ORDER:
        part = df[firm_mask(df, group_col, firm)].copy()
        firm_blocks[firm] = calc_firm_block(part, doplata_per_courier=doplata_per_courier, zus_net_multiplier=zus_net_multiplier, summary=None, include_commission=True)

    return {
        "okres": okres,
        "group_col": group_col,
        "all_block": all_block,
        "firm_blocks": firm_blocks,
        "vat_by_firm": vat_by_firm,
        "zus_stats": zus_stats,
    }


# ============================================================
# Google Sheets / локальный журнал
# ============================================================
def log_header() -> list[str]:
    base = ["generated_at", "source_file", "okres"]
    firm_cols: list[str] = []
    for firm in FIRM_ORDER:
        f = firm.replace("_bank", "")
        firm_cols.extend(
            [
                f"firm_{f}_rows",
                f"firm_{f}_couriers",
                f"firm_{f}_wartosc_faktury_brutto",
                f"firm_{f}_zus_brutto",
                f"firm_{f}_zus_netto",
                f"firm_{f}_dostawa",
                f"firm_{f}_materialy_col9",
                f"firm_{f}_platforma_col10",
                f"firm_{f}_skomp_col7",
                f"firm_{f}_pozostale_col13",
                f"firm_{f}_napiwki_col12",
                f"firm_{f}_kwota_do_zaplaty",
                f"firm_{f}_prowizja_pelna",
                f"firm_{f}_przelew",
                f"firm_{f}_vat_amount",
            ]
        )
    tail = [
        "total_przelew",
        "total_vat_amount",
        "total_zus_brutto",
        "total_zus_netto",
        "zus_doplata_partneru",
        "vat_col6_minus_col5",
        "zus_do_26",
        "zus_po_26",
    ]
    return base + firm_cols + tail


def build_log_row(report: dict[str, Any], filename: str) -> dict[str, Any]:
    row: dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_file": filename,
        "okres": report["okres"],
    }

    total_przelew = Decimal("0")
    total_vat = Decimal("0")
    total_zus_brutto = Decimal("0")
    total_zus_netto = Decimal("0")

    for firm in FIRM_ORDER:
        f = firm.replace("_bank", "")
        block = report["firm_blocks"][firm]
        vals = block["values"]
        vat_amount = report["vat_by_firm"][firm]["vat_amount"]

        row[f"firm_{f}_rows"] = block["rows"]
        row[f"firm_{f}_couriers"] = block["couriers"]
        row[f"firm_{f}_wartosc_faktury_brutto"] = vals["Wartość faktury brutto (col6-col15+ZUS netto)"]
        row[f"firm_{f}_zus_brutto"] = block["zus_brutto"]
        row[f"firm_{f}_zus_netto"] = block["zus_netto"]
        row[f"firm_{f}_dostawa"] = vals["Opłaty za dostawe (col15)"]
        row[f"firm_{f}_materialy_col9"] = vals["Płatność za materiały (col9)"]
        row[f"firm_{f}_platforma_col10"] = vals["Opłata za platformę (col10)"]
        row[f"firm_{f}_skomp_col7"] = vals["Skomp. należności... (col7)"]
        row[f"firm_{f}_pozostale_col13"] = vals["Pozostałe zmiany (col13)"]
        row[f"firm_{f}_napiwki_col12"] = vals["Napiwki (col12)"]
        row[f"firm_{f}_kwota_do_zaplaty"] = vals["Kwota do zapłaty"]
        row[f"firm_{f}_prowizja_pelna"] = vals["prowizja pełna (-abs(col10)-dopłata 1,08 zł/kurier)"]
        row[f"firm_{f}_przelew"] = vals["Przelew (Kwota do zapłaty-dopłata 1,08 zł/kurier)"]
        row[f"firm_{f}_vat_amount"] = vat_amount

        total_przelew += vals["Przelew (Kwota do zapłaty-dopłata 1,08 zł/kurier)"]
        total_vat += vat_amount
        total_zus_brutto += block["zus_brutto"]
        total_zus_netto += block["zus_netto"]

    zus = report["zus_stats"]
    row["total_przelew"] = total_przelew
    row["total_vat_amount"] = total_vat
    row["total_zus_brutto"] = total_zus_brutto
    row["total_zus_netto"] = total_zus_netto
    row["zus_doplata_partneru"] = zus["Dopłata ZUS partneru brutto (col8-col14)"]
    row["vat_col6_minus_col5"] = zus["VAT (col6-col5)"]
    row["zus_do_26"] = zus["ZUS do 26 ((col7-VAT)*0,1925)"]
    row["zus_po_26"] = zus["ZUS po 26 ((col7-VAT)*0,2775)"]

    return row


def storage_root() -> Path:
    root = Path.cwd() / "saved_reports"
    root.mkdir(parents=True, exist_ok=True)
    return root


def append_local_log(row: dict[str, Any], header: list[str]) -> Path:
    path = storage_root() / "firms_google_log.csv"
    exists = path.exists()
    with path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        if not exists:
            writer.writerow(header)
        writer.writerow([fmt_for_sheet(row.get(h, "")) for h in header])
    return path


def secret_get(name: str, default: Any = None) -> Any:
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


def to_plain_dict(obj: Any) -> Any:
    if hasattr(obj, "items"):
        return {k: to_plain_dict(v) for k, v in obj.items()}
    return obj

COMPANY_COLUMNS = [
    ("1_bank", "Global_Solutions"),
    ("3_bank", "Development_Partners"),
    ("4_bank", "Group_Services"),
]


def get_value_from_block(block: dict[str, Any], key_start: str) -> Decimal:
    for k, v in block["values"].items():
        if k.startswith(key_start):
            return v
    return Decimal("0")


def get_przelew_from_block(block: dict[str, Any]) -> Decimal:
    # новый правильный ключ
    key_new = "Przelew (Kwota do zapłaty-dopłata 1,08 zł/kurier)"
    if key_new in block["values"]:
        return block["values"][key_new]

    # старый ключ, если ещё не заменил
    key_old = "Przelew (Kwota do zapłaty-dopłata 1,08 zł/kurier-abs(col13))"
    if key_old in block["values"]:
        return block["values"][key_old]

    return block.get("przelew", Decimal("0"))


def build_pdf_sheet_table(report: dict[str, Any]) -> list[list[str]]:
    okres = report["okres"]

    table = [
        [f"okres {okres}", "Global_Solutions", "Development_Partners", "Group_Services"],
        ["1. Wartość faktury brutto"],
        ["2. Opłaty za dostawę pobrane od użytkowników"],
        [f"3. Pozostale zmiany i material za okres {okres}"],
        [f"4. Opłata za nadanie suportu za okres {okres}"],
        ["5. Skomp. należności z tyt. pobranych opłat za zamówienia"],
        ["6. Napiwki"],
        ["Przelew"],
        [""],
        ["VAT"],
        ["ZUS brutto"],
        ["ZUS netto"],
        ["Liczba kurierów"],
    ]

    for firm, _company_name in COMPANY_COLUMNS:
        block = report["firm_blocks"][firm]
        vals = block["values"]

        wartosc = vals["Wartość faktury brutto (col6-col15+ZUS netto)"]
        dostawa = vals["Opłaty za dostawe (col15)"]

        material = vals["Płatność za materiały (col9)"]
        pozostale = vals["Pozostałe zmiany (col13)"]
        material_plus_pozostale = material + pozostale

        prowizja_pelna = vals["prowizja pełna (-abs(col10)-dopłata 1,08 zł/kurier)"]
        skomp = vals["Skomp. należności... (col7)"]
        napiwki = vals["Napiwki (col12)"]
        przelew = get_przelew_from_block(block)

        vat_amount = report["vat_by_firm"][firm]["vat_amount"]
        zus_brutto = block["zus_brutto"]
        zus_netto = block["zus_netto"]
        couriers = block["couriers"]

        column_values = [
            fmt_for_sheet(wartosc),
            fmt_for_sheet(dostawa),
            fmt_for_sheet(material_plus_pozostale),
            fmt_for_sheet(prowizja_pelna),
            fmt_for_sheet(skomp),
            fmt_for_sheet(napiwki),
            fmt_for_sheet(przelew),
            "",
            fmt_for_sheet(vat_amount),
            fmt_for_sheet(zus_brutto),
            fmt_for_sheet(zus_netto),
            str(couriers),
        ]

        for i, value in enumerate(column_values, start=1):
            table[i].append(value)

    return table
def append_google_sheet_table(table: list[list[str]]) -> tuple[bool, str]:
    sheet_id = secret_get("google_sheet_id", "1M5Tl_HY6Y2-ZBth9QPL1uuKPzBqAYER_NGtmxHmthdw")
    worksheet_name = secret_get("google_worksheet_name", "ВЫВОД")
    sheet_title = secret_get("google_sheet_title", "Firms report Log")
    share_email = secret_get("google_share_email", "")
    service_account = secret_get("gspread_service_account", None)

    if not service_account:
        cred_path = Path(__file__).with_name("credentials.json")
        if cred_path.exists():
            import json
            service_account = json.loads(cred_path.read_text(encoding="utf-8"))

    if not service_account:
        return False, "Google Sheets не настроен: нет st.secrets и нет credentials.json."

    try:
        import gspread
    except Exception:
        return False, "Пакет gspread не установлен. Выполни: py -m pip install gspread"

    try:
        gc = gspread.service_account_from_dict(to_plain_dict(service_account))

        if sheet_id:
            sh = gc.open_by_key(str(sheet_id))
        else:
            sh = gc.create(str(sheet_title))
            if share_email:
                sh.share(str(share_email), perm_type="user", role="writer")

        try:
            ws = sh.worksheet(str(worksheet_name))
        except Exception:
            ws = sh.add_worksheet(title=str(worksheet_name), rows=1000, cols=20)

        ws.clear()
        ws.update("A1", table, value_input_option="USER_ENTERED")

        return True, f"Записано в Google Sheets в формате PDF-таблицы: лист '{worksheet_name}'."
    except Exception as e:
        return False, f"Не удалось записать в Google Sheets: {e}"


def make_sheet_line(row: dict[str, Any], header: list[str]) -> str:
    # Tab-separated: удобно вставлять сразу одной строкой в Google Sheets.
    # Числа — с десятичной запятой и без пробелов.
    return "\t".join(fmt_for_sheet(row.get(h, "")) for h in header)


def detect_group_col_idx(df: pd.DataFrame, fallback: int = GROUP_COL_IDX_DEFAULT) -> int:
    """Автоматически находит колонку фирмы: сначала Bank, затем значения 1_bank/3_bank/4_bank."""
    for name in ("Bank", "bank"):
        for i, col in enumerate(df.columns):
            if str(col).strip().lower() == name.lower():
                return i

    best_idx = fallback if fallback < df.shape[1] else max(0, df.shape[1] - 1)
    best_score = -1
    for i, col in enumerate(df.columns):
        s = df.iloc[:, i].fillna("").astype(str).str.strip().str.lower()
        score = int(s.isin(["1_bank", "3_bank", "4_bank", "1", "3", "4"]).sum())
        score += int(s.str.match(r"^[134]_", na=False).sum())
        if score > best_score:
            best_score = score
            best_idx = i
    return best_idx


# ============================================================
# UI — одна страница
# ============================================================
st.title("CSV — Calc_21 и разбивка по фирмам")

with st.sidebar:
    st.subheader("Параметры")
    doplata_input = st.number_input("Dopłata do prowizji, zł/kurier", min_value=0.0, value=1.08, step=0.01)
    zus_net_multiplier_text = st.text_input("Mnożnik netto dla ZUS (col8-col14)", value="0.77")
    excel_bom = st.checkbox("CSV UTF-8 BOM для Excel", value=True)
    vat_mult_input = st.number_input("VAT dzielnik dla tabeli po firmach (col15 / VAT)", min_value=1.0, value=1.23, step=0.01)
    append_to_gs = st.checkbox("Писать строку в Google Sheets, если настроен st.secrets", value=True)

st.header("Блок 1 — загрузка CSV и файл с Calc_21")

uploaded = st.file_uploader("Загрузите CSV", type=["csv"])

if uploaded is None:
    st.info("После загрузки CSV расчёт выполнится автоматически. Превью таблицы не выводится.")
    st.stop()

raw_bytes = uploaded.getvalue()
file_hash = hashlib.sha256(raw_bytes).hexdigest()
raw_text, encoding_used = decode_csv_bytes(raw_bytes)
delimiter = sniff_delimiter(raw_text)

try:
    df_in, invoice_summary, used_glovo_layout = read_csv_with_invoice_summary(raw_text, delimiter)
except Exception as e:
    st.error(f"Не удалось прочитать CSV: {e}")
    st.stop()

try:
    df_source = drop_previous_generated_columns(df_in.copy())
    out_df = compute_calc21(df_source.copy())
except Exception as e:
    st.error(f"Ошибка Calc_21: {e}")
    st.stop()

base_name = Path(uploaded.name).stem
out_bytes = make_download_csv(out_df, delimiter=delimiter, excel_bom=excel_bom)

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Строк", str(len(out_df)))
c2.metric("Колонок в выгрузке", str(out_df.shape[1]))
c3.metric("Encoding", encoding_used)
c4.metric("Delimiter", repr(delimiter))
c5.metric("Faktura row", "yes" if invoice_summary is not None else "no")

st.download_button(
    "Скачать CSV с Calc_21",
    data=out_bytes,
    file_name=f"{base_name}_calc21.csv",
    mime="text/csv",
)

st.caption("В выгрузку добавляется/обновляется только Calc_21 без округления. Все суммы считаются по строкам рапорта, первая итоговая строка Glovo не берётся за основу. Wartość faktury brutto = col6-col15+ZUS netto, где ZUS netto=(col8-col14)*mnożnik. VAT po firmach считается по старой формуле: SUM(col15), Netto=SUM(col15)/1.23, VAT=SUM(col15)-Netto. В Statystyka ZUS отдельная строка VAT остаётся по формуле col6-col5.")

st.divider()
st.header("Блок 2 — разбивка по фирмам")

doplata_per_courier = Decimal(str(doplata_input))
zus_net_multiplier = to_dec(zus_net_multiplier_text)
if zus_net_multiplier == 0:
    zus_net_multiplier = Decimal("0.77")
vat_mult = Decimal(str(vat_mult_input))
if vat_mult == 0:
    vat_mult = Decimal("1.23")
detected_group_idx = detect_group_col_idx(out_df)
group_options = [f"{i + 1}: {col}" for i, col in enumerate(out_df.columns)]
selected_group = st.selectbox(
    "Колонка фирмы / bank",
    options=group_options,
    index=detected_group_idx,
    help="По умолчанию приложение само ищет колонку Bank. Это исправляет нули в 1_bank/3_bank/4_bank.",
)
group_col_idx = int(selected_group.split(":", 1)[0]) - 1

try:
    report = compute_report(
        out_df,
        filename=uploaded.name,
        doplata_per_courier=doplata_per_courier,
        zus_net_multiplier=zus_net_multiplier,
        vat_mult=vat_mult,
        group_col_idx=group_col_idx,
    )
except Exception as e:
    st.error(f"Ошибка разбивки: {e}")
    st.stop()

st.caption(f"Okres из имени файла: **{report['okres']}**. Колонка фирмы: **{report['group_col']}**. Порядок фирм во втором блоке: **1_bank, 3_bank, 4_bank**.")

# Блок 1 старой разбивки — все строки
st.subheader("Blok 1 — Suma wszystkich wierszy")
st.dataframe(firm_block_to_df(report["all_block"]), use_container_width=True, hide_index=True)

# VAT из старого кода: gross_brutto_15=SUM(col15), netto=gross/1.23, VAT=gross-netto.
st.subheader("VAT po firmach — z kolumny 15: VAT = SUM(col15) - SUM(col15)/1.23")
st.caption("Ta tabela NIE używa col6-col5. Dla każdej firmy bierze sumę z 15 kolumny, dzieli ją przez 1.23 i pokazuje różnicę jako VAT.")
vat_rows = []
for firm in FIRM_ORDER:
    v = report["vat_by_firm"][firm]
    vat_rows.append(
        {
            "Firma": firm,
            "gross_brutto_15 = SUM(col15)": fmt_num(v["gross_brutto_15"]),
            "net_no_vat = gross_brutto_15 / 1.23": fmt_vat(v["net_no_vat"]),
            "vat_amount": fmt_vat(v["vat_amount"]),
        }
    )
st.dataframe(pd.DataFrame(vat_rows), use_container_width=True, hide_index=True)

# Блок 2 старой разбивки — только 1,3,4, строго в этом порядке
st.subheader("Blok 2 — Podział wg firm 1,3,4")
for firm in FIRM_ORDER:
    block = report["firm_blocks"][firm]
    st.markdown(f"**{firm}** — строк: {block['rows']}, курьеров: {block['couriers']}")
    st.dataframe(firm_block_to_df(block), use_container_width=True, hide_index=True)

# Проверка по Kwota do zapłaty
sum_firms_kwota = sum((report["firm_blocks"][f]["values"]["Kwota do zapłaty"] for f in FIRM_ORDER), Decimal("0"))
all_kwota = report["all_block"]["values"]["Kwota do zapłaty"]
check_df = pd.DataFrame(
    [
        {"Metric": "Kwota do zapłaty — faktura/wszystkie", "Value": fmt_num(all_kwota)},
        {"Metric": "Kwota do zapłaty — 1+3+4", "Value": fmt_num(sum_firms_kwota)},
        {"Metric": "Różnica", "Value": fmt_num(sum_firms_kwota - all_kwota)},
    ]
)
st.subheader("Проверка Kwota do zapłaty")
st.dataframe(check_df, use_container_width=True, hide_index=True)

# ZUS
st.subheader("Statystyka ZUS")
zus_df = pd.DataFrame(
    [
        {"Pozycja": k, "Suma": fmt_vat(v) if k.startswith("VAT") else fmt_num(v)}
        for k, v in report["zus_stats"].items()
    ]
)
st.dataframe(zus_df, use_container_width=True, hide_index=True)

# ZUS по каждому курьеру
st.subheader("ZUS по каждому курьеру")

courier_zus_df, courier_zus_summary_df = compute_courier_zus_table(
    out_df,
    group_col=report["group_col"],
)

st.caption(
    "Формулы: Netto = Total courier(col14) - VAT(col6-col5). "
    "Suma ogólna = abs(col7) + Netto. "
    "ZUS pełny po 26 = Suma ogólna * 52,75%. "
    "ZUS pełny do 26 = Suma ogólna * 44,25%. "
    "ZUS faktyczny po 26 = Suma ogólna * 45,12%. "
    "ZUS faktyczny do 26 = Suma ogólna * 36,61%."
)

st.dataframe(courier_zus_summary_df, use_container_width=True, hide_index=True)

with st.expander("Показать всех курьеров ZUS", expanded=False):
    st.dataframe(courier_zus_df, use_container_width=True, hide_index=True, height=650)

courier_zus_csv = courier_zus_df.to_csv(index=False, sep=";").encode("utf-8-sig")
st.download_button(
    "Скачать ZUS по курьерам CSV",
    data=courier_zus_csv,
    file_name=f"{base_name}_courier_zus.csv",
    mime="text/csv",
)
# Таблица для Google Sheets / PDF
pdf_table = build_pdf_sheet_table(report)

st.subheader("Таблица для Google Sheets / PDF")
st.caption("Формат: A — позиции, B/C/D — фирмы. Okres берётся автоматически из имени рапорта.")

st.dataframe(pd.DataFrame(pdf_table), use_container_width=True, hide_index=True)

# Локальный лог оставляем старый, чтобы история сохранялась
header = log_header()
log_row = build_log_row(report, uploaded.name)

if st.session_state.get("last_logged_hash") != file_hash:
    local_path = append_local_log(log_row, header)
    st.session_state["last_logged_hash"] = file_hash
    st.session_state["last_local_log_path"] = str(local_path)

    if append_to_gs:
        ok, msg = append_google_sheet_table(pdf_table)
        st.session_state["last_google_sheet_msg"] = (ok, msg)
    else:
        st.session_state["last_google_sheet_msg"] = (False, "Запись в Google Sheets отключена чекбоксом.")
local_log_path = st.session_state.get("last_local_log_path")
if local_log_path:
    st.success(f"Строка записана в локальный журнал: {local_log_path}")

gs_ok, gs_msg = st.session_state.get("last_google_sheet_msg", (False, ""))
if gs_msg:
    if gs_ok:
        st.success(gs_msg)
    else:
        st.info(gs_msg)
