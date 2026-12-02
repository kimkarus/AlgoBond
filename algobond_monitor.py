"""Read-only portfolio views using the project's unmodified DatabaseProvider.

The web process has no broker or database imports. Native drivers run in a
short-lived worker, so a driver crash cannot terminate the web application.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import start_config_editor as editor

TABLES = ("AccountInfo", "SymbolsInfo", "PlanningSymbolInfo")
IDENTITY = ("client_id", "login", "server", "company", "currency", "type_account")
ACCOUNT_IDENTITY = ("login",)
FIELDS = {
    "AccountInfo": (*IDENTITY, "name", "date_record", "equity", "balance", "profit", "free_margin", "margin", "assets", "liabilities", "changes", "changes_abs", "currency_digits", "fifo_close", "hedge_allowed", "credit", "margin_level", "margin_so_call", "margin_so_so", "margin_initial", "margin_maintenance", "comission_blocked", "sum_volume", "sum_profit", "sum_profile", "year_record", "month_record", "day_record", "day_of_year_record", "day_of_week_record", "date_update_analytics"),
    "SymbolsInfo": ("date_record", "symbol", "ticket", "type", "secname", "shortname", "volume", "price_open", "price_current", "profit", "estimate", "changes", "changes_abs", "boardid", "faceunit", "date_opened", "sl", "tp", "profit_perday", "profit_perday0", "type_account", "latname", "for_trading", "date_update_analytics"),
    "PlanningSymbolInfo": ("date_record", "symbol", "ticket", "type", "secname", "shortname", "matdate", "nextcoupon", "count", "lotvalue", "price", "couponpercent", "accruedint", "profit", "outcome", "income", "leftdays", "profit_perday", "profit_perday0", "boardid", "faceunit", "type_account", "latname", "for_trading"),
}
MAX_ROWS = 10000
MAX_SNAPSHOTS = 2000
POSTGRES_DRIVER_ARCHIVE = "algobond_postgresql.zip"
DEMO_PROFILE = ("demo", "sample")
BOND_BOARDS = {"TQOB", "TQCB", "TQIR"}


def safe_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # Keep decimal precision on the wire.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def account_key(row):
    # A login is the only logical account key. Storage labels do not split it.
    values = [identity_text(row.get("login"))]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()[:24]


def identity_text(value):
    return "" if value is None else str(value).strip()


def public_account(account):
    return {key: value for key, value in account.items() if not key.startswith("_")}


def notification_threshold(value):
    if type(value) not in (int, float) or not 0 < value <= 100:
        raise editor.EditorError("Порог снижения должен быть больше 0 и не больше 100%.")
    return Decimal(str(value))


def positive_decimal(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


def snapshot_day(value):
    try:
        return date.fromisoformat(identity_text(value)[:10])
    except ValueError:
        return None


def bond_prices(rows, planned_bonds):
    prices = {}
    for row in rows:
        symbol = identity_text(row.get("symbol"))
        board = identity_text(row.get("boardid")).upper()
        if symbol in ("", "0") or (symbol not in planned_bonds and board not in BOND_BOARDS):
            continue
        if positive_decimal(row.get("volume")) is None:
            continue
        price = positive_decimal(row.get("price_current"))
        quote = (board, price) if price is not None else None
        if symbol in prices and prices[symbol] != quote:
            # Repeated identical rows are common. Conflicting quotes are ambiguous.
            prices[symbol] = None
        else:
            prices[symbol] = quote
    return prices


def sql_literal(value, dialect):
    value = str(value)
    if any(ord(c) < 32 for c in value):
        raise editor.EditorError("Недопустимые символы в идентификаторе счета.")
    if dialect in ("clickhouse", "postgresql"):
        value = value.replace("\\", "\\\\").replace("'", "\\'")
    else:
        value = value.replace("'", "''")
    return ("E'" if dialect == "postgresql" else "'") + value + "'"


class PortfolioReader:
    """Only fixed SELECTs and metadata reads; no SQL is accepted from the UI."""
    def __init__(self, provider, cfg):
        self.provider, self.cfg = provider, cfg
        self.dialect = cfg.database_type
        self.columns = {table: self.describe(table) for table in TABLES}
        required = {*IDENTITY, "date_record", "name"}
        if not required.issubset(self.columns["AccountInfo"]):
            raise editor.EditorError("В базе нет совместимой таблицы AccountInfo. Проверьте выбранную базу.")

    def table(self, table):
        if table not in TABLES:
            raise editor.EditorError("Неизвестная таблица.")
        if self.dialect == "clickhouse":
            name = self.cfg.database_name
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise editor.EditorError("Имя базы ClickHouse должно состоять из букв, цифр и подчеркивания.")
            return f"`{name}`.`{table}` FINAL"
        return table.lower() if self.dialect == "postgresql" else table

    def query(self, sql):
        result = self.provider.selectDataList(sql)
        if not isinstance(result, (list, tuple)):
            raise editor.EditorError("База вернула неподдерживаемый результат.")
        return result

    def describe(self, table):
        if self.dialect == "sqlite3":
            rows = self.query(f"PRAGMA table_info({self.table(table)})")
            return {str(r[1]).lower() for r in rows}
        if self.dialect == "postgresql":
            rows = self.query("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=" + sql_literal(table.lower(), self.dialect))
        else:
            rows = self.query("SELECT name FROM system.columns WHERE database=" + sql_literal(self.cfg.database_name, self.dialect) + " AND table=" + sql_literal(table, self.dialect))
        return {str(r[0]).lower() for r in rows}

    def records(self, table, sql, fields):
        return [dict(zip(fields, [safe_value(v) for v in row])) for row in self.query(sql)]

    def text_cast(self, field):
        return f"toString({field})" if self.dialect == "clickhouse" else f"CAST({field} AS TEXT)"

    def physical_where(self, account, fields=IDENTITY):
        return " AND ".join(
            f"{key} IS NULL" if account.get(key) is None else
            f"{self.text_cast(key)}={sql_literal(account[key], self.dialect)}"
            for key in fields)

    def where(self, account):
        # The login always comes from the selected INI, never from a request.
        return self.physical_where(dict(login=self.cfg.login), ACCOUNT_IDENTITY)

    def currency_where(self, account, currency):
        # Currency is a unit of a snapshot, not another account identifier.
        # Keep equal-unit aliases, but never add RUB and USD into one value.
        unit=identity_text(currency).casefold()
        values={row.get("currency") for row in account.get("_variants",[account])
                if identity_text(row.get("currency")).casefold()==unit}
        if not values:values={currency}
        return "("+" OR ".join(self.physical_where(dict(currency=value),("currency",))
                               for value in sorted(values,key=lambda value:"" if value is None else str(value)))+")"

    def variant_rank(self, row, preferred):
        values=lambda item: tuple("" if item.get(key) is None else str(item[key]) for key in IDENTITY)
        return (values(row)!=values(preferred), identity_text(row.get("client_id"))!=identity_text(self.cfg.client_id), values(row))

    def accounts(self):
        login = str(self.cfg.login) if self.cfg.login is not None else ""
        if not login.strip():
            raise editor.EditorError("В выбранной конфигурации не заполнен client.login. Укажите логин в редакторе.")
        fields = (*IDENTITY, "name", "latest")
        predicate = f"{self.text_cast('login')}={sql_literal(login, self.dialect)}"
        sql = f"SELECT {','.join(IDENTITY)},MAX(name) AS name,MAX(date_record) AS latest FROM {self.table('AccountInfo')} WHERE {predicate} GROUP BY {','.join(IDENTITY)} ORDER BY MAX(date_record) DESC LIMIT 1001"
        rows = self.records("AccountInfo", sql, fields)
        if len(rows) > 1000:
            raise editor.EditorError("В базе более 1000 вариантов счета с указанным client.login.")
        groups={}
        for row in rows:groups.setdefault(account_key(row), []).append(row)
        accounts=[]
        for key,variants in groups.items():
            # Newest storage identity is the display representative; client_id
            # from the selected config wins when timestamps coincide.
            latest=max(str(row.get("latest") or "") for row in variants)
            newest=[row for row in variants if str(row.get("latest") or "")==latest]
            representative=min(newest,key=lambda row:self.variant_rank(row, {}))
            account=dict(representative)
            for field in IDENTITY:account[field]=identity_text(account.get(field))
            account.update(id=key,_variants=[{field:row.get(field) for field in IDENTITY} for row in variants])
            account["currencies"]=sorted({identity_text(row.get("currency")).upper() for row in variants})
            accounts.append(account)
        return sorted(accounts,key=lambda row:(str(row.get("latest") or ""),row["id"]),reverse=True)

    def catalog(self):
        accounts = self.accounts()
        matches = [a for a in accounts if a["client_id"] == str(self.cfg.client_id)]
        default = accounts[0]["id"] if len(accounts) == 1 else matches[0]["id"] if len(matches) == 1 else None
        return dict(accounts=[public_account(account) for account in accounts], default_account=default, configured_match=bool(accounts),
                    database_type=self.dialect, tables={t: bool(c) for t, c in self.columns.items()},
                    message="" if accounts else "В базе нет снимков с login выбранной конфигурации. Проверьте client.login; другие счета не отображаются.")

    def snapshot_dates(self, account):
        sql = f"SELECT DISTINCT date_record FROM {self.table('AccountInfo')} WHERE {self.where(account)} ORDER BY date_record DESC LIMIT {MAX_SNAPSHOTS+1}"
        rows = self.query(sql)
        return [safe_value(r[0]) for r in rows[:MAX_SNAPSHOTS]], len(rows) > MAX_SNAPSHOTS

    def asof_rows(self, table, account, cutoff, preferred=None, *, inclusive=True):
        cols = self.columns[table]
        if not {*IDENTITY, "date_record"}.issubset(cols):
            return [], None, False
        predicate = self.where(account)
        if table!="AccountInfo" and preferred is not None:
            predicate += " AND "+self.currency_where(account,preferred.get("currency"))
        cutoff_sql = sql_literal(cutoff, self.dialect)
        comparison = "<=" if inclusive else "<"
        latest = self.query(f"SELECT MAX(date_record) FROM {self.table(table)} WHERE {predicate} AND date_record{comparison}{cutoff_sql}")
        stamp = latest[0][0] if latest and latest[0] else None
        if stamp in (None, "", r"\N"):
            return [], None, False
        identities=self.records(table,
            f"SELECT DISTINCT {','.join(IDENTITY)} FROM {self.table(table)} WHERE {predicate} AND date_record={sql_literal(safe_value(stamp), self.dialect)} ORDER BY {','.join(IDENTITY)} LIMIT 1001",
            IDENTITY)
        if len(identities)>1000:raise editor.EditorError("Слишком много вариантов записи одного счета на одну дату.")
        if not identities:return [],None,False
        chosen=min(identities,key=lambda row:self.variant_rank(row, preferred or account))
        predicate=self.physical_where(chosen)
        fields = [c for c in FIELDS[table] if c in cols]
        ordering = ",".join(c for c in ("symbol", "ticket", "date_opened", "matdate", "nextcoupon", "type") if c in cols) or "date_record"
        sql = f"SELECT {','.join(fields)} FROM {self.table(table)} WHERE {predicate} AND date_record={sql_literal(safe_value(stamp), self.dialect)} ORDER BY {ordering} LIMIT {MAX_ROWS+1}"
        rows = self.records(table, sql, fields)
        return rows[:MAX_ROWS], safe_value(stamp), len(rows) > MAX_ROWS

    def notifications(self, key="", threshold=5, *, today=None):
        threshold = notification_threshold(threshold)
        accounts = self.accounts()
        account = next((a for a in accounts if a["id"] == key), None) if key else next(iter(accounts), None)
        if key and account is None:
            raise editor.EditorError("Счет недоступен для login выбранной конфигурации.", 404)
        cutoff = account["latest"] if account else None
        if not cutoff:
            return dict(account=None, snapshot_at=None, events=[], warnings=["Для этой конфигурации пока нет снимков счета."])

        positions, stamp, positions_limited = self.asof_rows("SymbolsInfo", account, cutoff, account)
        planning, planning_stamp, planning_limited = self.asof_rows("PlanningSymbolInfo", account, cutoff, account)
        previous, previous_stamp, previous_limited = (
            self.asof_rows("SymbolsInfo", account, stamp, account, inclusive=False) if stamp else ([], None, False)
        )
        planned_bonds = {
            identity_text(row.get("symbol")) for row in planning if snapshot_day(row.get("matdate"))
        }
        current_prices = bond_prices(positions, planned_bonds)
        previous_prices = bond_prices(previous, planned_bonds)
        holdings = {
            identity_text(row.get("symbol")): row
            for row in positions
            if identity_text(row.get("symbol")) not in ("", "0") and positive_decimal(row.get("volume"))
        }

        alerts = []
        compared = 0
        for symbol, quote in current_prices.items():
            earlier_quote = previous_prices.get(symbol)
            if quote is None or earlier_quote is None or quote[0] != earlier_quote[0]:
                continue
            compared += 1
            price, previous_price = quote[1], earlier_quote[1]
            decline = (previous_price - price) * 100 / previous_price
            if decline >= threshold:
                row = holdings[symbol]
                label = identity_text(row.get("shortname"))
                alerts.append(dict(kind="price_drop", at=stamp, compared_at=previous_stamp, symbol=symbol,
                                   name=label if label and label != "0" else symbol, decline=float(decline)))
        alerts.sort(key=lambda event: (-event["decline"], event["symbol"]))
        events = alerts[:50]
        warnings = []
        if len(alerts) > 50:
            warnings.append("Показаны 50 самых сильных снижений цены.")
        if compared:
            events.append(dict(kind="portfolio_check", at=stamp, compared_at=previous_stamp,
                               compared=compared, alerts=len(alerts)))
        else:
            warnings.append("Для сравнения нужны цены одних и тех же облигаций в двух снимках портфеля.")

        today = today if today is not None else date.today()
        coupons = {}
        for row in planning:
            symbol = identity_text(row.get("symbol"))
            due = snapshot_day(row.get("nextcoupon"))
            maturity = snapshot_day(row.get("matdate"))
            if symbol not in holdings or not due or not maturity or not today <= due <= maturity:
                continue
            label = identity_text(row.get("shortname"))
            coupons[(due, symbol)] = dict(kind="coupon_due", at=planning_stamp, date=due.isoformat(),
                                          symbol=symbol, name=label if label and label != "0" else symbol)
        events.extend(coupons[key] for key in sorted(coupons)[:10])
        if len(coupons) > 10:
            warnings.append("Показаны 10 ближайших купонов по графику.")
        if positions_limited or planning_limited or previous_limited:
            warnings.append("Количество строк в снимке превышает лимит чтения. Проверка охватывает доступные строки.")
        return dict(account=public_account(account), snapshot_at=cutoff, events=events, warnings=warnings)

    def snapshot(self, key, when="", before="", at=""):
        if sum(bool(value) for value in (when, before, at)) > 1:
            raise editor.EditorError("Выберите один способ задания даты снимка.")
        account = next((a for a in self.accounts() if a["id"] == key), None)
        if account is None:
            raise editor.EditorError("Счет недоступен для login выбранной конфигурации.", 404)
        dates, dates_limited = self.snapshot_dates(account)
        if not dates:
            return dict(account=public_account(account), dates=[], account_info=[], positions=[], planning=[], history=[], warnings=["Снимков счета нет."])
        if before:
            try:
                next_day = (datetime.strptime(before, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d") + " 00:00:00"
            except (ValueError, OverflowError):
                raise editor.EditorError("Выберите дату в формате ГГГГ-ММ-ДД.") from None
            nearest = self.query(f"SELECT MAX(date_record) FROM {self.table('AccountInfo')} WHERE {self.where(account)} AND date_record<{sql_literal(next_day,self.dialect)}")
            when = safe_value(nearest[0][0]) if nearest and nearest[0] else None
            if when in (None, "", r"\N"):
                raise editor.EditorError("В базе нет снимка на выбранную дату или раньше.", 404)
        if at:
            try:
                stamp = datetime.fromisoformat(at.replace("T", " "))
                if stamp.tzinfo is not None:
                    raise ValueError
                upper = stamp.isoformat(sep=" ")
            except ValueError:
                raise editor.EditorError("Некорректная дата общего снимка.") from None
            nearest = self.query(f"SELECT MAX(date_record) FROM {self.table('AccountInfo')} WHERE {self.where(account)} AND date_record<={sql_literal(upper,self.dialect)}")
            when = safe_value(nearest[0][0]) if nearest and nearest[0] else None
            if when in (None, "", r"\N"):
                raise editor.EditorError("Нет состояния счета не позднее выбранного времени.", 404)
        if when and when not in dates:
            found = self.query(f"SELECT date_record FROM {self.table('AccountInfo')} WHERE {self.where(account)} AND date_record={sql_literal(when,self.dialect)} LIMIT 1")
            if not found:
                raise editor.EditorError("Такого снимка нет в истории выбранного счета.")
            dates = sorted({*dates, when}, reverse=True)
        cutoff = when or dates[0]
        warnings = []
        if before and str(cutoff)[:10] != before:
            warnings.append("На выбранную дату снимков нет; показан ближайший предыдущий снимок: " + str(cutoff) + ".")
        result = dict(account=public_account(account), dates=dates, selected_date=cutoff, latest_date=dates[0], source_dates={})
        preferred=account
        for table, dest in zip(TABLES, ("account_info", "positions", "planning")):
            rows, stamp, limited = self.asof_rows(table, account, cutoff, preferred)
            result[dest] = rows
            if table=="AccountInfo" and rows:
                preferred=rows[0]
                for field in (*IDENTITY,"name"):
                    if field in preferred:result["account"][field]=identity_text(preferred[field])
                result["account"]["currency"]=identity_text(preferred.get("currency")).upper()
            result["source_dates"][table] = stamp
            if stamp != cutoff:
                warnings.append(f"{table}: " + (f"показан ближайший предыдущий снимок {stamp}." if stamp else "нет данных на выбранный момент."))
            if limited:
                warnings.append(f"{table}: показаны первые {MAX_ROWS} строк. Итоги по таблице неполные.")
        fields = [c for c in ("date_record", "equity", "balance", "profit", "changes", "changes_abs") if c in self.columns["AccountInfo"]]
        storage_fields=list(IDENTITY)+fields
        history_scope=self.where(account)+" AND "+self.currency_where(account,preferred.get("currency"))
        sql = f"SELECT {','.join(storage_fields)} FROM {self.table('AccountInfo')} WHERE {history_scope} AND date_record<={sql_literal(cutoff,self.dialect)} ORDER BY date_record DESC,{','.join(IDENTITY)} LIMIT {MAX_ROWS+1}"
        raw_history=self.records("AccountInfo",sql,storage_fields)
        by_date={}
        for row in raw_history[:MAX_ROWS]:
            stamp=row["date_record"]
            if stamp not in by_date or self.variant_rank(row,preferred)<self.variant_rank(by_date[stamp],preferred):by_date[stamp]=row
        history=[by_date[stamp] for stamp in sorted(by_date,reverse=True)[:MAX_SNAPSHOTS]]
        result["history"]=[{field:row[field] for field in fields} for row in reversed(history)]
        #if len(raw_history)>MAX_ROWS:warnings.append("История ограничена при чтении повторных записей; показан доступный диапазон графика.")
        #if len(account.get("_variants",[]))>1:warnings.append("Записи счета объединены по login. Различия client_id, сервера, компании и типа не создают отдельные счета; одинаковые снимки не суммируются.")
        #if len(account.get("currencies",[]))>1:warnings.append("У login есть записи в разных валютах. Показан снимок и график в "+(result["account"]["currency"] or "валюте без обозначения")+"; суммы других валют в них не включаются.")
        if dates_limited:
            warnings.append(f"В списке дат показаны последние {MAX_SNAPSHOTS} снимков. Для более ранней истории выберите день в календаре. График истории ограничен {MAX_SNAPSHOTS} точками до выбранного момента.")
        if len(result["account_info"]) > 1:
            warnings.append("В AccountInfo несколько записей на один момент; в карточках показана первая. Все записи доступны в таблице счета.")
        result["warnings"] = warnings
        return result


class SqlReader:
    def __init__(self, connection, setup):
        self.connection = connection
        try:
            with contextlib.closing(connection.cursor()) as cursor:
                for statement in setup:
                    cursor.execute(statement)
        except Exception:
            with contextlib.suppress(Exception):
                connection.close()
            raise

    def selectDataList(self, sql):
        with contextlib.closing(self.connection.cursor()) as cursor:
            cursor.execute(sql)
            return cursor.fetchall()

    def close(self):
        self.connection.close()


class ClickHouseReader:
    def __init__(self, database):
        credentials = f"{database['login']}:{database['password']}".encode("utf-8")
        self.headers = {"Authorization": "Basic " + base64.b64encode(credentials).decode("ascii")}
        self.connection = HTTPConnection(database["address"], database.getint("port"), timeout=10)

    def selectDataList(self, sql):
        query = urlencode({"query": sql + " FORMAT JSONCompact", "wait_end_of_query": 1})
        self.connection.request("GET", "/?" + query, headers=self.headers)
        with self.connection.getresponse() as response:
            if response.status != 200:
                raise editor.EditorError(f"ClickHouse ответил HTTP {response.status}. Проверьте адрес, порт и права чтения.", 502)
            return json.load(response, parse_float=Decimal)["data"]

    def close(self):
        self.connection.close()


def postgresql_driver():
    bundle = HERE / POSTGRES_DRIVER_ARCHIVE
    if bundle.is_file() and str(bundle) not in sys.path:
        sys.path.insert(0, str(bundle))
    try:
        import pg8000.dbapi as driver
    except ImportError:
        raise editor.EditorError(
            "Драйвер PostgreSQL не загружен. Распакуйте полный клиентский ZIP или установите pg8000 в окружение AlgoBond.",
            503,
        ) from None
    return driver


def open_project_provider(project, mode, name):
    store = editor.ConfigStore(project)
    _, text = store.read(mode, name)
    config = editor.parse_ini(text)
    if not config.has_section("database"):
        raise editor.EditorError("В выбранном профиле нет секции [database]. Добавьте ее в редакторе.")
    database = config["database"]
    database_type = database.get("type", "clickhouse")
    if database_type not in ("sqlite3", "postgresql", "clickhouse"):
        raise editor.EditorError("Этот тип базы не поддерживается.")
    cfg = SimpleNamespace(
        database_type=database_type,
        database_name=database.get("name", ""),
        client_id=config.get("client", "client_id", fallback=""),
        login=config.get("client", "login", fallback=""),
        broker_name=config.get("client", "broker_name", fallback=""),
    )
    if database_type == "sqlite3":
        db = project / "data/algobond.db"
        if not db.is_file():
            raise editor.EditorError("Файл data/algobond.db не найден. Пустая база автоматически не создается.")
        connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        provider = SqlReader(connection, ("PRAGMA query_only=ON", "BEGIN"))
    elif database_type == "postgresql":
        driver = postgresql_driver()
        connection = driver.connect(
            host=database["address"],
            port=database.getint("port"),
            user=database["login"],
            password=database["password"],
            database=cfg.database_name,
            timeout=10,
        )
        provider = SqlReader(connection, (
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
            "SET LOCAL statement_timeout = 10000",
        ))
    else:
        provider = ClickHouseReader(database)

    try:
        if not provider.selectDataList("SELECT 1"):
            raise editor.EditorError("База не ответила на проверочный запрос. Проверьте подключение.")
    except Exception:
        with contextlib.suppress(Exception):
            provider.close()
        raise
    return provider, cfg



def open_demo_provider():
    """Create synthetic snapshots in an isolated, in-memory SQLite database."""
    connection = sqlite3.connect(":memory:")
    try:
        identity_columns = (
            "client_id TEXT, login TEXT, server TEXT, company TEXT, currency TEXT, "
            "type_account TEXT, name TEXT, date_record TEXT"
        )
        connection.executescript(f"""
            CREATE TABLE AccountInfo({identity_columns}, equity NUMERIC, balance NUMERIC,
                free_margin NUMERIC, assets NUMERIC, profit NUMERIC);
            CREATE TABLE SymbolsInfo({identity_columns}, symbol TEXT, shortname TEXT,
                boardid TEXT, volume NUMERIC, price_open NUMERIC, price_current NUMERIC,
                profit NUMERIC, estimate NUMERIC);
            CREATE TABLE PlanningSymbolInfo({identity_columns}, symbol TEXT, shortname TEXT,
                boardid TEXT, matdate TEXT, nextcoupon TEXT, count NUMERIC, couponpercent NUMERIC,
                leftdays NUMERIC, outcome NUMERIC, income NUMERIC);
        """)
        identity = ("demo", "demo", "Демо", "AlgoBond", "RUB", "Bonds", "Демо-портфель")
        bonds = (
            ("DEMO-OFZ", "ОФЗ · пример", "TQOB", 22, 980, 995, 90, 8.5),
            ("DEMO-CORP", "Корпоративная · пример", "TQCB", 14, 975, 1010, 180, 12.0),
            ("DEMO-HY", "ВДО · пример", "TQIR", 7, 950, 985, 360, 16.0),
        )
        today = date.today()
        for offset in range(7, -1, -1):
            day = today - timedelta(days=offset)
            base = (*identity, f"{day.isoformat()} 18:00:00")
            cash = 5200
            assets = profit = 0
            for symbol, name, board, lots, price_open, price, days, rate in bonds:
                current = price - offset
                if symbol == "DEMO-HY" and offset == 0:
                    current = 932
                position_value = lots * current
                position_profit = lots * (current - price_open)
                assets += position_value
                profit += position_profit
                connection.execute(
                    "INSERT INTO SymbolsInfo VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*base, symbol, name, board, lots, price_open, current, position_profit, position_value),
                )
                maturity = today + timedelta(days=days)
                next_coupon = today + timedelta(days=min(28, days))
                connection.execute(
                    "INSERT INTO PlanningSymbolInfo VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*base, symbol, name, board, maturity.isoformat(), next_coupon.isoformat(),
                     lots, rate, (maturity - day).days, lots * 1000, round(lots * 1000 * rate / 200, 2)),
                )
            connection.execute("INSERT INTO AccountInfo VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (*base, assets + cash, cash, cash, assets, profit))
        connection.commit()
        return SqlReader(connection, ("PRAGMA query_only=ON", "BEGIN")), SimpleNamespace(
            database_type="sqlite3", database_name="demo", client_id="demo", login="demo", broker_name="",
        )
    except Exception:
        connection.close()
        raise


class MonitorService:
    def __init__(self, store, timeout=40):
        self.store = store
        self.timeout = timeout
        self.slots = threading.BoundedSemaphore(2)

    def run(self, payload):
        if not isinstance(payload, dict) or payload.get("action") not in ("catalog", "snapshot", "notifications"):
            raise editor.EditorError("Неизвестный запрос мониторинга.")
        if payload["action"] == "notifications":
            notification_threshold(payload.get("threshold", 5))
        mode, name = payload.get("mode"), payload.get("name")
        if (mode, name) != DEMO_PROFILE:
            self.store.read(mode, name)  # Validate mode, filename and confinement.
        for key in ("account", "date", "before", "at"):
            value = payload.get(key, "")
            if not isinstance(value, str) or len(value) > 100:
                raise editor.EditorError("Некорректный параметр мониторинга.")
        if not self.slots.acquire(blocking=False):
            raise editor.EditorError("Подключение уже выполняется. Повторите через несколько секунд.", 429)
        try:
            command = [sys.executable, "-I", "-B", "-X", "faulthandler", str(Path(__file__).resolve()), "--worker", "--project", str(self.store.project)]
            try:
                process = subprocess.run(command, input=json.dumps(payload).encode(), capture_output=True,
                                         timeout=self.timeout, cwd=str(self.store.project),
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except subprocess.TimeoutExpired:
                raise editor.EditorError("База не ответила вовремя. Проверьте адрес, порт и доступность сервера.", 504) from None
            if process.returncode:
                code = process.returncode & 0xFFFFFFFF
                detail = f"0x{code:08X}"
                raise editor.EditorError(f"Процесс чтения базы завершился с кодом {detail}. Главное окно продолжает работать. Запустите diagnose_monitoring.py для диагностики.", 502)
            try:
                result = json.loads(process.stdout)
            except (ValueError, UnicodeDecodeError):
                raise editor.EditorError("Процесс базы вернул некорректный ответ.", 502) from None
            if not isinstance(result, dict):
                raise editor.EditorError("Процесс базы вернул неподдерживаемый ответ.", 502)
            if "error" in result:
                raise editor.EditorError(result["error"], result.get("status", 400))
            return result
        finally:
            self.slots.release()


def worker_main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--project", type=Path, required=True)
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    payload = json.loads(sys.stdin.buffer.read(8192))
    provider = None
    try:
        with contextlib.redirect_stdout(sys.stderr):
            profile = (payload.get("mode"), payload.get("name"))
            demo = profile == DEMO_PROFILE
            provider, cfg = open_demo_provider() if demo else open_project_provider(args.project.resolve(), *profile)
            reader = PortfolioReader(provider, cfg)
            if payload.get("action") == "catalog":
                result = reader.catalog()
            elif payload.get("action") == "notifications":
                result = reader.notifications(payload.get("account", ""), payload.get("threshold", 5))
            elif payload.get("action") == "snapshot":
                result = reader.snapshot(payload.get("account"), payload.get("date", ""), payload.get("before", ""), payload.get("at", ""))
                if demo:
                    result["orders"] = []
                else:
                    from algobond_orders import readOrdersSnapshot
                    historical=any(payload.get(key) for key in ('date','before','at'))
                    orders=readOrdersSnapshot(args.project,cfg.login,cfg.broker_name,result['selected_date'] if historical else '')
                    result['orders']=orders['orders']
                    result['source_dates']['orders']=orders['updated_at']
                    if orders['warning']:result['warnings'].append(orders['warning'])
                    result['warnings'].append('Заявки: локальный журнал последней проверки торговым процессом. Обновление страницы не запрашивает брокера.')
            else:
                raise editor.EditorError("Неизвестное действие.")
    except editor.EditorError as exc:
        result = dict(error=str(exc), status=exc.status)
    except Exception as exc:
        # Never return driver exception text: it may contain passwords/hosts.
        result = dict(error=f"Не удалось прочитать базу ({type(exc).__name__}). Проверьте реквизиты, доступ и таблицы.", status=502)
    finally:
        if provider is not None:
            with contextlib.suppress(Exception):
                provider.close()
    print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)


if __name__ == "__main__":
    worker_main()
