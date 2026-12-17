"""
Database module for VISMA Financial App
Handles MySQL connection and transaction operations
Supports multiple banks with separate tables

Uses per-request connection pattern for thread safety.
"""

import math
import re
import json
import warnings
import mysql.connector
from mysql.connector import Error
import pandas as pd
from datetime import datetime
from decimal import Decimal as DecimalType
from typing import Dict, List, Tuple, Optional
from contextlib import contextmanager
from config import (
    Config, BANK_CONFIG, get_bank_config, get_bank_table, VALID_BANK_CODES,
    IST_MYSQL_OFFSET,
)
from extraction_validator import validate_extraction, validate_db_row, notes_from_result
from helpers.material_weight import alloc_kg_sql
from helpers.project_finance import (
    compute_ledger_amounts, resolve_contract, resolve_ledger_gst_rate,
)

# fetch_dataframe hands pandas a raw mysql-connector connection rather than a
# SQLAlchemy connectable, which pandas warns about on every call. The bank
# dataframe is read fresh per request, so the warning repeats through the logs
# for a query that works correctly. Silence just this one message — the rest of
# pandas' warnings still surface.
warnings.filterwarnings(
    'ignore',
    message='pandas only supports SQLAlchemy connectable',
    category=UserWarning,
    module='database',
)


def _parse_invoice_date(date_str):
    """Parse an invoice date string to a date object.

    The edit form's <input type="date"> submits ISO ``YYYY-MM-DD`` (e.g.
    ``2026-06-12``). dateutil with ``dayfirst=True`` MISREADS that — it treats
    the trailing two groups as day-then-month and returns ``2026-12-06``,
    swapping day and month. So parse an ISO string explicitly, and only fall
    back to day-first parsing for the ``DD-MMM-YYYY`` / ``DD/MM/YYYY`` formats
    the extractor and Indian invoices use (where day-first is correct).
    """
    if not date_str:
        return None
    date_str = str(date_str).strip()
    if not date_str:
        return None
    try:
        if re.match(r'^\d{4}-\d{2}-\d{2}$', date_str):
            return datetime.strptime(date_str, '%Y-%m-%d').date()
        from dateutil import parser
        return parser.parse(date_str, dayfirst=True).date()
    except Exception:
        return None


def _fit(value, maxlen):
    """Clamp a string to a column's max width before insert.

    The vision extractor occasionally captures extra text into a short field
    (e.g. a ``vendor_bank_ifsc`` column is ``varchar(20)`` but a real IFSC is 11
    chars — an over-eager extraction can exceed it). Without clamping, MySQL
    aborts the whole row with error 1406 and the bill is lost. Truncating a
    non-critical metadata field is strictly better than dropping the invoice.
    Non-strings (and None) pass through untouched.
    """
    if not isinstance(value, str):
        return value
    return value[:maxlen] if len(value) > maxlen else value


def build_project_filter_sql(column, project, params, fuzzy=False):
    """SQL condition for a comma-separated project selection.

    Canonical selections ("659 - JAMUNA") match STRICTLY on the "<id> -"
    tag prefix; free-text selections keep stem-prefix matching (tested on
    the raw value and on the segment after " - "). Bind values are appended
    to `params`; returns the condition string, or None when the selection
    is empty.

    fuzzy=True relaxes canonical selections to ALSO stem-match the name
    part ("659 - JAMUNA" additionally matches "jamuna lunch"). Meant for
    free-hand columns like the personal expense tracker, where entries are
    typed by hand and rarely carry the canonical tag.
    """
    conds = []
    for p in (project or '').split(','):
        p = p.strip()
        if not p or p == 'All':
            continue
        m = re.match(r'^(\d+)\s*-', p)
        stem = None
        if m:
            pid = m.group(1)
            sub_conds = [f"TRIM({column}) LIKE %s", f"TRIM({column}) LIKE %s"]
            params.append(f"{pid} -%")
            params.append(f"{pid}-%")
            if fuzzy:
                # stem of the name part after the canonical "<id> - " prefix
                name_tokens = p[m.end():].strip().split()
                stem = name_tokens[0].lower() if name_tokens else None
        else:
            sub_conds = []
            tokens = p.split()
            stem = tokens[0].lower() if tokens else p.lower()
        if stem:
            sub_conds.append(f"LOWER(TRIM({column})) LIKE %s")
            params.append(f"{stem}%")
            sub_conds.append(f"LOWER(TRIM(SUBSTRING_INDEX({column}, ' - ', -1))) LIKE %s")
            params.append(f"{stem}%")
        if sub_conds:
            conds.append(f"({' OR '.join(sub_conds)})")
    return f"({' OR '.join(conds)})" if conds else None


# In-process pre-filter for intra-file duplicates, run before INSERT IGNORE.
# The DB-level unique key is `unique_transaction`
# (transaction_date, transaction_description(500), dr_amount, cr_amount) on a
# DATETIME column, so genuine same-day/same-amount rows stay distinct by their
# time-of-day. This key normalizes the description more aggressively (40-char
# alnum prefix + SPLIT tag) purely to catch obvious in-file repeats early.
_SPLIT_TAG_RE = re.compile(r'\[SPLIT\s*\d+\s*/\s*\d+\]')
_NON_ALNUM_RE = re.compile(r'[^A-Za-z0-9]')


def _none_if_missing(value):
    """NULL for anything pandas may hand back as absent (None, NaN, NaT)."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _txn_dedup_key(description) -> str:
    s = '' if description is None else str(description)
    norm_prefix = _NON_ALNUM_RE.sub('', s).upper()[:40]
    split_tag = _SPLIT_TAG_RE.search(s)
    return f"{norm_prefix}|{split_tag.group(0) if split_tag else ''}"


def _split_parent_key(description) -> str:
    """Normalized signature of a transaction's *base* description (split tag removed).

    A split child is stored as ``"<original description> [SPLIT n/m]"``. Stripping the
    tag and normalizing yields the same value as the original (untagged) description,
    so this key lets us recognize when an incoming upload row is the parent of an
    already-existing split group. Returns '' for blank descriptions.
    """
    s = '' if description is None else str(description)
    base = _SPLIT_TAG_RE.sub('', s)
    return _NON_ALNUM_RE.sub('', base).upper()


class DatabaseConfig:
    """Database configuration - uses settings from config.py"""
    HOST = Config.DB_HOST
    DATABASE = Config.DB_DATABASE
    USER = Config.DB_USER
    PASSWORD = Config.DB_PASSWORD
    PORT = Config.DB_PORT


class DatabaseManager:
    """
    Manages database connections using per-request pattern.
    Each database operation gets a fresh connection to avoid concurrency issues.
    """

    def __init__(self, config: DatabaseConfig = None):
        """Initialize database manager"""
        self.config = config or DatabaseConfig()

    def _create_connection(self):
        """Create a new database connection"""
        try:
            conn = mysql.connector.connect(
                host=self.config.HOST,
                database=self.config.DATABASE,
                user=self.config.USER,
                password=self.config.PASSWORD,
                port=self.config.PORT,
                autocommit=True,
                connection_timeout=30,
                use_pure=True
            )
            # Force every connection's session timezone to IST so that
            # `created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP` columns (the
            # "date added" the user sees) are stamped in Indian time, no matter
            # what timezone the deployment host / MySQL server runs in.
            try:
                cur = conn.cursor()
                cur.execute("SET time_zone = %s", (IST_MYSQL_OFFSET,))
                cur.close()
            except Error as tz_err:
                # Numeric offsets don't need the TZ tables loaded, so this should
                # always work; if it somehow fails, keep the connection usable.
                print(f"[!] Could not set IST session time_zone: {tz_err}")
            return conn
        except Error as e:
            print(f"[!] MySQL connection error: {e}")
            return None

    @contextmanager
    def get_connection(self):
        """
        Context manager for database connections.
        Creates a fresh connection, yields it, then closes it.

        Usage:
            with db_manager.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT ...")
        """
        conn = None
        try:
            conn = self._create_connection()
            if conn is None:
                raise Exception("Failed to create database connection")
            yield conn
        finally:
            if conn:
                try:
                    conn.close()
                except:
                    pass

    def connect(self) -> bool:
        """Test if database is reachable"""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT 1")
                cursor.fetchone()
                cursor.close()
                print(f"[+] Connected to MySQL: {self.config.DATABASE}")
                return True
        except Exception as e:
            print(f"[!] Connection test failed: {e}")
            return False

    def disconnect(self):
        """No-op for compatibility - connections are closed automatically"""
        pass

    def ensure_connected(self) -> bool:

        """Test connection - for compatibility"""
        return self.connect()

    def get_cursor(self, dictionary=False):
        """
        Get a cursor with a new connection.
        DEPRECATED: Use get_connection() context manager instead.
        Kept for backwards compatibility.
        """
        conn = self._create_connection()
        if conn is None:
            raise Exception("Cannot get cursor: database not connected")
        return conn.cursor(dictionary=dictionary)

    @property
    def connection(self):
        """
        DEPRECATED: Returns a new connection for backwards compatibility.
        Use get_connection() context manager instead.
        """
        return self._create_connection()

    def execute_query(self, query: str, params: tuple = None) -> bool:
        """Execute a SQL query (INSERT, UPDATE, DELETE)"""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, params) if params else cursor.execute(query)
                conn.commit()
                cursor.close()
                return True
        except Error as e:
            print(f"[!] Query error: {e}")
            return False

    def fetch_all(self, query: str, params: tuple = None) -> List[tuple]:
        """Fetch all results from a SELECT query"""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, params) if params else cursor.execute(query)
                results = cursor.fetchall()
                cursor.close()
                return results
        except Error as e:
            print(f"[!] Fetch error: {e}")
            return []

    def fetch_dataframe(self, query: str, params: tuple = None) -> pd.DataFrame:
        """Fetch query results as a pandas DataFrame"""
        try:
            with self.get_connection() as conn:
                if params:
                    return pd.read_sql(query, conn, params=params)
                return pd.read_sql(query, conn)
        except Error as e:
            print(f"[!] DataFrame fetch error: {e}")
            return pd.DataFrame()

    def get_table_name(self, bank_code: str = 'axis') -> str:
        """Get the transaction table name for a specific bank"""
        table = get_bank_table(bank_code)
        return table if table else 'transactions'

    def insert_transaction(self, transaction: Dict, bank_code: str = 'axis') -> Tuple[bool, Optional[str]]:
        """Insert a single transaction into bank-specific table"""
        table = self.get_table_name(bank_code)

        query = f"""
        INSERT INTO {table} (
            transaction_date, transaction_description, client_vendor,
            category, code, dr_amount, cr_amount, project
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()

                # Preserve full datetime (incl. time-of-day) so same-day,
                # same-amount, same-description transactions stay distinct.
                trans_date = transaction['Date']
                if hasattr(trans_date, 'to_pydatetime'):
                    trans_date = trans_date.to_pydatetime()

                cursor.execute(query, (
                    trans_date,
                    transaction['Transaction Description'],
                    transaction['Client/Vendor'],
                    transaction['Category'],
                    transaction['Code'],
                    float(transaction['DR Amount']),
                    float(transaction['CR Amount']),
                    transaction.get('Project')
                ))
                conn.commit()
                cursor.close()
                return True, None

        except mysql.connector.IntegrityError as e:
            if e.errno == 1062:  # Duplicate key
                return False, "Duplicate"
            return False, str(e)
        except Exception as e:
            print(f"[!] Insert error: {e}")
            return False, str(e)

    def insert_transactions_bulk(self, df: pd.DataFrame, bank_code: str = 'axis', batch_size: int = 100) -> Dict:
        """
        Insert multiple transactions from a DataFrame using batch inserts.
        Uses a single connection and INSERT IGNORE for efficient bulk operations.

        Args:
            df: DataFrame with transactions
            bank_code: Bank code for table routing
            batch_size: Number of rows per batch insert (default 100)

        Returns:
            Dict with total, inserted, duplicates, errors counts
        """
        results = {
            'total': len(df),
            'inserted': 0,
            'duplicates': 0,
            'errors': 0,
            'error_messages': []
        }

        if len(df) == 0:
            return results

        table = self.get_table_name(bank_code)

        # Defense-in-depth: collapse intra-file duplicates before they hit MySQL.
        # Keyed on (Date incl. time, DR, CR, normalized-description) so that genuine
        # same-day/same-amount transactions with different timestamps are KEPT, while
        # a single Excel containing a truly identical row twice is caught here instead
        # of being silently swallowed by INSERT IGNORE and missing from the report.
        intra_dupes = 0
        if len(df) > 1:
            pre = len(df)
            df = df.assign(_dedup_key=df['Transaction Description'].map(_txn_dedup_key))
            df = df.drop_duplicates(subset=['Date', 'DR Amount', 'CR Amount', '_dedup_key'])
            df = df.drop(columns=['_dedup_key'])
            intra_dupes = pre - len(df)
            if intra_dupes:
                print(f"[*] Filtered {intra_dupes} intra-file duplicate(s) before insert")

        # Guard against resurrecting already-split originals.
        # When a transaction is split, the original row is deleted and replaced by
        # child rows tagged "[SPLIT n/m]" (with smaller amounts). The dedup key
        # (uk_txn_dedup) intentionally distinguishes those children from the original,
        # so a later re-upload of the same statement would re-insert the untagged
        # original and create a double entry. Detect incoming untagged rows that match
        # an existing split group (same date + base description) and drop them.
        resurrected = 0
        try:
            split_parents = set()
            with self.get_connection() as conn:
                pc = conn.cursor()
                pc.execute(
                    f"SELECT transaction_date, transaction_description FROM {table} "
                    f"WHERE transaction_description LIKE %s",
                    ('%[SPLIT%',))
                for pdate, pdesc in pc.fetchall():
                    # Compare at DATE granularity: split children may have been
                    # created date-only, while a re-uploaded original now carries time.
                    pdate_d = pdate.date() if hasattr(pdate, 'date') else pdate
                    split_parents.add((str(pdate_d), _split_parent_key(pdesc)))
                pc.close()

            if split_parents and len(df) > 0:
                def _is_resurrected_original(row):
                    desc = row['Transaction Description']
                    desc_s = '' if desc is None else str(desc)
                    if _SPLIT_TAG_RE.search(desc_s):
                        return False  # this row is itself a split child, leave it
                    rdate = row['Date']
                    rdate = rdate.date() if hasattr(rdate, 'date') else rdate
                    return (str(rdate), _split_parent_key(desc_s)) in split_parents

                pre = len(df)
                mask = df.apply(_is_resurrected_original, axis=1)
                resurrected = int(mask.sum())
                if resurrected:
                    df = df[~mask]
                    print(f"[*] Skipped {resurrected} already-split original(s) to prevent double entries")
        except Exception as e:
            # Never let the guard block a legitimate upload; just log and continue.
            print(f"[!] Split-parent guard skipped due to error: {e}")

        # Use INSERT IGNORE to skip duplicates silently
        query_template = f"""
        INSERT IGNORE INTO {table} (
            transaction_date, transaction_description, client_vendor,
            category, code, dr_amount, cr_amount, project,
            category_source, category_confidence, category_note
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False  # Use transaction for better performance

                # Prepare all rows
                rows_to_insert = []
                for idx, row in df.iterrows():
                    try:
                        # Preserve full datetime (incl. time-of-day) so same-day,
                        # same-amount, same-description transactions stay distinct.
                        trans_date = row['Date']
                        if hasattr(trans_date, 'to_pydatetime'):
                            trans_date = trans_date.to_pydatetime()

                        rows_to_insert.append((
                            trans_date,
                            row['Transaction Description'],
                            row['Client/Vendor'],
                            row['Category'],
                            row['Code'],
                            float(row['DR Amount']),
                            float(row['CR Amount']),
                            row.get('Project'),
                            # A statement processed without a memory carries no
                            # provenance at all, and pandas turns a column of
                            # mixed None/float into NaN — neither is a value
                            # MySQL should see.
                            _none_if_missing(row.get('Category Source')),
                            _none_if_missing(row.get('Category Confidence')),
                            _none_if_missing(row.get('Category Explanation')),
                        ))
                    except Exception as e:
                        results['errors'] += 1
                        if len(results['error_messages']) < 3:
                            results['error_messages'].append(f"Row {idx}: {str(e)}")

                # Insert in batches
                total_affected = 0
                for i in range(0, len(rows_to_insert), batch_size):
                    batch = rows_to_insert[i:i + batch_size]
                    try:
                        cursor.executemany(query_template, batch)
                        total_affected += cursor.rowcount

                        # Progress logging for large datasets
                        if len(rows_to_insert) > 100:
                            progress = min(i + batch_size, len(rows_to_insert))
                            print(f"[*] Inserted batch {i//batch_size + 1}: {progress}/{len(rows_to_insert)} rows")
                    except Exception as e:
                        results['errors'] += len(batch)
                        if len(results['error_messages']) < 3:
                            results['error_messages'].append(f"Batch {i//batch_size + 1}: {str(e)}")

                conn.commit()
                cursor.close()

                # Calculate results
                # INSERT IGNORE returns rowcount = number of actually inserted rows
                results['inserted'] = total_affected
                db_dupes = len(rows_to_insert) - total_affected - results['errors']
                results['duplicates'] = intra_dupes + db_dupes + resurrected

                print(f"[+] Bulk insert complete: {results['inserted']} inserted, {results['duplicates']} duplicates, {results['errors']} errors")

        except Exception as e:
            print(f"[!] Bulk insert error: {e}")
            results['errors'] = results['total']
            results['error_messages'].append(str(e))

        return results

    def log_upload(self, filename: str, records_processed: int, records_inserted: int,
                   records_duplicated: int, status: str, error_message: str = None,
                   bank_code: str = 'axis') -> bool:
        """Log an upload to the bank_upload_history table"""
        query = """
        INSERT INTO bank_upload_history (
            bank_code, filename, records_processed, records_inserted,
            records_duplicated, status, error_message
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (
                    bank_code, filename, records_processed, records_inserted,
                    records_duplicated, status, error_message
                ))
                conn.commit()
                cursor.close()
                return True
        except Error as e:
            print(f"[!] Log upload error: {e}")
            return False

    def get_all_transactions(self, bank_code: str = 'axis') -> pd.DataFrame:
        """Get all transactions as DataFrame for a specific bank"""
        table = self.get_table_name(bank_code)
        query = f"""
        SELECT
            id,
            transaction_date as Date,
            transaction_description as `Transaction Description`,
            client_vendor as `Client/Vendor`,
            category as Category,
            code as Code,
            dr_amount as `DR Amount`,
            cr_amount as `CR Amount`,
            project as Project
        FROM {table}
        ORDER BY transaction_date
        """
        return self.fetch_dataframe(query)

    def get_categorization_history(self, bank_code: str = 'axis') -> List[Dict]:
        """Settled transactions, as evidence for categorising the next upload.

        Deliberately narrow and deliberately not a DataFrame: this feeds
        ``helpers/category_memory``, which wants plain rows, and is read on
        every upload. Uncategorised rows are excluded in SQL rather than in
        Python — they are evidence of nothing and there is no reason to carry
        them across the wire.
        """
        table = self.get_table_name(bank_code)
        query = f"""
        SELECT transaction_date, transaction_description, client_vendor,
               category, code, cr_amount
        FROM {table}
        WHERE category IS NOT NULL
          AND category <> ''
          AND UPPER(category) <> 'UNCATEGORIZED'
        """
        rows = []
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query)
                for date, description, vendor, category, code, cr in cursor.fetchall():
                    rows.append({
                        'date': date,
                        'description': description or '',
                        'vendor': vendor,
                        'category': category,
                        'code': code,
                        'is_credit': float(cr or 0) > 0,
                    })
                cursor.close()
        except Exception as e:
            # An upload must never fail because the history could not be read;
            # the processor falls back to keyword scoring on an empty memory.
            print(f"[!] Could not read categorization history for {bank_code}: {e}")
        return rows

    def get_vendor_names(self, bank_code: str = 'axis') -> List[str]:
        """Every stored client_vendor, one per row, for ``helpers/vendor_spelling``.

        One value per row rather than ``GROUP BY``: the column's collation is
        case-insensitive, so grouping would fold 'Arjunan s' into 'ARJUNAN S'
        and lose exactly the counts the spelling choice is made from.
        """
        table = self.get_table_name(bank_code)
        names = []
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f"""
                    SELECT client_vendor FROM {table}
                    WHERE client_vendor IS NOT NULL AND client_vendor <> ''
                """)
                names = [row[0] for row in cursor.fetchall()]
                cursor.close()
        except Exception as e:
            # Never blocks an upload: no spellings means names stored as read.
            print(f"[!] Could not read vendor names for {bank_code}: {e}")
        return names

    def get_transaction_count(self, bank_code: str = 'axis') -> int:
        """Get total number of transactions for a specific bank"""
        table = self.get_table_name(bank_code)
        result = self.fetch_all(f"SELECT COUNT(*) FROM {table}")
        return result[0][0] if result else 0

    def get_paginated_transactions(self, bank_code: str = 'axis', page: int = 1, per_page: int = 50,
                                    category: str = None, project: str = None, vendor: str = None,
                                    start_date: str = None, end_date: str = None, search: str = None,
                                    sort_by: str = 'date', sort_order: str = 'desc',
                                    needs_review: bool = False) -> Dict:
        """
        Get paginated transactions with filters applied at database level.
        Returns dict with 'transactions' list and 'total' count.
        """
        table = self.get_table_name(bank_code)

        # Build WHERE clause
        conditions = []
        params = []

        # Category filter (supports multiple comma-separated values)
        if category and category != 'All':
            categories = [c.strip() for c in category.split(',') if c.strip()]
            if categories:
                placeholders = ','.join(['%s'] * len(categories))
                conditions.append(f"category IN ({placeholders})")
                params.extend(categories)

        # Rows the categoriser had an opinion about but was not sure enough to
        # apply. Deliberately the only way to reach them in bulk: a guess the
        # user never sees is a guess that never gets corrected.
        if needs_review:
            conditions.append("category_source = 'suggested'")

        # Project filter (supports multiple comma-separated values)
        if project:
            projects = [p.strip() for p in project.split(',') if p.strip()]
            if projects:
                placeholders = ','.join(['%s'] * len(projects))
                conditions.append(f"project IN ({placeholders})")
                params.extend(projects)

        # Vendor filter (supports multiple comma-separated values)
        if vendor:
            vendors = [v.strip() for v in vendor.split(',') if v.strip()]
            if vendors:
                placeholders = ','.join(['%s'] * len(vendors))
                conditions.append(f"client_vendor IN ({placeholders})")
                params.extend(vendors)

        # Date range filter
        if start_date:
            conditions.append("transaction_date >= %s")
            params.append(start_date)
        if end_date:
            conditions.append("transaction_date <= %s")
            params.append(end_date)

        # Search filter
        if search:
            conditions.append("(transaction_description LIKE %s OR client_vendor LIKE %s OR category LIKE %s)")
            search_pattern = f"%{search}%"
            params.extend([search_pattern, search_pattern, search_pattern])

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        # Sort clause
        sort_column = 'transaction_date'
        if sort_by == 'dr_amount':
            sort_column = 'dr_amount'
        elif sort_by == 'cr_amount':
            sort_column = 'cr_amount'

        sort_direction = 'DESC' if sort_order == 'desc' else 'ASC'

        # Get total count for pagination
        count_query = f"SELECT COUNT(*) FROM {table} WHERE {where_clause}"
        count_result = self.fetch_all(count_query, tuple(params) if params else None)
        total = count_result[0][0] if count_result else 0

        # Calculate offset
        offset = (page - 1) * per_page

        # Get paginated data
        data_query = f"""
        SELECT
            id,
            transaction_date as Date,
            transaction_description as `Transaction Description`,
            client_vendor as `Client/Vendor`,
            category as Category,
            code as Code,
            dr_amount as `DR Amount`,
            cr_amount as `CR Amount`,
            project as Project,
            category_source as `Category Source`,
            category_confidence as `Category Confidence`,
            category_note as `Category Note`
        FROM {table}
        WHERE {where_clause}
        ORDER BY {sort_column} {sort_direction}, id {sort_direction}
        LIMIT %s OFFSET %s
        """

        # Add pagination params
        data_params = params + [per_page, offset]

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(data_query, tuple(data_params))
                rows = cursor.fetchall()
                cursor.close()

                return {
                    'transactions': rows,
                    'total': total,
                    'page': page,
                    'per_page': per_page,
                    'total_pages': (total + per_page - 1) // per_page if per_page > 0 else 0
                }
        except Error as e:
            print(f"[!] Paginated fetch error: {e}")
            return {'transactions': [], 'total': 0, 'page': page, 'per_page': per_page, 'total_pages': 0}

    def get_filter_options(self, bank_code: str = 'axis') -> Dict:
        """Get unique categories, projects, and vendors for filter dropdowns"""
        table = self.get_table_name(bank_code)

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()

                # Get unique categories (TRIM to avoid whitespace duplicates)
                cursor.execute(f"SELECT DISTINCT TRIM(category) AS category FROM {table} WHERE TRIM(category) IS NOT NULL AND TRIM(category) != '' ORDER BY category")
                categories = [row[0] for row in cursor.fetchall()]

                # Get unique projects
                cursor.execute(f"SELECT DISTINCT TRIM(project) AS project FROM {table} WHERE TRIM(project) IS NOT NULL AND TRIM(project) != '' ORDER BY project")
                projects = [row[0] for row in cursor.fetchall()]

                # Get unique vendors
                cursor.execute(f"SELECT DISTINCT TRIM(client_vendor) AS client_vendor FROM {table} WHERE TRIM(client_vendor) IS NOT NULL AND TRIM(client_vendor) != '' AND TRIM(client_vendor) != 'Unknown' ORDER BY client_vendor")
                vendors = [row[0] for row in cursor.fetchall()]

                cursor.close()

                return {
                    'categories': categories,
                    'projects': projects,
                    'vendors': vendors
                }
        except Error as e:
            print(f"[!] Filter options fetch error: {e}")
            return {'categories': [], 'projects': [], 'vendors': []}

    def get_filtered_options(self, bank_code: str = 'axis',
                              category: str = None, project: str = None, vendor: str = None,
                              start_date: str = None, end_date: str = None, search: str = None) -> Dict:
        """Get unique categories, projects, and vendors constrained by currently active filters.
        Each dropdown's options are filtered by ALL other active filters (but not by itself)."""
        table = self.get_table_name(bank_code)

        def build_conditions(exclude_field=None):
            conditions = []
            params = []

            if category and category != 'All' and exclude_field != 'category':
                cats = [c.strip() for c in category.split(',') if c.strip()]
                if cats:
                    placeholders = ','.join(['%s'] * len(cats))
                    conditions.append(f"category IN ({placeholders})")
                    params.extend(cats)

            if project and exclude_field != 'project':
                projs = [p.strip() for p in project.split(',') if p.strip()]
                if projs:
                    placeholders = ','.join(['%s'] * len(projs))
                    conditions.append(f"project IN ({placeholders})")
                    params.extend(projs)

            if vendor and exclude_field != 'vendor':
                vends = [v.strip() for v in vendor.split(',') if v.strip()]
                if vends:
                    placeholders = ','.join(['%s'] * len(vends))
                    conditions.append(f"client_vendor IN ({placeholders})")
                    params.extend(vends)

            if start_date:
                conditions.append("transaction_date >= %s")
                params.append(start_date)
            if end_date:
                conditions.append("transaction_date <= %s")
                params.append(end_date)

            if search:
                conditions.append("(transaction_description LIKE %s OR client_vendor LIKE %s OR category LIKE %s)")
                pattern = f"%{search}%"
                params.extend([pattern, pattern, pattern])

            where = " AND ".join(conditions) if conditions else "1=1"
            return where, params

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()

                # Categories: filtered by project, vendor, date, search (not by category itself)
                w, p = build_conditions(exclude_field='category')
                cursor.execute(f"SELECT DISTINCT TRIM(category) AS category FROM {table} WHERE {w} AND TRIM(category) IS NOT NULL AND TRIM(category) != '' ORDER BY category", tuple(p))
                categories = [row[0] for row in cursor.fetchall()]

                # Projects: filtered by category, vendor, date, search (not by project itself)
                w, p = build_conditions(exclude_field='project')
                cursor.execute(f"SELECT DISTINCT TRIM(project) AS project FROM {table} WHERE {w} AND TRIM(project) IS NOT NULL AND TRIM(project) != '' ORDER BY project", tuple(p))
                projects = [row[0] for row in cursor.fetchall()]

                # Vendors: filtered by category, project, date, search (not by vendor itself)
                w, p = build_conditions(exclude_field='vendor')
                cursor.execute(f"SELECT DISTINCT TRIM(client_vendor) AS client_vendor FROM {table} WHERE {w} AND TRIM(client_vendor) IS NOT NULL AND TRIM(client_vendor) != '' AND TRIM(client_vendor) != 'Unknown' ORDER BY client_vendor", tuple(p))
                vendors = [row[0] for row in cursor.fetchall()]

                cursor.close()
                return {'categories': categories, 'projects': projects, 'vendors': vendors}
        except Error as e:
            print(f"[!] Filtered options fetch error: {e}")
            return {'categories': [], 'projects': [], 'vendors': []}

    def get_all_bank_stats(self) -> Dict:
        """Get transaction counts for all banks"""
        stats = {}
        for bank_code in VALID_BANK_CODES:
            try:
                stats[bank_code] = {
                    'transaction_count': self.get_transaction_count(bank_code),
                    'name': BANK_CONFIG[bank_code]['name']
                }
            except Exception as e:
                stats[bank_code] = {'transaction_count': 0, 'name': BANK_CONFIG[bank_code]['name']}
        return stats

    def get_upload_history(self, limit: int = 10, bank_code: str = None) -> List[Dict]:
        """Get recent upload history"""
        if bank_code:
            query = f"""
            SELECT bank_code, filename, upload_date, records_processed,
                   records_inserted, records_duplicated, status, error_message
            FROM bank_upload_history WHERE bank_code = %s
            ORDER BY upload_date DESC LIMIT {limit}
            """
            results = self.fetch_all(query, (bank_code,))
        else:
            query = f"""
            SELECT bank_code, filename, upload_date, records_processed,
                   records_inserted, records_duplicated, status, error_message
            FROM bank_upload_history ORDER BY upload_date DESC LIMIT {limit}
            """
            results = self.fetch_all(query)

        return [{
            'bank_code': row[0],
            'filename': row[1],
            'upload_date': row[2].strftime('%Y-%m-%d %H:%M:%S') if row[2] else None,
            'records_processed': row[3],
            'records_inserted': row[4],
            'records_duplicated': row[5],
            'status': row[6],
            'error_message': row[7]
        } for row in results]

    def clear_all_transactions(self, bank_code: str = 'axis') -> bool:
        """Clear all transactions for a specific bank (use with caution!)"""
        return self.execute_query(f"DELETE FROM {self.get_table_name(bank_code)}")

    # ========================================================================
    # BILL PROCESSOR DATABASE METHODS
    # ========================================================================

    def insert_bill(self, bill_data: Dict) -> Tuple[bool, Optional[int], Optional[str]]:
        """
        Insert a bill invoice and its line items into the database.

        Args:
            bill_data: Extracted bill data from Gemini Vision

        Returns:
            Tuple of (success, invoice_id, error_message)
        """
        if not bill_data.get('success') or not bill_data.get('data'):
            return False, None, "No valid bill data"

        data = bill_data['data']
        header = data.get('invoice_header', {})
        vendor = data.get('vendor', {})
        buyer = data.get('buyer', {})
        ship_to = data.get('ship_to', {})
        taxes = data.get('taxes', {})
        transport = data.get('transport', {})
        line_items = data.get('line_items', [])
        other_charges = data.get('other_charges', [])

        # Parse invoice date
        invoice_date = _parse_invoice_date(header.get('invoice_date', ''))

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False

                # Insert main invoice record
                invoice_query = """
                INSERT INTO bill_invoices (
                    filename, page_number, invoice_number, invoice_date, irn, ack_number, eway_bill_number,
                    vendor_name, vendor_gstin, vendor_address, vendor_state, vendor_pan, vendor_phone,
                    vendor_bank_name, vendor_bank_account, vendor_bank_ifsc,
                    buyer_name, buyer_gstin, buyer_address, buyer_state,
                    ship_to_name, ship_to_address,
                    subtotal, total_cgst, total_sgst, total_igst, other_charges, round_off, total_amount, amount_in_words,
                    vehicle_number, transporter_name,
                    validation_status, validation_diff, validation_notes
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s
                )
                """

                # Reconcile the extracted numbers against each other before save.
                # Internally inconsistent bills (freight-in-GST, wrong totals) are
                # flagged 'review' so the UI can surface only the bad minority.
                # Reuse the verdict computed during extraction when present.
                validation = bill_data.get('validation') or validate_extraction(data)

                # Calculate other charges total
                other_charges_total = sum(c.get('amount', 0) or 0 for c in other_charges if c.get('description'))

                cursor.execute(invoice_query, (
                    _fit(bill_data.get('filename', ''), 255),
                    bill_data.get('page', 1),
                    _fit(header.get('invoice_number', ''), 100),
                    invoice_date,
                    _fit(header.get('irn', ''), 255),
                    _fit(header.get('ack_number', ''), 100),
                    _fit(header.get('eway_bill_number', ''), 100),
                    _fit(vendor.get('name', ''), 255),
                    _fit(vendor.get('gstin', ''), 20),
                    vendor.get('address', ''),
                    _fit(vendor.get('state', ''), 100),
                    _fit(vendor.get('pan', ''), 20),
                    _fit(vendor.get('phone', ''), 50),
                    _fit(vendor.get('bank_name', ''), 255),
                    _fit(vendor.get('bank_account', ''), 50),
                    _fit(vendor.get('bank_ifsc', ''), 20),
                    _fit(buyer.get('name', ''), 255),
                    _fit(buyer.get('gstin', ''), 20),
                    buyer.get('address', ''),
                    _fit(buyer.get('state', ''), 100),
                    _fit(ship_to.get('name', ''), 255),
                    ship_to.get('address', ''),
                    float(taxes.get('subtotal', 0) or taxes.get('taxable_amount', 0) or 0),
                    float(taxes.get('total_cgst', 0) or taxes.get('cgst_amount', 0) or 0),
                    float(taxes.get('total_sgst', 0) or taxes.get('sgst_amount', 0) or 0),
                    float(taxes.get('total_igst', 0) or taxes.get('igst_amount', 0) or 0),
                    float(other_charges_total),
                    float(taxes.get('round_off', 0) or 0),
                    float(taxes.get('total_amount', 0) or 0),
                    taxes.get('amount_in_words', ''),
                    _fit(transport.get('vehicle_number', ''), 50),
                    _fit(transport.get('transporter_name', ''), 255),
                    validation['status'],
                    validation['diff'],
                    notes_from_result(validation)
                ))

                invoice_id = cursor.lastrowid

                # Insert line items
                if line_items:
                    line_item_query = """
                    INSERT INTO bill_line_items (
                        invoice_id, sl_no, description, hsn_sac_code, quantity, uom,
                        rate_per_unit, discount_percent, discount_amount, taxable_value,
                        cgst_rate, cgst_amount, sgst_rate, sgst_amount, igst_rate, igst_amount, amount
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """

                    for item in line_items:
                        if item.get('description'):  # Only insert if has description
                            cursor.execute(line_item_query, (
                                invoice_id,
                                item.get('sl_no', 0),
                                item.get('description', ''),
                                _fit(item.get('hsn_sac_code', '') or item.get('hsn_code', ''), 20),
                                float(item.get('quantity', 0) or 0),
                                _fit(item.get('uom', ''), 20),
                                float(item.get('rate_per_unit', 0) or item.get('rate', 0) or 0),
                                float(item.get('discount_percent', 0) or 0),
                                float(item.get('discount_amount', 0) or 0),
                                float(item.get('taxable_value', 0) or 0),
                                float(item.get('cgst_rate', 0) or 0),
                                float(item.get('cgst_amount', 0) or 0),
                                float(item.get('sgst_rate', 0) or 0),
                                float(item.get('sgst_amount', 0) or 0),
                                float(item.get('igst_rate', 0) or 0),
                                float(item.get('igst_amount', 0) or 0),
                                float(item.get('amount', 0) or 0)
                            ))

                # Seed the unsplit default allocation for the new bill so it
                # is immediately visible to allocation-based per-project reads.
                self._resync_default_allocation(cursor, invoice_id)

                conn.commit()
                cursor.close()

                print(f"[+] Saved bill to DB: Invoice #{header.get('invoice_number', 'N/A')} (ID: {invoice_id})")
                return True, invoice_id, None

        except mysql.connector.IntegrityError as e:
            if e.errno == 1062:  # Duplicate key
                print(f"[!] Duplicate bill: {header.get('invoice_number', '')}")
                return False, None, "Duplicate invoice"
            return False, None, str(e)
        except Exception as e:
            print(f"[!] Error saving bill: {e}")
            import traceback
            traceback.print_exc()
            return False, None, str(e)

    def get_all_bills(self, limit: int = 100, offset: int = 0, projects: list = None,
                       date_from: str = None, date_to: str = None,
                       added_from: str = None, added_to: str = None) -> List[Dict]:
        """Get all bills from database with pagination and optional project/date filters.

        Reads from the allocation ledger so a split bill contributes one row
        PER project it is allocated to, each carrying that project's share
        (aliased back onto subtotal / total_cgst / total_amount so the response
        shape is unchanged). An unsplit bill has a single allocation, so this is
        identical to the old whole-bill row. `allocation_count` lets the UI flag
        split bills; `project` is the allocation's project.
        """
        query = """
        SELECT
            bi.id, bi.filename, bi.page_number, bi.invoice_number, bi.invoice_date,
            bi.vendor_name, bi.vendor_gstin, bi.buyer_name, bi.buyer_gstin,
            a.alloc_taxable as subtotal, a.alloc_cgst as total_cgst,
            a.alloc_sgst as total_sgst, a.alloc_igst as total_igst,
            a.alloc_total as total_amount,
            bi.vehicle_number, bi.eway_bill_number, bi.irn,
            a.project as project, bi.created_at,
            bi.validation_status, bi.validation_diff, bi.validation_notes,
            a.id as allocation_id, a.seq as allocation_seq,
            (SELECT COUNT(*) FROM bill_line_items bli WHERE bli.invoice_id = bi.id) as line_item_count,
            (SELECT COUNT(*) FROM bill_project_allocations a2 WHERE a2.invoice_id = bi.id) as allocation_count
        FROM bill_project_allocations a
        JOIN bill_invoices bi ON bi.id = a.invoice_id
        WHERE 1=1
        """
        params = []

        if projects:
            placeholders = ','.join(['%s'] * len(projects))
            query += f" AND a.project IN ({placeholders})"
            params.extend(projects)

        if date_from:
            query += " AND bi.invoice_date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND bi.invoice_date <= %s"
            params.append(date_to)

        if added_from:
            query += " AND DATE(bi.created_at) >= %s"
            params.append(added_from)

        if added_to:
            query += " AND DATE(bi.created_at) <= %s"
            params.append(added_to)

        query += """
        ORDER BY bi.invoice_date DESC, bi.created_at DESC, a.seq
        LIMIT %s OFFSET %s
        """
        params.extend([limit, offset])

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(query, tuple(params))
                results = cursor.fetchall()
                cursor.close()

                # Convert date objects and Decimals for JSON serialization
                for row in results:
                    if row.get('invoice_date'):
                        row['invoice_date'] = row['invoice_date'].strftime('%d-%m-%Y')
                    if row.get('created_at'):
                        row['created_at'] = row['created_at'].strftime('%Y-%m-%d %H:%M:%S')
                    # Convert Decimal fields to float
                    for key, val in row.items():
                        if isinstance(val, DecimalType):
                            row[key] = float(val)

                return results
        except Exception as e:
            print(f"[!] Error fetching bills: {e}")
            return []

    def get_bill_detail(self, invoice_id: int) -> Optional[Dict]:
        """Get full bill detail including line items"""
        try:
            with self.get_connection() as conn:
                # Get invoice
                cursor = conn.cursor(dictionary=True)
                cursor.execute("SELECT * FROM bill_invoices WHERE id = %s", (invoice_id,))
                invoice = cursor.fetchone()

                if not invoice:
                    cursor.close()
                    return None

                # Convert dates and Decimals
                if invoice.get('invoice_date'):
                    invoice['invoice_date'] = invoice['invoice_date'].strftime('%d-%m-%Y')
                if invoice.get('created_at'):
                    invoice['created_at'] = invoice['created_at'].strftime('%Y-%m-%d %H:%M:%S')
                if invoice.get('updated_at'):
                    invoice['updated_at'] = invoice['updated_at'].strftime('%Y-%m-%d %H:%M:%S')
                for key, val in invoice.items():
                    if isinstance(val, DecimalType):
                        invoice[key] = float(val)

                # Get line items
                cursor.execute("""
                    SELECT * FROM bill_line_items WHERE invoice_id = %s ORDER BY sl_no
                """, (invoice_id,))
                line_items = cursor.fetchall()
                cursor.close()

                # Convert decimals to floats for JSON
                for item in line_items:
                    for key in ['quantity', 'rate_per_unit', 'discount_percent', 'discount_amount',
                               'taxable_value', 'cgst_rate', 'cgst_amount', 'sgst_rate', 'sgst_amount',
                               'igst_rate', 'igst_amount', 'amount']:
                        if item.get(key) is not None:
                            item[key] = float(item[key])

                invoice['line_items'] = line_items
                return invoice

        except Exception as e:
            print(f"[!] Error fetching bill detail: {e}")
            return None

    def delete_bill(self, invoice_id: int) -> bool:
        """Delete a bill, its line items, and its project allocations.

        Allocations are removed explicitly (belt-and-suspenders) so a deleted
        bill leaves no orphan shares even if the ON DELETE CASCADE FK could not
        be created on the target MySQL.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False
                cursor.execute(
                    "DELETE FROM bill_project_allocations WHERE invoice_id = %s",
                    (invoice_id,)
                )
                cursor.execute("DELETE FROM bill_line_items WHERE invoice_id = %s", (invoice_id,))
                cursor.execute("DELETE FROM bill_invoices WHERE id = %s", (invoice_id,))
                conn.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error deleting bill {invoice_id}: {e}")
            return False

    def update_bill_project(self, invoice_id: int, project: str) -> bool:
        """Tag a bill with a single project — which also UN-SPLITS it.

        Assigning one project means the whole bill belongs to that project, so
        this collapses any existing split back to exactly one allocation
        carrying the full bill on the new project. (To divide a bill across
        projects, use set_bill_allocations via the split endpoint instead.)
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False
                cursor.execute(
                    "UPDATE bill_invoices SET project = %s WHERE id = %s",
                    (project if project else None, invoice_id)
                )
                # Force a single full-bill allocation on the new project,
                # replacing whatever (split or not) was there before.
                cursor.execute(
                    "DELETE FROM bill_project_allocations WHERE invoice_id = %s",
                    (invoice_id,)
                )
                cursor.execute(
                    """
                    INSERT INTO bill_project_allocations
                        (invoice_id, seq, project,
                         alloc_taxable, alloc_cgst, alloc_sgst, alloc_igst, alloc_total)
                    SELECT id, 1, project,
                           COALESCE(subtotal, 0), COALESCE(total_cgst, 0),
                           COALESCE(total_sgst, 0), COALESCE(total_igst, 0),
                           COALESCE(total_amount, 0)
                    FROM bill_invoices WHERE id = %s
                    """,
                    (invoice_id,)
                )
                conn.commit()
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error updating bill project for {invoice_id}: {e}")
            return False

    def set_bill_allocations(self, invoice_id: int, allocations: List[Dict]) -> Tuple[bool, Optional[str]]:
        """Replace a bill's project allocations (the split write path).

        allocations: list of dicts with keys project, alloc_taxable, alloc_cgst,
        alloc_sgst, alloc_igst, alloc_total (as produced by
        helpers.bill_split.compute_split_allocations). Written seq 1..N in order.

        Sets bill_invoices.project to the MULTIPLE sentinel when there is more
        than one allocation, or to the single project otherwise. Per-project
        money is always read from the ledger, so the sentinel only affects
        legacy/display readers. Returns (ok, error).
        """
        from helpers.bill_split import MULTI_PROJECT_TAG

        if not allocations:
            return False, "No allocations provided."

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False

                cursor.execute(
                    "SELECT id FROM bill_invoices WHERE id = %s", (invoice_id,)
                )
                if cursor.fetchone() is None:
                    cursor.close()
                    return False, "Bill not found."

                cursor.execute(
                    "DELETE FROM bill_project_allocations WHERE invoice_id = %s",
                    (invoice_id,)
                )
                insert_sql = """
                    INSERT INTO bill_project_allocations
                        (invoice_id, seq, project,
                         alloc_taxable, alloc_cgst, alloc_sgst, alloc_igst, alloc_total)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """
                for i, a in enumerate(allocations, start=1):
                    cursor.execute(insert_sql, (
                        invoice_id, i, a['project'],
                        float(a.get('alloc_taxable', 0) or 0),
                        float(a.get('alloc_cgst', 0) or 0),
                        float(a.get('alloc_sgst', 0) or 0),
                        float(a.get('alloc_igst', 0) or 0),
                        float(a.get('alloc_total', 0) or 0),
                    ))

                if len(allocations) > 1:
                    bill_project = MULTI_PROJECT_TAG
                else:
                    bill_project = allocations[0]['project'] or None
                cursor.execute(
                    "UPDATE bill_invoices SET project = %s WHERE id = %s",
                    (bill_project, invoice_id)
                )

                conn.commit()
                cursor.close()
                return True, None
        except Exception as e:
            print(f"[!] Error setting allocations for bill {invoice_id}: {e}")
            return False, str(e)

    def get_bill_allocations(self, invoice_id: int) -> List[Dict]:
        """Return a bill's allocation rows (seq, project, alloc_* money), ordered
        by seq. One row for an unsplit bill, N for a split one."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, seq, project, alloc_taxable, alloc_cgst, alloc_sgst, "
                    "alloc_igst, alloc_total FROM bill_project_allocations "
                    "WHERE invoice_id = %s ORDER BY seq",
                    (invoice_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                for r in rows:
                    for k, v in r.items():
                        if isinstance(v, DecimalType):
                            r[k] = float(v)
                return rows
        except Exception as e:
            print(f"[!] Error fetching allocations for bill {invoice_id}: {e}")
            return []

    # ------------------------------------------------------------------
    # Purchase-bill project allocations (per-project split ledger)
    # ------------------------------------------------------------------
    # A purchase bill can be split across several projects. Rather than
    # multiplying the bill row (which would break its invoice-number unique
    # key, file identity and dedup), the split is recorded as allocation rows
    # in bill_project_allocations whose alloc_* columns sum EXACTLY to the
    # bill's own subtotal / GST / total_amount. An unsplit bill is the
    # degenerate one-allocation case (the whole bill on one project), so every
    # per-project consumer can read allocations uniformly.

    def ensure_bill_allocations_table(self):
        """Additive, idempotent migration: create bill_project_allocations.

        Safe to run repeatedly. The ON DELETE CASCADE FK is best-effort — if
        the id column types don't line up on the target MySQL it is skipped
        with a note (the delete path also removes allocations in app code).
        """
        # The alloc_* money columns mirror bill_invoices exactly (subtotal,
        # total_cgst, total_sgst, total_igst, total_amount) so every per-project
        # consumer is a drop-in column swap and each column sums back to the
        # bill's own total to the paisa. Combined GST is derived as
        # alloc_cgst + alloc_sgst + alloc_igst (no redundant column to drift).
        create_sql = """
        CREATE TABLE IF NOT EXISTS bill_project_allocations (
            id INT AUTO_INCREMENT PRIMARY KEY,
            invoice_id INT NOT NULL,
            seq INT NOT NULL DEFAULT 1,
            project VARCHAR(255) NULL,
            alloc_taxable DECIMAL(12,2) NOT NULL DEFAULT 0,
            alloc_cgst DECIMAL(12,2) NOT NULL DEFAULT 0,
            alloc_sgst DECIMAL(12,2) NOT NULL DEFAULT 0,
            alloc_igst DECIMAL(12,2) NOT NULL DEFAULT 0,
            alloc_total DECIMAL(12,2) NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            UNIQUE KEY uk_bill_alloc_invoice_seq (invoice_id, seq),
            INDEX idx_bill_alloc_project (project)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(create_sql)
                # Add the ON DELETE CASCADE FK once, only if absent.
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'bill_project_allocations' "
                    "AND CONSTRAINT_NAME = 'fk_bill_alloc_invoice'"
                )
                if cursor.fetchone()[0] == 0:
                    try:
                        cursor.execute(
                            "ALTER TABLE bill_project_allocations "
                            "ADD CONSTRAINT fk_bill_alloc_invoice "
                            "FOREIGN KEY (invoice_id) REFERENCES bill_invoices(id) "
                            "ON DELETE CASCADE"
                        )
                    except Exception as fk_err:
                        print(f"[i] bill_project_allocations FK not added "
                              f"({fk_err}); app-level cascade covers deletes")
                conn.commit()
                cursor.close()
                print("[+] bill_project_allocations table ensured")
                return True
        except Exception as e:
            print(f"[!] Error ensuring bill_project_allocations table: {e}")
            return False

    def backfill_bill_allocations(self):
        """Seed the unsplit default for any bill that has no allocation yet:
        one allocation carrying the whole bill (subtotal / GST / total_amount)
        on the bill's current project.

        Idempotent — only bills with zero allocation rows are seeded, so
        re-running never duplicates rows or disturbs already-split bills.
        Returns the number of bills seeded, or -1 on error.
        """
        # INSERT IGNORE + the (invoice_id, seq) unique key make this safe under
        # concurrent workers booting at once: whichever worker inserts a bill's
        # seq=1 default first wins; the other's duplicate is skipped, never
        # doubled.
        insert_sql = """
        INSERT IGNORE INTO bill_project_allocations
            (invoice_id, seq, project,
             alloc_taxable, alloc_cgst, alloc_sgst, alloc_igst, alloc_total)
        SELECT b.id, 1, b.project,
               COALESCE(b.subtotal, 0),
               COALESCE(b.total_cgst, 0),
               COALESCE(b.total_sgst, 0),
               COALESCE(b.total_igst, 0),
               COALESCE(b.total_amount, 0)
        FROM bill_invoices b
        LEFT JOIN bill_project_allocations a ON a.invoice_id = b.id
        WHERE a.id IS NULL
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(insert_sql)
                seeded = cursor.rowcount
                conn.commit()
                cursor.close()
                print(f"[+] Backfilled allocations for {seeded} bill(s)")
                return seeded
        except Exception as e:
            print(f"[!] Error backfilling bill allocations: {e}")
            return -1

    def verify_bill_allocations(self, tolerance: float = 0.01) -> Dict:
        """Reliability check for the split ledger. Every bill must have at
        least one allocation, and its alloc_* columns must sum to the bill's
        own subtotal / GST / total_amount within `tolerance` rupees.

        Returns {bills_total, bills_with_allocations, bills_missing_allocations,
        mismatches: [...]}. `mismatches` is empty after a clean backfill.
        """
        result = {
            'bills_total': 0,
            'bills_with_allocations': 0,
            'bills_missing_allocations': 0,
            'mismatches': [],
        }
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute("SELECT COUNT(*) AS c FROM bill_invoices")
                result['bills_total'] = int((cursor.fetchone() or {}).get('c') or 0)

                cursor.execute(
                    """
                    SELECT b.id AS invoice_id, b.invoice_number,
                           COALESCE(b.total_amount, 0) AS bill_total,
                           COALESCE(b.subtotal, 0) AS bill_taxable,
                           COALESCE(b.total_cgst, 0) + COALESCE(b.total_sgst, 0)
                               + COALESCE(b.total_igst, 0) AS bill_gst,
                           COUNT(a.id) AS alloc_count,
                           COALESCE(SUM(a.alloc_total), 0) AS sum_total,
                           COALESCE(SUM(a.alloc_taxable), 0) AS sum_taxable,
                           COALESCE(SUM(a.alloc_cgst), 0) + COALESCE(SUM(a.alloc_sgst), 0)
                               + COALESCE(SUM(a.alloc_igst), 0) AS sum_gst
                    FROM bill_invoices b
                    LEFT JOIN bill_project_allocations a ON a.invoice_id = b.id
                    GROUP BY b.id
                    """
                )
                for row in cursor.fetchall():
                    if int(row['alloc_count']) == 0:
                        result['bills_missing_allocations'] += 1
                        result['mismatches'].append({
                            'invoice_id': row['invoice_id'],
                            'invoice_number': row['invoice_number'],
                            'reason': 'no allocations',
                        })
                        continue
                    result['bills_with_allocations'] += 1
                    d_total = abs(float(row['sum_total']) - float(row['bill_total']))
                    d_tax = abs(float(row['sum_taxable']) - float(row['bill_taxable']))
                    d_gst = abs(float(row['sum_gst']) - float(row['bill_gst']))
                    if d_total > tolerance or d_tax > tolerance or d_gst > tolerance:
                        result['mismatches'].append({
                            'invoice_id': row['invoice_id'],
                            'invoice_number': row['invoice_number'],
                            'diff_total': round(d_total, 2),
                            'diff_taxable': round(d_tax, 2),
                            'diff_gst': round(d_gst, 2),
                        })
                cursor.close()
        except Exception as e:
            print(f"[!] Error verifying bill allocations: {e}")
            result['error'] = str(e)
        return result

    def _resync_default_allocation(self, cursor, invoice_id):
        """Keep the single default allocation in lock-step with an UNSPLIT bill.

        Called INSIDE the bill insert/update transactions using the caller's
        cursor — it never opens a connection, commits, or runs DDL.

        - Split bill (more than one allocation): NO-OP. Allocations are
          authoritative there and are owned by the split endpoint.
        - Unsplit bill (zero or one allocation): (re)writes exactly one
          allocation mirroring the bill's current project + money columns, so
          allocation-based reads always match a freshly saved / tagged / edited
          bill.
        """
        cursor.execute(
            "SELECT COUNT(*) FROM bill_project_allocations WHERE invoice_id = %s",
            (invoice_id,)
        )
        row = cursor.fetchone()
        # Works for both plain and dictionary cursors.
        count = list(row.values())[0] if isinstance(row, dict) else row[0]
        if count and int(count) > 1:
            return  # split bill — leave its allocations untouched
        cursor.execute(
            "DELETE FROM bill_project_allocations WHERE invoice_id = %s",
            (invoice_id,)
        )
        cursor.execute(
            """
            INSERT INTO bill_project_allocations
                (invoice_id, seq, project,
                 alloc_taxable, alloc_cgst, alloc_sgst, alloc_igst, alloc_total)
            SELECT id, 1, project,
                   COALESCE(subtotal, 0), COALESCE(total_cgst, 0),
                   COALESCE(total_sgst, 0), COALESCE(total_igst, 0),
                   COALESCE(total_amount, 0)
            FROM bill_invoices WHERE id = %s
            """,
            (invoice_id,)
        )

    def get_unique_projects(self) -> List[str]:
        """Get all unique project names from bills"""
        query = """
        SELECT DISTINCT project FROM bill_invoices
        WHERE project IS NOT NULL AND project != ''
        ORDER BY project
        """
        try:
            results = self.fetch_all(query)
            return [row[0] for row in results if row[0]]
        except Exception as e:
            print(f"[!] Error fetching unique projects: {e}")
            return []

    def get_bill_count(self, projects: list = None, date_from: str = None, date_to: str = None,
                        added_from: str = None, added_to: str = None) -> int:
        """Count stored-bill rows for pagination, matching get_all_bills.

        Counts allocation rows (one per project a bill is split to) so the count
        lines up with the rows get_all_bills returns. Unsplit bills = 1 row each,
        identical to the old whole-bill count.
        """
        query = (
            "SELECT COUNT(*) FROM bill_project_allocations a "
            "JOIN bill_invoices bi ON bi.id = a.invoice_id WHERE 1=1"
        )
        params = []

        if projects:
            placeholders = ','.join(['%s'] * len(projects))
            query += f" AND a.project IN ({placeholders})"
            params.extend(projects)

        if date_from:
            query += " AND bi.invoice_date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND bi.invoice_date <= %s"
            params.append(date_to)

        if added_from:
            query += " AND DATE(bi.created_at) >= %s"
            params.append(added_from)

        if added_to:
            query += " AND DATE(bi.created_at) <= %s"
            params.append(added_to)

        result = self.fetch_all(query, tuple(params) if params else None)
        return result[0][0] if result else 0

    def check_duplicate_invoice(self, invoice_number: str, vendor_name: str = None) -> Optional[Dict]:
        """
        Check if a bill with the given invoice number already exists.

        The same invoice number can legitimately be reused by different vendors,
        so a bill is only a duplicate when BOTH the invoice number and the vendor
        name match an existing record. When vendor_name is omitted the check falls
        back to invoice-number-only matching (legacy behaviour).

        Args:
            invoice_number: The invoice number to check
            vendor_name: The vendor name to scope the check to (case-insensitive)

        Returns:
            Dict with existing bill details if duplicate found, None otherwise
        """
        if not invoice_number or invoice_number.strip() == '':
            return None

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                if vendor_name and vendor_name.strip():
                    cursor.execute("""
                        SELECT id, invoice_number, invoice_date, vendor_name, vendor_gstin,
                               total_amount, filename, created_at
                        FROM bill_invoices
                        WHERE invoice_number = %s
                          AND LOWER(TRIM(vendor_name)) = LOWER(TRIM(%s))
                        LIMIT 1
                    """, (invoice_number.strip(), vendor_name.strip()))
                else:
                    cursor.execute("""
                        SELECT id, invoice_number, invoice_date, vendor_name, vendor_gstin,
                               total_amount, filename, created_at
                        FROM bill_invoices
                        WHERE invoice_number = %s
                        LIMIT 1
                    """, (invoice_number.strip(),))
                result = cursor.fetchone()
                cursor.close()

                if result:
                    # Format dates for display
                    if result.get('invoice_date'):
                        result['invoice_date'] = result['invoice_date'].strftime('%d-%m-%Y')
                    if result.get('created_at'):
                        result['created_at'] = result['created_at'].strftime('%Y-%m-%d %H:%M:%S')
                    return result
                return None
        except Exception as e:
            print(f"[!] Error checking duplicate invoice: {e}")
            return None

    def get_bills_for_project_summary(self, start_date=None, end_date=None,
                                       project=None, vendor=None,
                                       page=1, per_page=15):
        """Get bills for project summary with robust project matching and pagination.

        Returns:
            Tuple of (bills_list, total_count, summary_dict)
        """
        conditions = []
        params = []

        if start_date:
            conditions.append("bi.invoice_date >= %s")
            params.append(start_date)
        if end_date:
            conditions.append("bi.invoice_date <= %s")
            params.append(end_date)

        # Project matching: strict "<id> -" prefix for canonical selections,
        # stem prefix for legacy free-text ones. Matched on the allocation's
        # project so a split bill is attributed per project.
        if project:
            proj_cond = build_project_filter_sql('a.project', project, params)
            if proj_cond:
                conditions.append(proj_cond)

        # Vendor filter: case-insensitive contains
        if vendor:
            vendors = [v.strip() for v in vendor.split(',') if v.strip()]
            if vendors:
                vendor_conditions = []
                for v in vendors:
                    vendor_conditions.append("LOWER(bi.vendor_name) LIKE %s")
                    params.append(f"%{v.lower()}%")
                conditions.append(f"({' OR '.join(vendor_conditions)})")

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        # All per-project money comes from the allocation ledger (a.alloc_*),
        # aliased back onto the bill's field names so the response is unchanged.
        # An unsplit bill = one allocation = identical to the old whole-bill row.
        base_from = ("FROM bill_project_allocations a "
                     "JOIN bill_invoices bi ON bi.id = a.invoice_id")

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)

                # Count (allocation rows matching the filter)
                count_query = f"SELECT COUNT(*) as cnt {base_from} WHERE {where_clause}"
                cursor.execute(count_query, tuple(params) if params else None)
                total = cursor.fetchone()['cnt']

                # Summary
                summary_query = f"""
                SELECT COALESCE(SUM(a.alloc_total), 0) as total_amount,
                       COALESCE(SUM(a.alloc_cgst + a.alloc_sgst + a.alloc_igst), 0) as total_gst,
                       COALESCE(SUM({alloc_kg_sql('bi', 'a')}), 0) as total_kg
                {base_from} WHERE {where_clause}
                """
                cursor.execute(summary_query, tuple(params) if params else None)
                summary_row = cursor.fetchone()
                summary = {
                    'total_amount': float(summary_row['total_amount']) if summary_row else 0,
                    'total_gst': float(summary_row['total_gst']) if summary_row else 0,
                    # Gross weight of the KG line items across every matching
                    # bill (not just this page) — helpers/material_weight.
                    'total_kg': float(summary_row['total_kg'] or 0) if summary_row else 0
                }

                # Data
                offset = (page - 1) * per_page
                data_query = f"""
                SELECT
                    bi.id, bi.invoice_number, bi.invoice_date, bi.vendor_name, bi.vendor_gstin,
                    bi.buyer_name, a.alloc_taxable as subtotal, a.alloc_cgst as total_cgst,
                    a.alloc_sgst as total_sgst, a.alloc_igst as total_igst,
                    a.alloc_total as total_amount, a.project,
                    (SELECT COUNT(*) FROM bill_line_items bli WHERE bli.invoice_id = bi.id) as line_item_count,
                    (SELECT COUNT(*) FROM bill_project_allocations a2 WHERE a2.invoice_id = bi.id) as allocation_count,
                    {alloc_kg_sql('bi', 'a')} as kg_weight
                {base_from}
                WHERE {where_clause}
                ORDER BY bi.invoice_date DESC, bi.id DESC, a.seq
                LIMIT %s OFFSET %s
                """
                data_params = list(params) + [per_page, offset]
                cursor.execute(data_query, tuple(data_params))
                rows = cursor.fetchall()
                cursor.close()

                bills = []
                for row in rows:
                    if row.get('invoice_date'):
                        row['invoice_date'] = row['invoice_date'].strftime('%d-%m-%Y')
                    for key, val in row.items():
                        if isinstance(val, DecimalType):
                            row[key] = float(val)
                    bills.append(row)

                return bills, total, summary

        except Exception as e:
            print(f"[!] Error fetching bills for project summary: {e}")
            return [], 0, {'total_amount': 0, 'total_gst': 0, 'total_kg': 0}

    def get_sales_bills_for_project_summary(self, start_date=None, end_date=None,
                                            project=None, vendor=None,
                                            page=1, per_page=15):
        """Get sales bills for project summary with robust project matching and pagination.

        Returns:
            Tuple of (bills_list, total_count, summary_dict)
        """
        conditions = []
        params = []

        if start_date:
            conditions.append("si.invoice_date >= %s")
            params.append(start_date)
        if end_date:
            conditions.append("si.invoice_date <= %s")
            params.append(end_date)

        # Project matching: strict "<id> -" prefix for canonical selections,
        # stem prefix for legacy free-text ones.
        if project:
            proj_cond = build_project_filter_sql('si.project', project, params)
            if proj_cond:
                conditions.append(proj_cond)

        # Vendor/buyer filter: case-insensitive contains
        if vendor:
            vendors = [v.strip() for v in vendor.split(',') if v.strip()]
            if vendors:
                vendor_conditions = []
                for v in vendors:
                    vendor_conditions.append("(LOWER(si.buyer_name) LIKE %s OR LOWER(si.vendor_name) LIKE %s)")
                    params.append(f"%{v.lower()}%")
                    params.append(f"%{v.lower()}%")
                conditions.append(f"({' OR '.join(vendor_conditions)})")

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)

                # Count
                count_query = f"SELECT COUNT(*) as cnt FROM sales_invoices si WHERE {where_clause}"
                cursor.execute(count_query, tuple(params) if params else None)
                total = cursor.fetchone()['cnt']

                # Summary
                summary_query = f"""
                SELECT COALESCE(SUM(si.total_amount), 0) as total_amount,
                       COALESCE(SUM(COALESCE(si.total_cgst, 0) + COALESCE(si.total_sgst, 0) + COALESCE(si.total_igst, 0)), 0) as total_gst
                FROM sales_invoices si WHERE {where_clause}
                """
                cursor.execute(summary_query, tuple(params) if params else None)
                summary_row = cursor.fetchone()
                summary = {
                    'total_amount': float(summary_row['total_amount']) if summary_row else 0,
                    'total_gst': float(summary_row['total_gst']) if summary_row else 0
                }

                # Data
                offset = (page - 1) * per_page
                data_query = f"""
                SELECT
                    si.id, si.invoice_number, si.invoice_date,
                    si.vendor_name, si.vendor_gstin,
                    si.buyer_name, si.buyer_gstin,
                    si.subtotal, si.total_cgst, si.total_sgst, si.total_igst,
                    si.total_amount, si.project,
                    COUNT(sli.id) as line_item_count
                FROM sales_invoices si
                LEFT JOIN sales_line_items sli ON si.id = sli.invoice_id
                WHERE {where_clause}
                GROUP BY si.id
                ORDER BY si.invoice_date DESC, si.id DESC
                LIMIT %s OFFSET %s
                """
                data_params = list(params) + [per_page, offset]
                cursor.execute(data_query, tuple(data_params))
                rows = cursor.fetchall()
                cursor.close()

                bills = []
                for row in rows:
                    if row.get('invoice_date'):
                        row['invoice_date'] = row['invoice_date'].strftime('%d-%m-%Y')
                    for key, val in row.items():
                        if isinstance(val, DecimalType):
                            row[key] = float(val)
                    bills.append(row)

                return bills, total, summary

        except Exception as e:
            print(f"[!] Error fetching sales bills for project summary: {e}")
            return [], 0, {'total_amount': 0, 'total_gst': 0}

    def get_bills_for_canonical_project(self, project_id: int,
                                        kind: str = 'purchase', limit: int = 300):
        """Bills tagged with one canonical registry project.

        Strict match on the canonical "<id> - <Stem>" form (what
        normalize-projects writes / proper ingestion uses).

        kind: 'purchase' (bill_invoices) or 'sales' (sales_invoices).
        Returns (rows, {'count', 'total_taxable', 'total_gst', 'total_amount'}).

        total_taxable is the pre-tax basic value; total_amount is gross. The
        three form the basic / GST / total ladder the registry modal shows.
        """
        if kind == 'sales':
            table, items_table = 'sales_invoices', 'sales_line_items'
        else:
            table, items_table = 'bill_invoices', 'bill_line_items'

        empty_summary = {'count': 0, 'total_taxable': 0.0,
                         'total_gst': 0.0, 'total_amount': 0.0, 'total_kg': 0.0}

        # Purchase bills carry a per-project split ledger: read money from the
        # allocations (a.alloc_*) so a bill split across projects contributes
        # only its share here — which flows straight into compute_project_finance
        # (this summary is its `purchase` input) with no change there. Sales
        # invoices are never split, so they read from the invoice table directly.
        if kind == 'sales':
            money_taxable = 'b.subtotal'
            money_cgst, money_sgst, money_igst = 'b.total_cgst', 'b.total_sgst', 'b.total_igst'
            money_total = 'b.total_amount'
            base_from = f"{table} b"
            proj_col = 'b.project'
            count_expr = 'COUNT(*)'
            # Sales invoices are never split across projects.
            alloc_count_expr = '1'
            # Material weight is a purchase-side measure only.
            kg_expr = '0'
        else:
            money_taxable = 'a.alloc_taxable'
            money_cgst, money_sgst, money_igst = 'a.alloc_cgst', 'a.alloc_sgst', 'a.alloc_igst'
            money_total = 'a.alloc_total'
            base_from = ("bill_project_allocations a "
                         "JOIN bill_invoices b ON b.id = a.invoice_id")
            proj_col = 'a.project'
            count_expr = 'COUNT(DISTINCT b.id)'
            # How many projects this bill is split across. A row worth less than
            # its invoice isn't a discrepancy, and the material reconciliation
            # has to be able to say so.
            alloc_count_expr = ('(SELECT COUNT(*) FROM bill_project_allocations a2 '
                                'WHERE a2.invoice_id = b.id)')
            # This project's share of the bill's KG line items — see
            # helpers/material_weight for the unit rule and the split ratio.
            kg_expr = alloc_kg_sql('b', 'a')

        money_gst = (f"COALESCE({money_cgst}, 0) + COALESCE({money_sgst}, 0) "
                     f"+ COALESCE({money_igst}, 0)")

        conds = [f"TRIM({proj_col}) LIKE %s", f"TRIM({proj_col}) LIKE %s"]
        params = [f"{project_id} -%", f"{project_id}-%"]
        where_clause = " OR ".join(conds)

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)

                cursor.execute(
                    f"SELECT {count_expr} AS cnt, "
                    f"COALESCE(SUM({money_taxable}), 0) AS total_taxable, "
                    f"COALESCE(SUM({money_total}), 0) AS total_amount, "
                    f"COALESCE(SUM({money_gst}), 0) AS total_gst, "
                    f"COALESCE(SUM({kg_expr}), 0) AS total_kg "
                    f"FROM {base_from} WHERE {where_clause}",
                    tuple(params)
                )
                agg = cursor.fetchone() or {}
                summary = {
                    'count': int(agg.get('cnt') or 0),
                    'total_taxable': float(agg.get('total_taxable') or 0),
                    'total_gst': float(agg.get('total_gst') or 0),
                    'total_amount': float(agg.get('total_amount') or 0),
                    'total_kg': float(agg.get('total_kg') or 0),
                }

                cursor.execute(
                    f"""
                    SELECT b.id, b.invoice_number, b.invoice_date,
                           b.vendor_name, b.buyer_name,
                           {money_taxable} AS subtotal,
                           {money_cgst} AS total_cgst, {money_sgst} AS total_sgst,
                           {money_igst} AS total_igst,
                           {money_total} AS total_amount, {proj_col} AS project,
                           {alloc_count_expr} AS allocation_count,
                           {kg_expr} AS kg_weight,
                           (SELECT COUNT(*) FROM {items_table} li WHERE li.invoice_id = b.id) AS line_item_count
                    FROM {base_from}
                    WHERE {where_clause}
                    ORDER BY b.invoice_date DESC, b.id DESC
                    LIMIT %s
                    """,
                    tuple(params + [limit])
                )
                rows = cursor.fetchall()
                cursor.close()

                for row in rows:
                    if row.get('invoice_date'):
                        row['invoice_date'] = row['invoice_date'].strftime('%d-%m-%Y')
                    for key, val in row.items():
                        if isinstance(val, DecimalType):
                            row[key] = float(val)
                return rows, summary
        except Exception as e:
            print(f"[!] Error fetching {kind} bills for project {project_id}: {e}")
            return [], empty_summary

    def get_bills_with_line_items_for_export(self, start_date=None, end_date=None):
        """Fetch all bills with their nested line items for Excel export.

        Returns list of bill dicts, each with a 'line_items' list containing
        full line-item detail (description, hsn_sac_code, quantity, uom,
        rate_per_unit, taxable_value, cgst_amount, sgst_amount, igst_amount, amount)
        plus bill-level tax totals. No pagination - export needs all data.
        """
        conditions = []
        params = []

        if start_date:
            conditions.append("bi.invoice_date >= %s")
            params.append(start_date)
        if end_date:
            conditions.append("bi.invoice_date <= %s")
            params.append(end_date)

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        # Read per-project shares from the allocation ledger: a split bill yields
        # one export entry PER project (grouped by allocation seq), with header
        # money = its allocated share and line-item money scaled by the same
        # ratio, so each project's export reconciles to its share. An unsplit
        # bill has one allocation with ratio 1.0 — identical to the old rows.
        query = f"""
        SELECT
            bi.id as bill_id, a.seq as alloc_seq, bi.invoice_number, bi.invoice_date,
            bi.vendor_name, bi.vendor_gstin,
            a.project as project,
            a.alloc_taxable as subtotal,
            a.alloc_cgst as total_cgst, a.alloc_sgst as total_sgst, a.alloc_igst as total_igst,
            a.alloc_total as total_amount,
            bi.total_amount as bill_total_amount,
            bli.description as item_description,
            bli.hsn_sac_code as item_hsn_sac,
            bli.quantity as item_quantity,
            bli.uom as item_uom,
            bli.rate_per_unit as item_rate,
            bli.taxable_value as item_taxable,
            bli.cgst_amount as item_cgst,
            bli.sgst_amount as item_sgst,
            bli.igst_amount as item_igst,
            bli.amount as item_amount
        FROM bill_project_allocations a
        JOIN bill_invoices bi ON bi.id = a.invoice_id
        LEFT JOIN bill_line_items bli ON bi.id = bli.invoice_id
        WHERE {where_clause}
        ORDER BY bi.id, a.seq, bli.sl_no
        """

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(query, tuple(params) if params else None)
                rows = cursor.fetchall()
                cursor.close()

                # Group flat JOIN rows by (bill_id, allocation seq): one export
                # entry per project a bill is allocated to.
                from collections import OrderedDict
                bills_map = OrderedDict()
                for row in rows:
                    key = (row['bill_id'], row['alloc_seq'])
                    if key not in bills_map:
                        inv_date = row.get('invoice_date')
                        if inv_date and hasattr(inv_date, 'strftime'):
                            inv_date = inv_date.strftime('%d-%m-%Y')
                        alloc_total = float(row['total_amount']) if row.get('total_amount') else 0
                        bill_total = float(row['bill_total_amount']) if row.get('bill_total_amount') else 0
                        ratio = (alloc_total / bill_total) if bill_total else 1.0
                        bills_map[key] = {
                            'bill_id': row['bill_id'],
                            'invoice_number': row.get('invoice_number', ''),
                            'invoice_date': inv_date,
                            'vendor_name': row.get('vendor_name', ''),
                            'vendor_gstin': row.get('vendor_gstin', ''),
                            'project': row.get('project', ''),
                            'subtotal': float(row['subtotal']) if row.get('subtotal') else 0,
                            'total_cgst': float(row['total_cgst']) if row.get('total_cgst') else 0,
                            'total_sgst': float(row['total_sgst']) if row.get('total_sgst') else 0,
                            'total_igst': float(row['total_igst']) if row.get('total_igst') else 0,
                            'total_amount': alloc_total,
                            'bill_total_amount': bill_total,
                            '_ratio': ratio,
                            'line_items': []
                        }
                    # Add line item if present, scaling money columns by the
                    # allocation ratio so a split bill's per-project lines sum to
                    # its share (quantity/rate stay the physical, full-bill values).
                    if row.get('item_description'):
                        r = bills_map[key]['_ratio']
                        bills_map[key]['line_items'].append({
                            'description': row['item_description'],
                            'hsn_sac_code': row.get('item_hsn_sac', ''),
                            'quantity': float(row['item_quantity']) if row.get('item_quantity') else 0,
                            'uom': row.get('item_uom', ''),
                            'rate_per_unit': float(row['item_rate']) if row.get('item_rate') else 0,
                            'taxable_value': (float(row['item_taxable']) if row.get('item_taxable') else 0) * r,
                            'cgst_amount': (float(row['item_cgst']) if row.get('item_cgst') else 0) * r,
                            'sgst_amount': (float(row['item_sgst']) if row.get('item_sgst') else 0) * r,
                            'igst_amount': (float(row['item_igst']) if row.get('item_igst') else 0) * r,
                            'amount': (float(row['item_amount']) if row.get('item_amount') else 0) * r
                        })

                # Enrich each entry with split context so the export can label
                # a split bill's block (share %, and the other projects it went
                # to). allocation_count == 1 means an ordinary, unsplit bill.
                from collections import defaultdict
                by_bill = defaultdict(list)
                for entry in bills_map.values():
                    by_bill[entry['bill_id']].append(entry)
                for entries in by_bill.values():
                    count = len(entries)
                    for entry in entries:
                        entry['allocation_count'] = count
                        entry['share_ratio'] = entry.pop('_ratio', 1.0)
                        entry['other_projects'] = [
                            e['project'] for e in entries
                            if e is not entry and e.get('project')
                        ]
                return list(bills_map.values())

        except Exception as e:
            print(f"[!] Error fetching bills with line items for export: {e}")
            return []

    def get_sales_bills_with_line_items_for_export(self, start_date=None, end_date=None):
        """Fetch all sales bills with their nested line items for Excel export.

        Same structure as get_bills_with_line_items_for_export but targets
        sales_invoices / sales_line_items. Returns buyer_name/buyer_gstin.
        """
        conditions = []
        params = []

        if start_date:
            conditions.append("si.invoice_date >= %s")
            params.append(start_date)
        if end_date:
            conditions.append("si.invoice_date <= %s")
            params.append(end_date)

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        query = f"""
        SELECT
            si.id as bill_id, si.invoice_number, si.invoice_date,
            si.buyer_name, si.buyer_gstin,
            si.vendor_name, si.vendor_gstin,
            si.project, si.subtotal,
            si.total_cgst, si.total_sgst, si.total_igst,
            si.total_amount,
            sli.description as item_description,
            sli.hsn_sac_code as item_hsn_sac,
            sli.quantity as item_quantity,
            sli.uom as item_uom,
            sli.rate_per_unit as item_rate,
            sli.taxable_value as item_taxable,
            sli.cgst_amount as item_cgst,
            sli.sgst_amount as item_sgst,
            sli.igst_amount as item_igst,
            sli.amount as item_amount
        FROM sales_invoices si
        LEFT JOIN sales_line_items sli ON si.id = sli.invoice_id
        WHERE {where_clause}
        ORDER BY si.id, sli.sl_no
        """

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(query, tuple(params) if params else None)
                rows = cursor.fetchall()
                cursor.close()

                from collections import OrderedDict
                bills_map = OrderedDict()
                for row in rows:
                    bid = row['bill_id']
                    if bid not in bills_map:
                        inv_date = row.get('invoice_date')
                        if inv_date and hasattr(inv_date, 'strftime'):
                            inv_date = inv_date.strftime('%d-%m-%Y')
                        bills_map[bid] = {
                            'bill_id': bid,
                            'invoice_number': row.get('invoice_number', ''),
                            'invoice_date': inv_date,
                            'buyer_name': row.get('buyer_name', ''),
                            'buyer_gstin': row.get('buyer_gstin', ''),
                            'vendor_name': row.get('vendor_name', ''),
                            'vendor_gstin': row.get('vendor_gstin', ''),
                            'project': row.get('project', ''),
                            'subtotal': float(row['subtotal']) if row.get('subtotal') else 0,
                            'total_cgst': float(row['total_cgst']) if row.get('total_cgst') else 0,
                            'total_sgst': float(row['total_sgst']) if row.get('total_sgst') else 0,
                            'total_igst': float(row['total_igst']) if row.get('total_igst') else 0,
                            'total_amount': float(row['total_amount']) if row.get('total_amount') else 0,
                            'line_items': []
                        }
                    if row.get('item_description'):
                        bills_map[bid]['line_items'].append({
                            'description': row['item_description'],
                            'hsn_sac_code': row.get('item_hsn_sac', ''),
                            'quantity': float(row['item_quantity']) if row.get('item_quantity') else 0,
                            'uom': row.get('item_uom', ''),
                            'rate_per_unit': float(row['item_rate']) if row.get('item_rate') else 0,
                            'taxable_value': float(row['item_taxable']) if row.get('item_taxable') else 0,
                            'cgst_amount': float(row['item_cgst']) if row.get('item_cgst') else 0,
                            'sgst_amount': float(row['item_sgst']) if row.get('item_sgst') else 0,
                            'igst_amount': float(row['item_igst']) if row.get('item_igst') else 0,
                            'amount': float(row['item_amount']) if row.get('item_amount') else 0
                        })

                return list(bills_map.values())

        except Exception as e:
            print(f"[!] Error fetching sales bills with line items for export: {e}")
            return []

    # ========================================================================
    # SALES BILLS DATABASE METHODS
    # ========================================================================

    def ensure_sales_tables(self):
        """Create sales_invoices and sales_line_items tables if they don't exist"""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()

                cursor.execute("""
                CREATE TABLE IF NOT EXISTS sales_invoices (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    filename VARCHAR(255),
                    page_number INT DEFAULT 1,
                    invoice_number VARCHAR(100),
                    invoice_date DATE,
                    irn VARCHAR(255),
                    ack_number VARCHAR(100),
                    eway_bill_number VARCHAR(100),
                    vendor_name VARCHAR(255),
                    vendor_gstin VARCHAR(20),
                    vendor_address TEXT,
                    vendor_state VARCHAR(100),
                    vendor_pan VARCHAR(20),
                    vendor_phone VARCHAR(50),
                    vendor_bank_name VARCHAR(255),
                    vendor_bank_account VARCHAR(50),
                    vendor_bank_ifsc VARCHAR(20),
                    buyer_name VARCHAR(255),
                    buyer_gstin VARCHAR(20),
                    buyer_address TEXT,
                    buyer_state VARCHAR(100),
                    ship_to_name VARCHAR(255),
                    ship_to_address TEXT,
                    subtotal DECIMAL(15, 2) DEFAULT 0,
                    total_cgst DECIMAL(15, 2) DEFAULT 0,
                    total_sgst DECIMAL(15, 2) DEFAULT 0,
                    total_igst DECIMAL(15, 2) DEFAULT 0,
                    other_charges DECIMAL(15, 2) DEFAULT 0,
                    round_off DECIMAL(10, 2) DEFAULT 0,
                    total_amount DECIMAL(15, 2) DEFAULT 0,
                    amount_in_words TEXT,
                    vehicle_number VARCHAR(50),
                    transporter_name VARCHAR(255),
                    project VARCHAR(255),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)

                cursor.execute("""
                CREATE TABLE IF NOT EXISTS sales_line_items (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    invoice_id INT NOT NULL,
                    sl_no INT DEFAULT 0,
                    description TEXT,
                    hsn_sac_code VARCHAR(20),
                    quantity DECIMAL(15, 3) DEFAULT 0,
                    uom VARCHAR(20),
                    rate_per_unit DECIMAL(15, 2) DEFAULT 0,
                    discount_percent DECIMAL(5, 2) DEFAULT 0,
                    discount_amount DECIMAL(15, 2) DEFAULT 0,
                    taxable_value DECIMAL(15, 2) DEFAULT 0,
                    cgst_rate DECIMAL(5, 2) DEFAULT 0,
                    cgst_amount DECIMAL(15, 2) DEFAULT 0,
                    sgst_rate DECIMAL(5, 2) DEFAULT 0,
                    sgst_amount DECIMAL(15, 2) DEFAULT 0,
                    igst_rate DECIMAL(5, 2) DEFAULT 0,
                    igst_amount DECIMAL(15, 2) DEFAULT 0,
                    amount DECIMAL(15, 2) DEFAULT 0,
                    FOREIGN KEY (invoice_id) REFERENCES sales_invoices(id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)

                cursor.close()
                print("[+] Sales tables ensured")
                return True
        except Exception as e:
            print(f"[!] Error ensuring sales tables: {e}")
            return False

    def ensure_validation_columns(self):
        """Additive migration: add the reconciliation/validation columns to
        bill_invoices and sales_invoices. Safe on existing rows — they default
        to 'review' until re-checked by the validator or the C1 batch script.

        - validation_status ENUM('ok','review')  whether the numbers reconcile
        - validation_diff   DECIMAL(12,2)         signed header-identity gap (INR)
        - validation_notes  TEXT                  human-readable failure list
        - validation_reviewed_note TEXT           auditor's reason when they
                                                  manually mark a flagged bill OK
        """
        specs = [
            ("validation_status",
             "ALTER TABLE {t} ADD COLUMN validation_status "
             "ENUM('ok','review') DEFAULT 'review' AFTER total_amount"),
            ("validation_diff",
             "ALTER TABLE {t} ADD COLUMN validation_diff "
             "DECIMAL(12,2) DEFAULT 0 AFTER validation_status"),
            ("validation_notes",
             "ALTER TABLE {t} ADD COLUMN validation_notes "
             "TEXT AFTER validation_diff"),
            ("validation_reviewed_note",
             "ALTER TABLE {t} ADD COLUMN validation_reviewed_note "
             "TEXT AFTER validation_notes"),
        ]
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                for table in ('bill_invoices', 'sales_invoices'):
                    for column, alter_sql in specs:
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                            "AND COLUMN_NAME = %s",
                            (table, column)
                        )
                        if cursor.fetchone()[0] == 0:
                            cursor.execute(alter_sql.format(t=table))
                    # Upgrade the status ENUM to allow a sticky manual 'approved'
                    # verdict (user-confirmed despite the auto-reconciliation flag).
                    # Idempotent: only runs when 'approved' isn't already allowed.
                    cursor.execute(
                        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                        "AND COLUMN_NAME = 'validation_status'",
                        (table,)
                    )
                    row = cursor.fetchone()
                    if row and 'approved' not in (row[0] or ''):
                        cursor.execute(
                            f"ALTER TABLE {table} MODIFY COLUMN validation_status "
                            f"ENUM('ok','review','approved') DEFAULT 'review'"
                        )
                cursor.close()
                print("[+] Validation columns ensured")
                return True
        except Exception as e:
            print(f"[!] Error ensuring validation columns: {e}")
            return False

    def ensure_category_source_columns(self):
        """Additive migration: record where each row's category came from.

        Without this, the memory cannot tell a person's ruling from its own
        earlier guess, and would learn from itself — the one failure mode that
        makes a system like this drift quietly instead of visibly.

        - category_source     'manual' | 'learned' | 'suggested' | 'keyword' | 'credit'
        - category_confidence the score behind a learned/suggested answer
        - category_note       the one-line explanation shown in the dashboard

        Existing rows stay NULL, which is read as "predates the memory". They
        are still learned from: the tables are heavily hand-curated, so a
        settled category on an old row is the user's, not the parser's.
        """
        specs = [
            ("category_source",
             "ALTER TABLE {t} ADD COLUMN category_source "
             "VARCHAR(16) NULL AFTER code"),
            ("category_confidence",
             "ALTER TABLE {t} ADD COLUMN category_confidence "
             "DECIMAL(4,3) NULL AFTER category_source"),
            ("category_note",
             "ALTER TABLE {t} ADD COLUMN category_note "
             "VARCHAR(255) NULL AFTER category_confidence"),
        ]
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                for bank_code in BANK_CONFIG:
                    table = self.get_table_name(bank_code)
                    for column, alter_sql in specs:
                        cursor.execute(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                            "AND COLUMN_NAME = %s",
                            (table, column)
                        )
                        if cursor.fetchone()[0] == 0:
                            cursor.execute(alter_sql.format(t=table))
                cursor.close()
                print("[+] Category source columns ensured")
                return True
        except Exception as e:
            print(f"[!] Error ensuring category source columns: {e}")
            return False

    def revalidate_existing_bills(self) -> Dict:
        """Server-side Tier-1 re-check: run the reconciliation over every stored
        bill (purchase + sales) and write the verdict back into the validation
        columns. The in-app equivalent of validate_existing_bills.py, so the
        review queue can be populated without any external script.

        Returns a summary dict: {purchase: {total, review}, sales: {...}}.
        """
        self.ensure_validation_columns()
        summary = {}
        for kind, inv_t, li_t in (
            ('purchase', 'bill_invoices', 'bill_line_items'),
            ('sales', 'sales_invoices', 'sales_line_items'),
        ):
            total = review = 0
            try:
                with self.get_connection() as conn:
                    cursor = conn.cursor(dictionary=True)
                    cursor.execute(f"SELECT * FROM {inv_t}")
                    invoices = cursor.fetchall()
                    cursor.execute(f"SELECT * FROM {li_t} ORDER BY invoice_id, sl_no")
                    line_rows = cursor.fetchall()

                    by_invoice = {}
                    for li in line_rows:
                        by_invoice.setdefault(li['invoice_id'], []).append(li)

                    upd = cursor  # reuse same cursor/connection for the writes
                    for inv in invoices:
                        total += 1
                        # Manual approval is sticky — never overwrite it on a
                        # bulk re-check, so the user's decision survives.
                        if inv.get('validation_status') == 'approved':
                            continue
                        v = validate_db_row(inv, by_invoice.get(inv['id'], []))
                        if v['status'] == 'review':
                            review += 1
                        upd.execute(
                            f"UPDATE {inv_t} SET validation_status=%s, "
                            f"validation_diff=%s, validation_notes=%s WHERE id=%s",
                            (v['status'], v['diff'], notes_from_result(v), inv['id'])
                        )
                    conn.commit()
                    cursor.close()
            except Exception as e:
                print(f"[!] revalidate {kind} error: {e}")
            summary[kind] = {'total': total, 'review': review}
        print(f"[+] Revalidated existing bills: {summary}")
        return summary

    def get_invoice_with_items(self, invoice_id: int, kind: str = 'purchase'):
        """Fetch one invoice row plus its line items for either ledger, with
        Decimals coerced to float. Used by the review dialog, which needs the
        same rows the validator sees."""
        inv_t = 'sales_invoices' if kind == 'sales' else 'bill_invoices'
        li_t = 'sales_line_items' if kind == 'sales' else 'bill_line_items'
        with self.get_connection() as conn:
            cursor = conn.cursor(dictionary=True)
            cursor.execute(f"SELECT * FROM {inv_t} WHERE id=%s", (invoice_id,))
            invoice = cursor.fetchone()
            if not invoice:
                cursor.close()
                return None, []
            cursor.execute(f"SELECT * FROM {li_t} WHERE invoice_id=%s ORDER BY sl_no",
                           (invoice_id,))
            items = cursor.fetchall()
            cursor.close()
        for row in [invoice] + list(items):
            for key, val in list(row.items()):
                if isinstance(val, DecimalType):
                    row[key] = float(val)
                elif hasattr(val, 'strftime'):
                    row[key] = val.strftime('%d-%m-%Y')
        return invoice, items

    def approve_bill_validation(self, invoice_id: int, kind: str = 'purchase',
                                note: Optional[str] = None) -> Tuple[bool, Optional[str]]:
        """Manually mark a bill's reconciliation verdict as 'approved' — a
        human-confirmed OK that the auto-reconciliation couldn't certify. This
        is sticky: revalidate_existing_bills skips approved rows, so it survives
        future re-checks. The original failure notes are left intact for audit,
        and the auditor's reason (when given) is stored beside them.
        """
        inv_t = 'sales_invoices' if kind == 'sales' else 'bill_invoices'
        try:
            self.ensure_validation_columns()
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE {inv_t} SET validation_status='approved', "
                    f"validation_reviewed_note=%s, "
                    f"updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                    ((note or '').strip()[:1000] or None, invoice_id)
                )
                affected = cursor.rowcount
                conn.commit()
                cursor.close()
            if affected == 0:
                return False, 'Bill not found'
            return True, None
        except Exception as e:
            print(f"[!] approve_bill_validation error: {e}")
            return False, str(e)

    def recheck_bill_validation(self, invoice_id: int, kind: str = 'purchase') -> Tuple[bool, Optional[str]]:
        """Recompute one stored bill's reconciliation verdict and write it back,
        clearing any manual approval. The single-row version of
        revalidate_existing_bills. Returns (True, new_status) on success.
        """
        inv_t = 'sales_invoices' if kind == 'sales' else 'bill_invoices'
        li_t = 'sales_line_items' if kind == 'sales' else 'bill_line_items'
        try:
            self.ensure_validation_columns()
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(f"SELECT * FROM {inv_t} WHERE id=%s", (invoice_id,))
                inv = cursor.fetchone()
                if not inv:
                    cursor.close()
                    return False, 'Bill not found'
                cursor.execute(
                    f"SELECT * FROM {li_t} WHERE invoice_id=%s ORDER BY sl_no",
                    (invoice_id,)
                )
                items = cursor.fetchall()
                v = validate_db_row(inv, items)
                cursor.execute(
                    f"UPDATE {inv_t} SET validation_status=%s, validation_diff=%s, "
                    f"validation_notes=%s, validation_reviewed_note=NULL WHERE id=%s",
                    (v['status'], v['diff'], notes_from_result(v), invoice_id)
                )
                conn.commit()
                cursor.close()
            return True, v['status']
        except Exception as e:
            print(f"[!] recheck_bill_validation error: {e}")
            return False, str(e)

    def insert_sales_bill(self, bill_data: Dict) -> Tuple[bool, Optional[int], Optional[str]]:
        """Insert a sales invoice and its line items into the database."""
        if not bill_data.get('success') or not bill_data.get('data'):
            return False, None, "No valid bill data"

        data = bill_data['data']
        header = data.get('invoice_header', {})
        vendor = data.get('vendor', {})
        buyer = data.get('buyer', {})
        ship_to = data.get('ship_to', {})
        taxes = data.get('taxes', {})
        transport = data.get('transport', {})
        line_items = data.get('line_items', [])
        other_charges = data.get('other_charges', [])

        invoice_date = _parse_invoice_date(header.get('invoice_date', ''))

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False

                invoice_query = """
                INSERT INTO sales_invoices (
                    filename, page_number, invoice_number, invoice_date, irn, ack_number, eway_bill_number,
                    vendor_name, vendor_gstin, vendor_address, vendor_state, vendor_pan, vendor_phone,
                    vendor_bank_name, vendor_bank_account, vendor_bank_ifsc,
                    buyer_name, buyer_gstin, buyer_address, buyer_state,
                    ship_to_name, ship_to_address,
                    subtotal, total_cgst, total_sgst, total_igst, other_charges, round_off, total_amount, amount_in_words,
                    vehicle_number, transporter_name,
                    validation_status, validation_diff, validation_notes
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s
                )
                """

                # Same reconciliation as purchase bills (see insert_bill).
                validation = bill_data.get('validation') or validate_extraction(data)

                other_charges_total = sum(c.get('amount', 0) or 0 for c in other_charges if c.get('description'))

                cursor.execute(invoice_query, (
                    _fit(bill_data.get('filename', ''), 255),
                    bill_data.get('page', 1),
                    _fit(header.get('invoice_number', ''), 100),
                    invoice_date,
                    _fit(header.get('irn', ''), 255),
                    _fit(header.get('ack_number', ''), 100),
                    _fit(header.get('eway_bill_number', ''), 100),
                    _fit(vendor.get('name', ''), 255),
                    _fit(vendor.get('gstin', ''), 20),
                    vendor.get('address', ''),
                    _fit(vendor.get('state', ''), 100),
                    _fit(vendor.get('pan', ''), 20),
                    _fit(vendor.get('phone', ''), 50),
                    _fit(vendor.get('bank_name', ''), 255),
                    _fit(vendor.get('bank_account', ''), 50),
                    _fit(vendor.get('bank_ifsc', ''), 20),
                    _fit(buyer.get('name', ''), 255),
                    _fit(buyer.get('gstin', ''), 20),
                    buyer.get('address', ''),
                    _fit(buyer.get('state', ''), 100),
                    _fit(ship_to.get('name', ''), 255),
                    ship_to.get('address', ''),
                    float(taxes.get('subtotal', 0) or taxes.get('taxable_amount', 0) or 0),
                    float(taxes.get('total_cgst', 0) or taxes.get('cgst_amount', 0) or 0),
                    float(taxes.get('total_sgst', 0) or taxes.get('sgst_amount', 0) or 0),
                    float(taxes.get('total_igst', 0) or taxes.get('igst_amount', 0) or 0),
                    float(other_charges_total),
                    float(taxes.get('round_off', 0) or 0),
                    float(taxes.get('total_amount', 0) or 0),
                    taxes.get('amount_in_words', ''),
                    _fit(transport.get('vehicle_number', ''), 50),
                    _fit(transport.get('transporter_name', ''), 255),
                    validation['status'],
                    validation['diff'],
                    notes_from_result(validation)
                ))

                invoice_id = cursor.lastrowid

                if line_items:
                    line_item_query = """
                    INSERT INTO sales_line_items (
                        invoice_id, sl_no, description, hsn_sac_code, quantity, uom,
                        rate_per_unit, discount_percent, discount_amount, taxable_value,
                        cgst_rate, cgst_amount, sgst_rate, sgst_amount, igst_rate, igst_amount, amount
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """

                    for item in line_items:
                        if item.get('description'):
                            cursor.execute(line_item_query, (
                                invoice_id,
                                item.get('sl_no', 0),
                                item.get('description', ''),
                                _fit(item.get('hsn_sac_code', '') or item.get('hsn_code', ''), 20),
                                float(item.get('quantity', 0) or 0),
                                _fit(item.get('uom', ''), 20),
                                float(item.get('rate_per_unit', 0) or item.get('rate', 0) or 0),
                                float(item.get('discount_percent', 0) or 0),
                                float(item.get('discount_amount', 0) or 0),
                                float(item.get('taxable_value', 0) or 0),
                                float(item.get('cgst_rate', 0) or 0),
                                float(item.get('cgst_amount', 0) or 0),
                                float(item.get('sgst_rate', 0) or 0),
                                float(item.get('sgst_amount', 0) or 0),
                                float(item.get('igst_rate', 0) or 0),
                                float(item.get('igst_amount', 0) or 0),
                                float(item.get('amount', 0) or 0)
                            ))

                conn.commit()
                cursor.close()

                print(f"[+] Saved sales bill to DB: Invoice #{header.get('invoice_number', 'N/A')} (ID: {invoice_id})")
                return True, invoice_id, None

        except mysql.connector.IntegrityError as e:
            if e.errno == 1062:
                print(f"[!] Duplicate sales bill: {header.get('invoice_number', '')}")
                return False, None, "Duplicate invoice"
            return False, None, str(e)
        except Exception as e:
            print(f"[!] Error saving sales bill: {e}")
            import traceback
            traceback.print_exc()
            return False, None, str(e)

    def get_all_sales_bills(self, limit: int = 100, offset: int = 0, projects: list = None,
                             date_from: str = None, date_to: str = None,
                             added_from: str = None, added_to: str = None) -> List[Dict]:
        """Get all sales bills from database with pagination and optional filters"""
        query = """
        SELECT
            si.id, si.filename, si.page_number, si.invoice_number, si.invoice_date,
            si.vendor_name, si.vendor_gstin, si.buyer_name, si.buyer_gstin,
            si.subtotal, si.total_cgst, si.total_sgst, si.total_igst,
            si.total_amount, si.vehicle_number, si.eway_bill_number, si.irn,
            si.project, si.created_at,
            si.validation_status, si.validation_diff, si.validation_notes,
            COUNT(sli.id) as line_item_count
        FROM sales_invoices si
        LEFT JOIN sales_line_items sli ON si.id = sli.invoice_id
        WHERE 1=1
        """
        params = []

        if projects:
            placeholders = ','.join(['%s'] * len(projects))
            query += f" AND si.project IN ({placeholders})"
            params.extend(projects)

        if date_from:
            query += " AND si.invoice_date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND si.invoice_date <= %s"
            params.append(date_to)

        if added_from:
            query += " AND DATE(si.created_at) >= %s"
            params.append(added_from)

        if added_to:
            query += " AND DATE(si.created_at) <= %s"
            params.append(added_to)

        query += """
        GROUP BY si.id
        ORDER BY si.invoice_date DESC, si.created_at DESC
        LIMIT %s OFFSET %s
        """
        params.extend([limit, offset])

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(query, tuple(params))
                results = cursor.fetchall()
                cursor.close()

                for row in results:
                    if row.get('invoice_date'):
                        row['invoice_date'] = row['invoice_date'].strftime('%d-%m-%Y')
                    if row.get('created_at'):
                        row['created_at'] = row['created_at'].strftime('%Y-%m-%d %H:%M:%S')
                    for key, val in row.items():
                        if isinstance(val, DecimalType):
                            row[key] = float(val)

                return results
        except Exception as e:
            print(f"[!] Error fetching sales bills: {e}")
            return []

    def get_sales_bill_detail(self, invoice_id: int) -> Optional[Dict]:
        """Get full sales bill detail including line items"""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute("SELECT * FROM sales_invoices WHERE id = %s", (invoice_id,))
                invoice = cursor.fetchone()

                if not invoice:
                    cursor.close()
                    return None

                if invoice.get('invoice_date'):
                    invoice['invoice_date'] = invoice['invoice_date'].strftime('%d-%m-%Y')
                if invoice.get('created_at'):
                    invoice['created_at'] = invoice['created_at'].strftime('%Y-%m-%d %H:%M:%S')
                if invoice.get('updated_at'):
                    invoice['updated_at'] = invoice['updated_at'].strftime('%Y-%m-%d %H:%M:%S')
                for key, val in invoice.items():
                    if isinstance(val, DecimalType):
                        invoice[key] = float(val)

                cursor.execute("""
                    SELECT * FROM sales_line_items WHERE invoice_id = %s ORDER BY sl_no
                """, (invoice_id,))
                line_items = cursor.fetchall()
                cursor.close()

                for item in line_items:
                    for key in ['quantity', 'rate_per_unit', 'discount_percent', 'discount_amount',
                               'taxable_value', 'cgst_rate', 'cgst_amount', 'sgst_rate', 'sgst_amount',
                               'igst_rate', 'igst_amount', 'amount']:
                        if item.get(key) is not None:
                            item[key] = float(item[key])

                invoice['line_items'] = line_items
                return invoice

        except Exception as e:
            print(f"[!] Error fetching sales bill detail: {e}")
            return None

    def delete_sales_bill(self, invoice_id: int) -> bool:
        """Delete a sales bill and its line items"""
        return self.execute_query("DELETE FROM sales_invoices WHERE id = %s", (invoice_id,))

    def update_sales_bill_project(self, invoice_id: int, project: str) -> bool:
        """Update the project field for a sales bill"""
        return self.execute_query(
            "UPDATE sales_invoices SET project = %s WHERE id = %s",
            (project if project else None, invoice_id)
        )

    def get_unique_sales_projects(self) -> List[str]:
        """Get all unique project names from sales bills"""
        query = """
        SELECT DISTINCT project FROM sales_invoices
        WHERE project IS NOT NULL AND project != ''
        ORDER BY project
        """
        try:
            results = self.fetch_all(query)
            return [row[0] for row in results if row[0]]
        except Exception as e:
            print(f"[!] Error fetching unique sales projects: {e}")
            return []

    def get_sales_bill_count(self, projects: list = None, date_from: str = None, date_to: str = None,
                              added_from: str = None, added_to: str = None) -> int:
        """Get total number of stored sales bills"""
        query = "SELECT COUNT(*) FROM sales_invoices WHERE 1=1"
        params = []

        if projects:
            placeholders = ','.join(['%s'] * len(projects))
            query += f" AND project IN ({placeholders})"
            params.extend(projects)

        if date_from:
            query += " AND invoice_date >= %s"
            params.append(date_from)

        if date_to:
            query += " AND invoice_date <= %s"
            params.append(date_to)

        if added_from:
            query += " AND DATE(created_at) >= %s"
            params.append(added_from)

        if added_to:
            query += " AND DATE(created_at) <= %s"
            params.append(added_to)

        result = self.fetch_all(query, tuple(params) if params else None)
        return result[0][0] if result else 0

    def check_duplicate_sales_invoice(self, invoice_number: str, vendor_name: str = None) -> Optional[Dict]:
        """Check if a sales bill with the given invoice number already exists.

        A bill is only a duplicate when BOTH the invoice number and the vendor
        name match, since different vendors can reuse the same invoice number.
        When vendor_name is omitted the check falls back to invoice-number-only
        matching (legacy behaviour).
        """
        if not invoice_number or invoice_number.strip() == '':
            return None

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                if vendor_name and vendor_name.strip():
                    cursor.execute("""
                        SELECT id, invoice_number, invoice_date, vendor_name, vendor_gstin,
                               total_amount, filename, created_at
                        FROM sales_invoices
                        WHERE invoice_number = %s
                          AND LOWER(TRIM(vendor_name)) = LOWER(TRIM(%s))
                        LIMIT 1
                    """, (invoice_number.strip(), vendor_name.strip()))
                else:
                    cursor.execute("""
                        SELECT id, invoice_number, invoice_date, vendor_name, vendor_gstin,
                               total_amount, filename, created_at
                        FROM sales_invoices
                        WHERE invoice_number = %s
                        LIMIT 1
                    """, (invoice_number.strip(),))
                result = cursor.fetchone()
                cursor.close()

                if result:
                    if result.get('invoice_date'):
                        result['invoice_date'] = result['invoice_date'].strftime('%d-%m-%Y')
                    if result.get('created_at'):
                        result['created_at'] = result['created_at'].strftime('%Y-%m-%d %H:%M:%S')
                    return result
                return None
        except Exception as e:
            print(f"[!] Error checking duplicate sales invoice: {e}")
            return None

    def update_sales_bill(self, invoice_id: int, bill_data: Dict) -> Tuple[bool, Optional[str]]:
        """Update a sales invoice and its line items in the database."""
        invoice_date = _parse_invoice_date(bill_data.get('invoice_date', ''))

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False

                update_query = """
                UPDATE sales_invoices SET
                    invoice_number = %s,
                    invoice_date = %s,
                    irn = %s,
                    ack_number = %s,
                    eway_bill_number = %s,
                    vendor_name = %s,
                    vendor_gstin = %s,
                    vendor_address = %s,
                    vendor_state = %s,
                    vendor_pan = %s,
                    vendor_phone = %s,
                    vendor_bank_name = %s,
                    vendor_bank_account = %s,
                    vendor_bank_ifsc = %s,
                    buyer_name = %s,
                    buyer_gstin = %s,
                    buyer_address = %s,
                    buyer_state = %s,
                    ship_to_name = %s,
                    ship_to_address = %s,
                    subtotal = %s,
                    total_cgst = %s,
                    total_sgst = %s,
                    total_igst = %s,
                    other_charges = %s,
                    round_off = %s,
                    total_amount = %s,
                    amount_in_words = %s,
                    vehicle_number = %s,
                    transporter_name = %s,
                    project = %s,
                    validation_status = %s,
                    validation_diff = %s,
                    validation_notes = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """

                # Re-validate from the updated numbers so every edit / reprocess
                # refreshes the reconciliation verdict (validate_db_row reads the
                # same flat keys this update writes).
                validation = validate_db_row(bill_data, bill_data.get('line_items', []))

                cursor.execute(update_query, (
                    _fit(bill_data.get('invoice_number', ''), 100),
                    invoice_date,
                    _fit(bill_data.get('irn', ''), 255),
                    _fit(bill_data.get('ack_number', ''), 100),
                    _fit(bill_data.get('eway_bill_number', ''), 100),
                    _fit(bill_data.get('vendor_name', ''), 255),
                    _fit(bill_data.get('vendor_gstin', ''), 20),
                    bill_data.get('vendor_address', ''),
                    _fit(bill_data.get('vendor_state', ''), 100),
                    _fit(bill_data.get('vendor_pan', ''), 20),
                    _fit(bill_data.get('vendor_phone', ''), 50),
                    _fit(bill_data.get('vendor_bank_name', ''), 255),
                    _fit(bill_data.get('vendor_bank_account', ''), 50),
                    _fit(bill_data.get('vendor_bank_ifsc', ''), 20),
                    _fit(bill_data.get('buyer_name', ''), 255),
                    _fit(bill_data.get('buyer_gstin', ''), 20),
                    bill_data.get('buyer_address', ''),
                    _fit(bill_data.get('buyer_state', ''), 100),
                    _fit(bill_data.get('ship_to_name', ''), 255),
                    bill_data.get('ship_to_address', ''),
                    float(bill_data.get('subtotal', 0) or 0),
                    float(bill_data.get('total_cgst', 0) or 0),
                    float(bill_data.get('total_sgst', 0) or 0),
                    float(bill_data.get('total_igst', 0) or 0),
                    float(bill_data.get('other_charges', 0) or 0),
                    float(bill_data.get('round_off', 0) or 0),
                    float(bill_data.get('total_amount', 0) or 0),
                    bill_data.get('amount_in_words', ''),
                    _fit(bill_data.get('vehicle_number', ''), 50),
                    _fit(bill_data.get('transporter_name', ''), 255),
                    bill_data.get('project', '') or None,
                    validation['status'],
                    validation['diff'],
                    notes_from_result(validation),
                    invoice_id
                ))

                cursor.execute("DELETE FROM sales_line_items WHERE invoice_id = %s", (invoice_id,))

                line_items = bill_data.get('line_items', [])
                if line_items:
                    line_item_query = """
                    INSERT INTO sales_line_items (
                        invoice_id, sl_no, description, hsn_sac_code, quantity, uom,
                        rate_per_unit, discount_percent, discount_amount, taxable_value,
                        cgst_rate, cgst_amount, sgst_rate, sgst_amount, igst_rate, igst_amount, amount
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """

                    for idx, item in enumerate(line_items):
                        if item.get('description'):
                            cursor.execute(line_item_query, (
                                invoice_id,
                                item.get('sl_no', idx + 1),
                                item.get('description', ''),
                                _fit(item.get('hsn_sac_code', ''), 20),
                                float(item.get('quantity', 0) or 0),
                                _fit(item.get('uom', ''), 20),
                                float(item.get('rate_per_unit', 0) or 0),
                                float(item.get('discount_percent', 0) or 0),
                                float(item.get('discount_amount', 0) or 0),
                                float(item.get('taxable_value', 0) or 0),
                                float(item.get('cgst_rate', 0) or 0),
                                float(item.get('cgst_amount', 0) or 0),
                                float(item.get('sgst_rate', 0) or 0),
                                float(item.get('sgst_amount', 0) or 0),
                                float(item.get('igst_rate', 0) or 0),
                                float(item.get('igst_amount', 0) or 0),
                                float(item.get('amount', 0) or 0)
                            ))

                conn.commit()
                cursor.close()

                print(f"[+] Updated sales bill ID: {invoice_id}")
                return True, None

        except Exception as e:
            print(f"[!] Error updating sales bill: {e}")
            import traceback
            traceback.print_exc()
            return False, str(e)

    # ========================================================================
    # PROJECTS REFERENCE TABLE (canonical source of project ids + stem names)
    # ========================================================================

    def ensure_projects_table(self):
        """Create the projects reference table if it doesn't exist."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS projects (
                        id           INT PRIMARY KEY,
                        stem_name    VARCHAR(255) NOT NULL,
                        po_filename  VARCHAR(255) DEFAULT NULL,
                        po_path      VARCHAR(500) DEFAULT NULL,
                        description  TEXT DEFAULT NULL,
                        is_project   TINYINT(1) NOT NULL DEFAULT 1,
                        project_type VARCHAR(16) NOT NULL DEFAULT 'project',
                        is_inactive  TINYINT(1) NOT NULL DEFAULT 0,
                        overhead     DECIMAL(15, 2) NOT NULL DEFAULT 0,
                        created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE KEY uk_stem_ci (stem_name)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                # Additive migration: add is_project to tables created before the
                # column existed. is_project = 1 -> a real project, 0 -> an internal
                # expense head / "other" (office, factory, KVB, sridhar, ...).
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'projects' "
                    "AND COLUMN_NAME = 'is_project'"
                )
                if cursor.fetchone()[0] == 0:
                    cursor.execute(
                        "ALTER TABLE projects "
                        "ADD COLUMN is_project TINYINT(1) NOT NULL DEFAULT 1 AFTER description"
                    )
                    # Seed the known internal "others" by name (case-insensitive).
                    # GHEE FACTORY etc. stay projects because we match exact stems.
                    cursor.execute(
                        "UPDATE projects SET is_project = 0 "
                        "WHERE UPPER(TRIM(stem_name)) IN "
                        "('OFFICE EXPENSE', 'FACTORY EXPENSE', 'KVB', 'SRIDHAR')"
                    )
                # Additive migration: project_type supersedes the is_project boolean
                # with a third option ("design"). is_project is kept in sync (1 only
                # for real projects) so any older reader still works.
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'projects' "
                    "AND COLUMN_NAME = 'project_type'"
                )
                if cursor.fetchone()[0] == 0:
                    cursor.execute(
                        "ALTER TABLE projects "
                        "ADD COLUMN project_type VARCHAR(16) NOT NULL DEFAULT 'project' AFTER is_project"
                    )
                    cursor.execute("UPDATE projects SET project_type = 'project' WHERE is_project = 1")
                    cursor.execute("UPDATE projects SET project_type = 'other' WHERE is_project = 0")
                # Additive migration: is_inactive marks a closed project. Closed
                # entries keep their type but are grouped into a separate "Closed"
                # section at the bottom of the registry.
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'projects' "
                    "AND COLUMN_NAME = 'is_inactive'"
                )
                if cursor.fetchone()[0] == 0:
                    cursor.execute(
                        "ALTER TABLE projects "
                        "ADD COLUMN is_inactive TINYINT(1) NOT NULL DEFAULT 0 AFTER project_type"
                    )
                # Additive migration: overhead is a manually entered cost the bank
                # data can't know about (the client types it into their sheet). It
                # feeds the project's cost total alongside material/labour/GST.
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'projects' "
                    "AND COLUMN_NAME = 'overhead'"
                )
                if cursor.fetchone()[0] == 0:
                    cursor.execute(
                        "ALTER TABLE projects "
                        "ADD COLUMN overhead DECIMAL(15, 2) NOT NULL DEFAULT 0 AFTER is_inactive"
                    )
                cursor.close()
            # The PO gist table is joined by list/get; keep it alongside.
            self.ensure_project_pos_table()
            # Cash client payments live in their own ledger table.
            self.ensure_project_cash_table()
            # Money the client paid us that we forwarded to a third party.
            self.ensure_project_third_party_table()
            # The two contract ledgers, joined by list/get the same way.
            self.ensure_po_ledger_tables()
            return True
        except Exception as e:
            print(f"[!] Error ensuring projects table: {e}")
            return False

    # A project holds any number of PO documents: one row per document, each
    # with its own file and its own extracted gist. The contract baseline is
    # their sum (another order on the same job adds to it), and a document is
    # replaced, re-read, corrected or removed on its own. projects.po_filename /
    # po_path survive as a mirror of the first document that has a file, for
    # the older readers (has_po, export) — _sync_po_mirror keeps it so.
    _po_docs_schema_ok = False

    def ensure_project_pos_table(self):
        """Create project_pos (PO documents, N:1 with projects), migrating the
        old one-gist-per-project shape in place if it is still there."""
        if DatabaseManager._po_docs_schema_ok:
            return True
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS project_pos (
                        id                INT AUTO_INCREMENT PRIMARY KEY,
                        project_id        INT NOT NULL,
                        label             VARCHAR(255) DEFAULT NULL,
                        po_filename       VARCHAR(255) DEFAULT NULL,
                        po_path           VARCHAR(500) DEFAULT NULL,
                        po_number         VARCHAR(100) DEFAULT NULL,
                        po_date           DATE DEFAULT NULL,
                        client_name       VARCHAR(255) DEFAULT NULL,
                        currency          VARCHAR(8) DEFAULT 'INR',
                        taxable_value     DECIMAL(15, 2) DEFAULT 0,
                        total_tax         DECIMAL(15, 2) DEFAULT 0,
                        total_value       DECIMAL(15, 2) DEFAULT 0,
                        amount_in_words   TEXT DEFAULT NULL,
                        line_item_count   INT DEFAULT 0,
                        line_items        LONGTEXT DEFAULT NULL,
                        payment_terms     TEXT DEFAULT NULL,
                        source_filename   VARCHAR(255) DEFAULT NULL,
                        extracted_model   VARCHAR(100) DEFAULT NULL,
                        extraction_status ENUM('success', 'failed', 'manual') DEFAULT 'success',
                        extraction_error  TEXT DEFAULT NULL,
                        raw_json          LONGTEXT DEFAULT NULL,
                        created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        KEY idx_project_pos_project (project_id),
                        CONSTRAINT fk_projectpo_project FOREIGN KEY (project_id)
                            REFERENCES projects(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)

                def has_col(col):
                    cursor.execute(
                        "SELECT COUNT(*) FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'project_pos' "
                        "AND COLUMN_NAME = %s", (col,))
                    return cursor.fetchone()[0] > 0

                # Additive migration: line_items predates nothing but the backfill.
                if not has_col('line_items'):
                    cursor.execute("ALTER TABLE project_pos "
                                   "ADD COLUMN line_items LONGTEXT DEFAULT NULL AFTER line_item_count")

                # One gist per project -> one row per document. Every gunicorn
                # worker runs this at boot, so it is serialised on a named lock
                # and re-checked once the lock is held.
                if not has_col('id'):
                    cursor.execute("SELECT GET_LOCK('visma_project_pos_docs', 60)")
                    cursor.fetchone()
                    try:
                        if not has_col('id'):
                            print("[*] Migrating project_pos to one row per PO document")
                            if not has_col('po_filename'):
                                cursor.execute(
                                    "ALTER TABLE project_pos "
                                    "ADD COLUMN label VARCHAR(255) DEFAULT NULL AFTER project_id, "
                                    "ADD COLUMN po_filename VARCHAR(255) DEFAULT NULL AFTER label, "
                                    "ADD COLUMN po_path VARCHAR(500) DEFAULT NULL AFTER po_filename")
                            # The file lived on the project row; it moves onto its gist.
                            cursor.execute(
                                "UPDATE project_pos pp JOIN projects p ON p.id = pp.project_id "
                                "SET pp.po_filename = p.po_filename, pp.po_path = p.po_path "
                                "WHERE pp.po_path IS NULL")
                            # A file that never got a gist still has to be a document.
                            cursor.execute(
                                "INSERT INTO project_pos (project_id, po_filename, po_path, "
                                "  source_filename, extraction_status, extraction_error) "
                                "SELECT p.id, p.po_filename, p.po_path, p.po_filename, "
                                "       'failed', 'Not processed yet' "
                                "FROM projects p LEFT JOIN project_pos pp ON pp.project_id = p.id "
                                "WHERE p.po_path IS NOT NULL AND pp.project_id IS NULL")
                            # The FK needs an index of its own before the PK can go.
                            cursor.execute(
                                "SELECT COUNT(*) FROM information_schema.STATISTICS "
                                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'project_pos' "
                                "AND INDEX_NAME = 'idx_project_pos_project'")
                            if cursor.fetchone()[0] == 0:
                                cursor.execute("ALTER TABLE project_pos "
                                               "ADD KEY idx_project_pos_project (project_id)")
                            cursor.execute("ALTER TABLE project_pos DROP PRIMARY KEY, "
                                           "ADD COLUMN id INT NOT NULL AUTO_INCREMENT PRIMARY KEY FIRST")
                            conn.commit()
                    finally:
                        cursor.execute("SELECT RELEASE_LOCK('visma_project_pos_docs')")
                        cursor.fetchone()
                elif not has_col('label'):
                    cursor.execute("ALTER TABLE project_pos "
                                   "ADD COLUMN label VARCHAR(255) DEFAULT NULL AFTER project_id")
                cursor.close()
                DatabaseManager._po_docs_schema_ok = True
                return True
        except Exception as e:
            print(f"[!] Error ensuring project_pos table: {e}")
            return False

    # ── The two PO ledgers ──────────────────────────────────────────────────
    # A signed contract moves in two quite different ways, and each gets its own
    # N:1 ledger of identically-shaped priced lines (description / quantity /
    # unit / rate, priced to basic / tax / total by compute_ledger_amounts):
    #
    #   variation  a change agreed after signing — extra tonnage, or scope
    #              dropped. These are *deltas* and add to the PO.
    #   actual     the work as finally measured on completion. This is an
    #              *absolute restatement* and replaces the PO outright, because
    #              a project that came in under its PO can't honestly be written
    #              as a delta (see resolve_contract).
    #
    # In both, a line with a negative weight or rate (a discount, a deduction,
    # scope dropped) reduces the total — see compute_ledger_amounts. Actuals
    # are the final contract value, so discounts there may bring the total
    # down to zero but never below it (no_negative_total, _check_ledger_total).
    #
    # Either way project_pos is left exactly as extracted: it mirrors the PDF
    # still sitting behind "View PO document", and *why* the value moved stays
    # answerable. Everything the two ledgers share — DDL, pricing, CRUD — is one
    # implementation parameterised by this spec rather than two that drift.
    PO_LEDGERS = {
        'variation': {'table': 'project_po_variations', 'date_col': 'variation_date',
                      'fk': 'ppv'},
        'actual':    {'table': 'project_po_actuals',    'date_col': 'actual_date',
                      'fk': 'ppa', 'no_negative_total': True},
    }

    @classmethod
    def _ledger(cls, kind: str) -> Dict:
        try:
            return cls.PO_LEDGERS[kind]
        except KeyError:
            raise ValueError(f"unknown PO ledger {kind!r}")

    def ensure_po_ledger_tables(self) -> bool:
        """Create both PO ledger tables (N:1 with projects). See PO_LEDGERS."""
        return all(self.ensure_po_ledger_table(k) for k in self.PO_LEDGERS)

    def ensure_po_ledger_table(self, kind: str) -> bool:
        spec = self._ledger(kind)
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f"""
                    CREATE TABLE IF NOT EXISTS {spec['table']} (
                        id             INT AUTO_INCREMENT PRIMARY KEY,
                        project_id     INT NOT NULL,
                        description    VARCHAR(500) DEFAULT NULL,
                        quantity       DECIMAL(15, 3) NOT NULL DEFAULT 0,
                        unit           VARCHAR(32) DEFAULT NULL,
                        rate           DECIMAL(15, 2) NOT NULL DEFAULT 0,
                        gst_rate       DECIMAL(5, 2) NOT NULL DEFAULT 18.00,
                        basic_amount   DECIMAL(15, 2) NOT NULL DEFAULT 0,
                        tax_amount     DECIMAL(15, 2) NOT NULL DEFAULT 0,
                        total_amount   DECIMAL(15, 2) NOT NULL DEFAULT 0,
                        {spec['date_col']:<14} DATE DEFAULT NULL,
                        created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        INDEX idx_{spec['fk']}_project (project_id),
                        CONSTRAINT fk_{spec['fk']}_project FOREIGN KEY (project_id)
                            REFERENCES projects(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error ensuring {spec['table']} table: {e}")
            return False

    def ensure_project_cash_table(self):
        """Create the project_cash_payments ledger (N:1 with projects).

        Client money arrives two ways: bank transfers to KVB (captured from the
        statement and summed in get_kvb_credit_by_project) and cash handed over
        outside the bank. Cash never shows up in a statement, so we record each
        cash receipt here as its own row; the project's received total is the
        bank credits plus the sum of these rows.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS project_cash_payments (
                        id           INT AUTO_INCREMENT PRIMARY KEY,
                        project_id   INT NOT NULL,
                        amount       DECIMAL(15, 2) NOT NULL,
                        payment_date DATE DEFAULT NULL,
                        note         VARCHAR(500) DEFAULT NULL,
                        created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        INDEX idx_pcp_project (project_id),
                        CONSTRAINT fk_pcp_project FOREIGN KEY (project_id)
                            REFERENCES projects(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error ensuring project_cash_payments table: {e}")
            return False

    def ensure_project_third_party_table(self):
        """Create the project_third_party_payments ledger (N:1 with projects).

        Not every rupee the client pays us is ours to spend, and not every rupee
        we receive for a job comes from the client. The ledger runs both ways,
        and `direction` says which:

          'out' — PAID TO a third party. The client settles design or civil work
                  through us: the money lands in our account as a client payment
                  and we pay the contractor directly. Only what is left funds the
                  project's own expenses, so it is subtracted from received.
          'in'  — RECEIVED FROM a third party. Someone else settles part of the
                  client's obligation to us directly. It is money received
                  against this project just as a client payment is, so it is
                  added to received.

        Both are pass-throughs in the same sense: neither is an expense and
        neither is revenue in its own right — see helpers/project_finance for why
        they move the received total and nothing else.

        `payee` is required in either direction because the whole point of the
        row is *who* the money went to or came from; a nameless adjustment is
        indistinguishable from a bookkeeping error six months later.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS project_third_party_payments (
                        id           INT AUTO_INCREMENT PRIMARY KEY,
                        project_id   INT NOT NULL,
                        direction    VARCHAR(3) NOT NULL DEFAULT 'out',
                        payee        VARCHAR(200) NOT NULL,
                        purpose      VARCHAR(500) DEFAULT NULL,
                        amount       DECIMAL(15, 2) NOT NULL,
                        payment_date DATE DEFAULT NULL,
                        note         VARCHAR(500) DEFAULT NULL,
                        created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        INDEX idx_ptp_project (project_id),
                        CONSTRAINT fk_ptp_project FOREIGN KEY (project_id)
                            REFERENCES projects(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                # Additive migration: the ledger was one-way (money paid out) until
                # incoming third-party receipts were added. Every pre-existing row
                # is a payment out, which is exactly what the DEFAULT gives them.
                cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'project_third_party_payments' "
                    "AND COLUMN_NAME = 'direction'"
                )
                if cursor.fetchone()[0] == 0:
                    cursor.execute(
                        "ALTER TABLE project_third_party_payments "
                        "ADD COLUMN direction VARCHAR(3) NOT NULL DEFAULT 'out' AFTER project_id"
                    )
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error ensuring project_third_party_payments table: {e}")
            return False

    # ── Vendor aliases ────────────────────────────────────────────────
    # Human rulings about which spellings are the same supplier. The matcher
    # in helpers/bill_reconcile.py is good but cannot be perfect — "PANDP" is
    # the bank clerk's "P&P ROOFING" and no rule reads that off the names — so
    # a person settles those cases once and the answer is kept here.

    def ensure_vendor_alias_tables(self):
        """Create vendor_aliases and vendor_alias_splits. Idempotent.

        Two tables because the decisions are opposites: a link says "these are
        one supplier", a split says "these never are". Keeping them apart makes
        each one a plain row that can be listed and undone, rather than a flag
        on a shared record.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                # alias_norm is the lookup key (upper-cased, whitespace
                # collapsed); canonical_name keeps its original casing because
                # it is what the panel shows as the supplier's name.
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS vendor_aliases (
                        id             INT AUTO_INCREMENT PRIMARY KEY,
                        alias_name     VARCHAR(255) NOT NULL,
                        alias_norm     VARCHAR(255) NOT NULL,
                        canonical_name VARCHAR(255) NOT NULL,
                        created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE KEY uk_vendor_alias (alias_norm)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                # The pair is stored with the two sides sorted, so "A not B"
                # and "B not A" can only ever be one row.
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS vendor_alias_splits (
                        id          INT AUTO_INCREMENT PRIMARY KEY,
                        left_norm   VARCHAR(255) NOT NULL,
                        right_norm  VARCHAR(255) NOT NULL,
                        created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE KEY uk_vendor_split (left_norm, right_norm)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """)
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error ensuring vendor alias tables: {e}")
            return False

    def get_vendor_alias_rules(self) -> Dict:
        """Every alias ruling: ``{'links': {...}, 'splits': [...]}``.

        Small by nature — one row per decision a human has actually made — so
        it is read whole and turned into a resolver per request.
        """
        rules = {'links': {}, 'splits': []}
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    "SELECT alias_norm, canonical_name FROM vendor_aliases")
                rules['links'] = {r['alias_norm']: r['canonical_name']
                                  for r in cursor.fetchall()}
                cursor.execute(
                    "SELECT left_norm, right_norm FROM vendor_alias_splits")
                rules['splits'] = [(r['left_norm'], r['right_norm'])
                                   for r in cursor.fetchall()]
                cursor.close()
        except Exception as e:
            # A missing table or an unreachable DB must not take the panel
            # down — it just means no human overrides, i.e. the heuristic
            # alone, which is exactly the pre-alias behaviour.
            print(f"[!] Error reading vendor alias rules: {e}")
        return rules

    def list_vendor_aliases(self) -> List[Dict]:
        """Every ruling in display form, newest first."""
        out = []
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, alias_name, canonical_name, created_at "
                    "FROM vendor_aliases ORDER BY canonical_name, alias_name")
                for r in cursor.fetchall():
                    out.append({'kind': 'link', 'id': r['id'],
                                'alias': r['alias_name'],
                                'canonical': r['canonical_name'],
                                'created_at': str(r['created_at'] or '')})
                cursor.execute(
                    "SELECT id, left_norm, right_norm, created_at "
                    "FROM vendor_alias_splits ORDER BY left_norm, right_norm")
                for r in cursor.fetchall():
                    out.append({'kind': 'split', 'id': r['id'],
                                'alias': r['left_norm'],
                                'canonical': r['right_norm'],
                                'created_at': str(r['created_at'] or '')})
                cursor.close()
        except Exception as e:
            print(f"[!] Error listing vendor aliases: {e}")
        return out

    def link_vendor_alias(self, alias_name: str, canonical_name: str) -> bool:
        """Record "``alias_name`` is really ``canonical_name``".

        Drops any opposing split first: a person cannot coherently hold that
        two names are both the same supplier and not, and the newer ruling is
        the one they mean.
        """
        alias_norm = ' '.join(str(alias_name or '').upper().split())
        canon_norm = ' '.join(str(canonical_name or '').upper().split())
        if not alias_norm or not canon_norm or alias_norm == canon_norm:
            return False
        left, right = sorted((alias_norm, canon_norm))
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM vendor_alias_splits "
                    "WHERE left_norm = %s AND right_norm = %s", (left, right))
                cursor.execute(
                    "INSERT INTO vendor_aliases "
                    "(alias_name, alias_norm, canonical_name) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE canonical_name = VALUES(canonical_name), "
                    "alias_name = VALUES(alias_name)",
                    (str(alias_name).strip(), alias_norm,
                     str(canonical_name).strip()))
                # If the canonical name was itself an alias of something else,
                # follow that through rather than leaving a two-hop chain the
                # resolver would not walk.
                cursor.execute(
                    "UPDATE vendor_aliases SET canonical_name = %s "
                    "WHERE canonical_name = %s", (str(canonical_name).strip(),
                                                  str(alias_name).strip()))
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error linking vendor alias: {e}")
            return False

    def split_vendor_alias(self, left_name: str, right_name: str) -> bool:
        """Record "these two are different suppliers", and undo any link."""
        left_norm = ' '.join(str(left_name or '').upper().split())
        right_norm = ' '.join(str(right_name or '').upper().split())
        if not left_norm or not right_norm or left_norm == right_norm:
            return False
        left, right = sorted((left_norm, right_norm))
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                # A link between exactly these two is the opposite ruling.
                cursor.execute(
                    "DELETE FROM vendor_aliases WHERE "
                    "(alias_norm = %s AND UPPER(canonical_name) = %s) OR "
                    "(alias_norm = %s AND UPPER(canonical_name) = %s)",
                    (left, right, right, left))
                cursor.execute(
                    "INSERT IGNORE INTO vendor_alias_splits "
                    "(left_norm, right_norm) VALUES (%s, %s)", (left, right))
                cursor.close()
                return True
        except Exception as e:
            print(f"[!] Error splitting vendor alias: {e}")
            return False

    def delete_vendor_alias_rule(self, kind: str, rule_id: int) -> bool:
        """Undo one ruling, returning that pair to the heuristic's judgement."""
        table = {'link': 'vendor_aliases',
                 'split': 'vendor_alias_splits'}.get(kind)
        if not table:
            return False
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f"DELETE FROM {table} WHERE id = %s",
                               (int(rule_id),))
                deleted = cursor.rowcount
                cursor.close()
                return deleted > 0
        except Exception as e:
            print(f"[!] Error deleting vendor alias rule: {e}")
            return False

    def get_third_party_totals_by_project(self) -> Dict[int, Dict[str, float]]:
        """Sum the third-party ledger per project, split by direction.

        Returns {project_id: {'out': paid to third parties,
                              'in':  received from third parties,
                              'net': out - in}}.

        `net` is the figure that comes off the received total, so a project whose
        incoming third-party receipts outweigh its disbursements carries a
        negative net — an addition, which is the point of the two-way ledger.

        Mirrors get_cash_total_by_project — the registry list needs one query for
        every project, not one per card.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT project_id, "
                    "COALESCE(SUM(CASE WHEN direction = 'in' THEN 0 ELSE amount END), 0), "
                    "COALESCE(SUM(CASE WHEN direction = 'in' THEN amount ELSE 0 END), 0) "
                    "FROM project_third_party_payments GROUP BY project_id"
                )
                rows = cursor.fetchall()
                cursor.close()
                out = {}
                for pid, paid_out, paid_in in rows:
                    paid_out, paid_in = float(paid_out or 0), float(paid_in or 0)
                    out[int(pid)] = {'out': paid_out, 'in': paid_in,
                                     'net': paid_out - paid_in}
                return out
        except Exception as e:
            print(f"[!] Error fetching third-party totals by project: {e}")
            return {}

    def list_third_party_payments(self, project_id: int) -> List[Dict]:
        """Return individual third-party payment rows for a project, newest first.

        Each row carries its `direction` ('out' paid to / 'in' received from) —
        the two are one ledger because they are one question, "what did this
        project's receipts actually come to", asked in both directions.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, project_id, direction, payee, purpose, amount, "
                    "payment_date, note, created_at "
                    "FROM project_third_party_payments WHERE project_id = %s "
                    "ORDER BY COALESCE(payment_date, DATE(created_at)) DESC, id DESC",
                    (project_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                for r in rows:
                    r['amount'] = float(r['amount'] or 0)
                    r['direction'] = 'in' if r.get('direction') == 'in' else 'out'
                    for col in ('payment_date', 'created_at'):
                        if r.get(col) and hasattr(r[col], 'isoformat'):
                            r[col] = r[col].isoformat()
                return rows
        except Exception as e:
            print(f"[!] Error listing third-party payments for {project_id}: {e}")
            return []

    def add_third_party_payment(self, project_id: int, payee: str, amount: float,
                                purpose: str = None, payment_date=None,
                                note: str = None, direction: str = 'out'
                                ) -> Tuple[bool, Optional[str], Optional[int]]:
        """Record one third-party ledger entry. Returns (ok, error, new_id).

        `direction` is 'out' (paid to a third party) or 'in' (received from one);
        anything else is read as 'out', the historical meaning of the ledger.
        Amounts are always stored positive — the direction carries the sign.
        """
        try:
            direction = 'in' if str(direction or '').lower() == 'in' else 'out'
            pay_date = self._parse_po_date(payment_date) if payment_date else None
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO project_third_party_payments "
                    "(project_id, direction, payee, purpose, amount, payment_date, note) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (project_id, direction, payee, purpose, amount, pay_date, note)
                )
                conn.commit()
                new_id = cursor.lastrowid
                cursor.close()
                return True, None, new_id
        except mysql.connector.errors.IntegrityError:
            return False, 'project_not_found', None
        except Exception as e:
            return False, str(e), None

    def delete_third_party_payment(self, project_id: int,
                                   payment_id: int) -> Tuple[bool, Optional[str]]:
        """Delete a single third-party payment row, scoped to its project."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM project_third_party_payments WHERE id = %s AND project_id = %s",
                    (payment_id, project_id)
                )
                conn.commit()
                affected = cursor.rowcount
                cursor.close()
                if affected == 0:
                    return False, 'not_found'
                return True, None
        except Exception as e:
            return False, str(e)

    # SELECT that augments each project row with a compact PO summary (the
    # gist columns the cards/detail need) via a LEFT JOIN on project_pos, plus
    # both contract ledgers rolled up from project_po_variations and
    # project_po_actuals.
    #
    # The ledgers are folded into po_total_value & friends by
    # _decorate_project_row, so every caller — registry list, detail insights,
    # Excel export — reads the contract *actually in force* without having to
    # know either ledger exists. The untouched baseline stays addressable as
    # po_base_*, and the rollups as po_var_* / po_act_*, for the places that
    # show the ladder itself (the PO section, the glance, the export).
    _PROJECT_SELECT = (
        "SELECT p.id, p.stem_name, p.po_filename, p.po_path, p.description, p.is_project, p.project_type, p.is_inactive, p.overhead, p.created_at, "
        "       pp.po_number AS po_number, pp.total_value AS po_base_total_value, "
        "       pp.taxable_value AS po_base_taxable_value, pp.total_tax AS po_base_total_tax, "
        "       pp.extraction_status AS po_extraction_status, "
        "       COALESCE(pp.doc_count, 0) AS po_doc_count, "
        "       COALESCE(pv.var_taxable, 0) AS po_var_taxable, "
        "       COALESCE(pv.var_tax, 0) AS po_var_tax, "
        "       COALESCE(pv.var_total, 0) AS po_var_total, "
        "       COALESCE(pv.var_count, 0) AS po_var_count, "
        "       COALESCE(pa.act_taxable, 0) AS po_act_taxable, "
        "       COALESCE(pa.act_tax, 0) AS po_act_tax, "
        "       COALESCE(pa.act_total, 0) AS po_act_total, "
        "       COALESCE(pa.act_count, 0) AS po_act_count "
        "FROM projects p "
        # Every PO document on the project adds to the baseline. A failed read
        # on any one of them is what the registry chip has to flag.
        "LEFT JOIN (SELECT project_id, "
        "                  SUM(total_value)   AS total_value, "
        "                  SUM(taxable_value) AS taxable_value, "
        "                  SUM(total_tax)     AS total_tax, "
        "                  GROUP_CONCAT(NULLIF(TRIM(po_number), '') ORDER BY id SEPARATOR ', ') AS po_number, "
        "                  CASE WHEN SUM(extraction_status = 'failed') > 0 THEN 'failed' "
        "                       WHEN SUM(extraction_status = 'manual') > 0 THEN 'manual' "
        "                       ELSE 'success' END AS extraction_status, "
        "                  COUNT(*)           AS doc_count "
        "           FROM project_pos GROUP BY project_id) pp "
        "  ON pp.project_id = p.id "
        "LEFT JOIN (SELECT project_id, "
        "                  SUM(basic_amount) AS var_taxable, "
        "                  SUM(tax_amount)   AS var_tax, "
        "                  SUM(total_amount) AS var_total, "
        "                  COUNT(*)          AS var_count "
        "           FROM project_po_variations GROUP BY project_id) pv "
        "  ON pv.project_id = p.id "
        "LEFT JOIN (SELECT project_id, "
        "                  SUM(basic_amount) AS act_taxable, "
        "                  SUM(tax_amount)   AS act_tax, "
        "                  SUM(total_amount) AS act_total, "
        "                  COUNT(*)          AS act_count "
        "           FROM project_po_actuals GROUP BY project_id) pa "
        "  ON pa.project_id = p.id"
    )

    # The registry buckets. is_project is kept for backward compatibility and
    # is true only for the canonical "project" type. 'disregard' is the single
    # tag for payments that failed or were refunded (the payment and its return
    # both carry it, so neither counts anywhere): it is a pickable tag, never a
    # registry entry, so the registry page and summary cards leave it out.
    VALID_PROJECT_TYPES = ('project', 'design', 'other', 'disregard')
    # What a person may choose in the registry's type toggle.
    USER_PROJECT_TYPES = ('project', 'design', 'other')

    @staticmethod
    def _decorate_project_row(r: Dict) -> Dict:
        r['display'] = f"{r['id']} - {r['stem_name']}"
        r['has_po'] = bool(r['po_filename'])
        # project_type is the source of truth; fall back to the legacy boolean
        # for any row that predates the column.
        ptype = (r.get('project_type') or
                 ('project' if r.get('is_project', 1) else 'other'))
        if ptype not in DatabaseManager.VALID_PROJECT_TYPES:
            ptype = 'project'
        r['project_type'] = ptype
        r['is_project'] = (ptype == 'project')
        r['is_inactive'] = bool(r.get('is_inactive', 0))
        if r.get('created_at') and hasattr(r['created_at'], 'isoformat'):
            r['created_at'] = r['created_at'].isoformat()
        # Coerce DECIMAL -> float for JSON
        for key in ('po_base_total_value', 'po_base_taxable_value', 'po_base_total_tax',
                    'po_var_taxable', 'po_var_tax', 'po_var_total',
                    'po_act_taxable', 'po_act_tax', 'po_act_total'):
            if r.get(key) is not None:
                r[key] = float(r[key])
        r['po_doc_count'] = int(r.get('po_doc_count') or 0)
        r['po_var_count'] = int(r.get('po_var_count') or 0)
        r['po_act_count'] = int(r.get('po_act_count') or 0)
        # Fold both ledgers into the headline PO figures. None means "no value
        # here at all" and has to survive per-field — callers lean on `or 0`,
        # but the export tells a missing figure apart from a zero one, so a
        # component that was never present must not acquire a spurious 0.00.
        # Each of the three keys is decided against its *own* base column, so a
        # gist that extracted a total but no taxable/tax split keeps those two
        # None while the total stands. A contribution from either ledger ends a
        # field's None: a hand-entered scope can be varied or measured with no
        # PO document behind it at all.
        contract = resolve_contract(
            {'taxable': r.get('po_base_taxable_value'),
             'tax': r.get('po_base_total_tax'),
             'total': r.get('po_base_total_value')},
            {'taxable': r['po_var_taxable'], 'tax': r['po_var_tax'],
             'total': r['po_var_total']},
            {'taxable': r['po_act_taxable'], 'tax': r['po_act_tax'],
             'total': r['po_act_total']},
            has_actuals=bool(r['po_act_count']),
        )
        final = contract['final']
        has_ledger = bool(r['po_var_count'] or r['po_act_count'])
        for out_key, base_key, comp in (
            ('po_total_value', 'po_base_total_value', 'total'),
            ('po_taxable_value', 'po_base_taxable_value', 'taxable'),
            ('po_total_tax', 'po_base_total_tax', 'tax'),
        ):
            r[out_key] = (None if (r.get(base_key) is None and not has_ledger)
                          else final[comp])
        # overhead is NOT NULL DEFAULT 0, but older rows read through a cached
        # connection can still surface None — normalise to a plain float.
        r['overhead'] = float(r.get('overhead') or 0)
        return r

    def list_projects(self) -> List[Dict]:
        """Return all canonical projects ordered by id, with PO gist summary."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                # Newest first: ids are handed out in order, so a larger id is a more
                # recent project and that is what a reader wants at the top of the
                # registry. Inactive entries still sink to the bottom as a group.
                cursor.execute(self._PROJECT_SELECT + " ORDER BY p.is_inactive, p.id DESC")
                rows = cursor.fetchall()
                cursor.close()
                return [self._decorate_project_row(r) for r in rows]
        except Exception as e:
            print(f"[!] Error listing projects: {e}")
            return []

    def get_kvb_credit_by_project(self) -> List[Tuple[str, float]]:
        """Sum incoming client payments (KVB credit amounts) grouped by the
        raw project string on each transaction.

        Returns [(project_string, total_credit), ...]. The caller maps these
        free-text project strings onto canonical projects by stem. Only credit
        (cr_amount > 0) rows count — those are money received from clients.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT TRIM(project) AS project, COALESCE(SUM(cr_amount), 0) AS received "
                    "FROM kvb_transactions "
                    "WHERE cr_amount IS NOT NULL AND cr_amount > 0 "
                    "  AND project IS NOT NULL AND TRIM(project) != '' "
                    "GROUP BY TRIM(project)"
                )
                rows = cursor.fetchall()
                cursor.close()
                return [(r[0], float(r[1] or 0)) for r in rows]
        except Exception as e:
            print(f"[!] Error fetching KVB credit by project: {e}")
            return []

    def get_material_kg_by_project(self) -> Dict[int, float]:
        """Gross weight (kg) of purchase-bill material, grouped by project id.

        Every weight-unit line item converted to kg, split bills at each
        project's share — helpers/material_weight. Allocations are tagged in the
        canonical "<id> - NAME" form; untagged ones are skipped.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"SELECT a.project, COALESCE(SUM({alloc_kg_sql('b', 'a')}), 0) "
                    "FROM bill_project_allocations a "
                    "JOIN bill_invoices b ON b.id = a.invoice_id "
                    "WHERE a.project IS NOT NULL GROUP BY a.project"
                )
                rows = cursor.fetchall()
                cursor.close()
        except Exception as e:
            print(f"[!] Error fetching material weight by project: {e}")
            return {}
        out = {}
        for proj_str, kg in rows:
            m = re.match(r'^\s*(\d+)\s*-', proj_str or '')
            if m and kg:
                pid = int(m.group(1))
                out[pid] = out.get(pid, 0.0) + float(kg)
        return out

    def get_cash_total_by_project(self) -> Dict[int, float]:
        """Sum recorded cash client payments grouped by project id.

        Returns {project_id: total_cash}. Mirrors get_kvb_credit_by_project but
        keyed directly by the canonical project id (no string parsing needed —
        cash rows are tagged with the project id at entry time).
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT project_id, COALESCE(SUM(amount), 0) "
                    "FROM project_cash_payments GROUP BY project_id"
                )
                rows = cursor.fetchall()
                cursor.close()
                return {int(r[0]): float(r[1] or 0) for r in rows}
        except Exception as e:
            print(f"[!] Error fetching cash totals by project: {e}")
            return {}

    def list_cash_payments(self, project_id: int) -> List[Dict]:
        """Return individual cash payment rows for a project, newest first."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, project_id, amount, payment_date, note, created_at "
                    "FROM project_cash_payments WHERE project_id = %s "
                    "ORDER BY COALESCE(payment_date, DATE(created_at)) DESC, id DESC",
                    (project_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                for r in rows:
                    r['amount'] = float(r['amount'] or 0)
                    if r.get('payment_date') and hasattr(r['payment_date'], 'isoformat'):
                        r['payment_date'] = r['payment_date'].isoformat()
                    if r.get('created_at') and hasattr(r['created_at'], 'isoformat'):
                        r['created_at'] = r['created_at'].isoformat()
                return rows
        except Exception as e:
            print(f"[!] Error listing cash payments for {project_id}: {e}")
            return []

    def add_cash_payment(self, project_id: int, amount: float,
                         payment_date=None, note: str = None) -> Tuple[bool, Optional[str], Optional[int]]:
        """Record one cash client payment. Returns (ok, error, new_id)."""
        try:
            pay_date = self._parse_po_date(payment_date) if payment_date else None
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO project_cash_payments (project_id, amount, payment_date, note) "
                    "VALUES (%s, %s, %s, %s)",
                    (project_id, amount, pay_date, note)
                )
                conn.commit()
                new_id = cursor.lastrowid
                cursor.close()
                return True, None, new_id
        except mysql.connector.errors.IntegrityError:
            return False, 'project_not_found', None
        except Exception as e:
            return False, str(e), None

    def delete_cash_payment(self, project_id: int, payment_id: int) -> Tuple[bool, Optional[str]]:
        """Delete a single cash payment row, scoped to its project."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM project_cash_payments WHERE id = %s AND project_id = %s",
                    (payment_id, project_id)
                )
                conn.commit()
                affected = cursor.rowcount
                cursor.close()
                if affected == 0:
                    return False, 'not_found'
                return True, None
        except Exception as e:
            return False, str(e)

    def get_project(self, project_id: int) -> Optional[Dict]:
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(self._PROJECT_SELECT + " WHERE p.id = %s", (project_id,))
                row = cursor.fetchone()
                cursor.close()
                if row:
                    self._decorate_project_row(row)
                return row
        except Exception as e:
            print(f"[!] Error fetching project {project_id}: {e}")
            return None

    def find_project_by_stem(self, stem_name: str) -> Optional[Dict]:
        """Case-insensitive stem lookup."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, stem_name FROM projects WHERE LOWER(stem_name) = LOWER(%s)",
                    (stem_name,)
                )
                row = cursor.fetchone()
                cursor.close()
                return row
        except Exception as e:
            print(f"[!] Error finding project by stem: {e}")
            return None

    def create_project(self, project_id: int, stem_name: str,
                       po_filename: str = None, po_path: str = None,
                       project_type: str = 'project') -> Tuple[bool, Optional[str]]:
        """Insert a new project. Returns (ok, error_message).

        project_type is one of 'project' (a real client/site project),
        'design' (design-only work), or 'other' (internal expense head like
        office/factory/KVB/sridhar). is_project is stored in sync (1 only for
        'project') for backward compatibility.
        """
        if project_type not in self.VALID_PROJECT_TYPES:
            project_type = 'project'
        is_project = 1 if project_type == 'project' else 0
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO projects (id, stem_name, po_filename, po_path, is_project, project_type) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (project_id, stem_name, po_filename, po_path, is_project, project_type)
                )
                conn.commit()
                cursor.close()
                return True, None
        except mysql.connector.errors.IntegrityError as e:
            msg = str(e)
            if 'PRIMARY' in msg:
                return False, 'duplicate_id'
            if 'uk_stem_ci' in msg or 'stem_name' in msg:
                return False, 'duplicate_stem'
            return False, msg
        except Exception as e:
            return False, str(e)

    def set_project_type(self, project_id: int, project_type: str) -> Tuple[bool, Optional[str]]:
        """Change a registry entry's type to 'project', 'design' or 'other'.
        Keeps the legacy is_project boolean in sync (1 only for 'project')."""
        if project_type not in self.VALID_PROJECT_TYPES:
            return False, 'invalid_type'
        is_project = 1 if project_type == 'project' else 0
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE projects SET project_type = %s, is_project = %s WHERE id = %s",
                    (project_type, is_project, project_id)
                )
                conn.commit()
                affected = cursor.rowcount
                cursor.close()
                if affected == 0:
                    return False, 'not_found'
                return True, None
        except Exception as e:
            return False, str(e)

    def set_project_inactive(self, project_id: int, is_inactive: bool) -> Tuple[bool, Optional[str]]:
        """Mark a registry entry closed (inactive) or reopen it. Closed entries
        keep their type but sink into the registry's "Closed" section."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE projects SET is_inactive = %s WHERE id = %s",
                    (1 if is_inactive else 0, project_id)
                )
                conn.commit()
                affected = cursor.rowcount
                cursor.close()
                if affected == 0:
                    return False, 'not_found'
                return True, None
        except Exception as e:
            return False, str(e)

    def set_project_overhead(self, project_id: int, overhead: float) -> Tuple[bool, Optional[str]]:
        """Set a project's manually entered overhead cost.

        Overhead is money the bank/bill data can't account for (the client
        types it into their own sheet), so it is entered by hand and feeds the
        project's cost total.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                # Existence is checked via SELECT rather than rowcount: MySQL
                # reports 0 affected rows when the value written equals the one
                # already stored, so re-saving an unchanged overhead would
                # otherwise look like a missing project.
                cursor.execute("SELECT 1 FROM projects WHERE id = %s", (project_id,))
                if cursor.fetchone() is None:
                    cursor.close()
                    return False, 'not_found'
                cursor.execute(
                    "UPDATE projects SET overhead = %s WHERE id = %s",
                    (overhead, project_id)
                )
                conn.commit()
                cursor.close()
                return True, None
        except Exception as e:
            return False, str(e)

    # ------------------------------------------------------------------
    # Renaming / renumbering a registry entry
    # ------------------------------------------------------------------
    # Rows across the app point at a project by the TEXT tag "<id> - <STEM>"
    # (matched on the "<id> -" prefix, see helpers.projects), not by a foreign
    # key — so a new number or name has to be written into every tagged row, or
    # those rows silently fall out of the project. The child ledgers DO hold a
    # real FK (project_id -> projects.id, no ON UPDATE CASCADE), so a new number
    # moves those too. Everything happens in one transaction.
    PROJECT_TAG_TABLES = (
        'axis_transactions', 'kvb_transactions', 'transactions',
        'bill_invoices', 'bill_project_allocations', 'sales_invoices',
        'personal_transactions',
    )

    @staticmethod
    def _project_tag_regex(project_id: int) -> str:
        # "4 - KVB" / "4-KVB" / " 4 -KVB", but never "45 - X".
        return rf'^[[:space:]]*{int(project_id)}[[:space:]]*-'

    def _project_fk_tables(self, cursor) -> List[str]:
        cursor.execute(
            "SELECT DISTINCT TABLE_NAME FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME = 'projects' "
            "AND REFERENCED_COLUMN_NAME = 'id' AND COLUMN_NAME = 'project_id'"
        )
        return [r[0] for r in cursor.fetchall()]

    def _project_tag_tables(self, cursor) -> List[str]:
        cursor.execute(
            "SELECT TABLE_NAME FROM information_schema.COLUMNS c "
            "JOIN information_schema.TABLES t USING (TABLE_SCHEMA, TABLE_NAME) "
            "WHERE c.TABLE_SCHEMA = DATABASE() AND c.COLUMN_NAME = 'project' "
            "AND t.TABLE_TYPE = 'BASE TABLE'"
        )
        present = {r[0].lower() for r in cursor.fetchall()}
        return [t for t in self.PROJECT_TAG_TABLES if t in present]

    def project_rename_impact(self, project_id: int) -> Optional[Dict]:
        """What a rename of this entry would touch, without changing anything.

        Returns {'tagged': {table: {'rows': n, 'non_canonical': m}},
                 'linked': {table: n}, 'tagged_total': n}
        or None when the project doesn't exist.
        """
        project = self.get_project(project_id)
        if not project:
            return None
        display = project['display']
        rx = self._project_tag_regex(project_id)
        out = {'tagged': {}, 'linked': {}, 'tagged_total': 0}
        with self.get_connection() as conn:
            cursor = conn.cursor()
            for tbl in self._project_tag_tables(cursor):
                cursor.execute(
                    f"SELECT COUNT(*), SUM(TRIM(project) <> %s) FROM `{tbl}` "
                    f"WHERE project REGEXP %s",
                    (display, rx)
                )
                n, odd = cursor.fetchone()
                if n:
                    out['tagged'][tbl] = {'rows': int(n), 'non_canonical': int(odd or 0)}
                    out['tagged_total'] += int(n)
            for tbl in self._project_fk_tables(cursor):
                cursor.execute(f"SELECT COUNT(*) FROM `{tbl}` WHERE project_id = %s", (project_id,))
                n = cursor.fetchone()[0]
                if n:
                    out['linked'][tbl] = int(n)
            cursor.close()
        return out

    def rename_project(self, project_id: int, new_id: int,
                       new_stem: str) -> Tuple[bool, Optional[str], Optional[Dict]]:
        """Give a registry entry a new number and/or name, and carry every row
        that points at it along. All-or-nothing.

        Returns (ok, error_code, report). error_code is one of 'not_found',
        'duplicate_id', 'duplicate_stem', 'unchanged' or a DB message. report:
        {'old': '<id> - STEM', 'new': '<id> - STEM',
         'tagged': {table: rows}, 'linked': {table: rows}}
        """
        project = self.get_project(project_id)
        if not project:
            return False, 'not_found', None
        new_stem = (new_stem or '').strip().upper()
        new_display = f"{int(new_id)} - {new_stem}"
        if int(new_id) == int(project_id) and new_stem == project['stem_name']:
            return False, 'unchanged', None

        report = {'old': project['display'], 'new': new_display,
                  'tagged': {}, 'linked': {}}
        rx = self._project_tag_regex(project_id)
        renumber = int(new_id) != int(project_id)
        with self.get_connection() as conn:
            return self._rename_project_txn(conn, project_id, int(new_id), new_stem,
                                            new_display, rx, renumber, report)

    def _rename_project_txn(self, conn, project_id, new_id, new_stem, new_display,
                            rx, renumber, report):
        cursor = conn.cursor()
        fk_off = False
        try:
            conn.start_transaction()
            # Clashes are checked inside the transaction, with the row locked,
            # so two people renaming at once can't both pass the check.
            cursor.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE", (project_id,))
            if cursor.fetchone() is None:
                conn.rollback()
                return False, 'not_found', None
            if renumber:
                cursor.execute("SELECT stem_name FROM projects WHERE id = %s", (new_id,))
                if cursor.fetchone() is not None:
                    conn.rollback()
                    return False, 'duplicate_id', None
                # A tag already using the new number would be swept into this
                # project by the "<id> -" prefix match: refuse rather than merge.
                for tbl in self._project_tag_tables(cursor):
                    cursor.execute(f"SELECT 1 FROM `{tbl}` WHERE project REGEXP %s LIMIT 1",
                                   (self._project_tag_regex(new_id),))
                    if cursor.fetchone() is not None:
                        conn.rollback()
                        return False, 'id_in_use', {'table': tbl}
            cursor.execute(
                "SELECT id FROM projects WHERE LOWER(stem_name) = LOWER(%s) AND id <> %s",
                (new_stem, project_id)
            )
            if cursor.fetchone() is not None:
                conn.rollback()
                return False, 'duplicate_stem', None

            if renumber:
                # The ledgers' FKs have no ON UPDATE CASCADE. Checks are off for
                # this session only, and every child row is moved in the same
                # transaction as the parent, so nothing is ever left dangling.
                cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
                fk_off = True
                for tbl in self._project_fk_tables(cursor):
                    cursor.execute(f"UPDATE `{tbl}` SET project_id = %s WHERE project_id = %s",
                                   (new_id, project_id))
                    if cursor.rowcount:
                        report['linked'][tbl] = cursor.rowcount
            cursor.execute("UPDATE projects SET id = %s, stem_name = %s WHERE id = %s",
                           (new_id, new_stem, project_id))
            if fk_off:
                cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
                fk_off = False

            for tbl in self._project_tag_tables(cursor):
                cursor.execute(f"UPDATE `{tbl}` SET project = %s WHERE project REGEXP %s",
                               (new_display, rx))
                if cursor.rowcount:
                    report['tagged'][tbl] = cursor.rowcount
            conn.commit()
            return True, None, report
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            return False, str(e), None
        finally:
            if fk_off:
                try:
                    cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
                except Exception:
                    pass
            try:
                cursor.close()
            except Exception:
                pass

    # ── PO documents ─────────────────────────────────────────────────────────
    # Each row of project_pos is one PO document: its file plus the gist read
    # off it. See ensure_project_pos_table.

    @staticmethod
    def _sync_po_mirror(cursor, project_id: int):
        """Point projects.po_filename/po_path at the first document with a file
        (or clear them), so has_po and the older readers stay truthful."""
        cursor.execute(
            "SELECT po_filename, po_path FROM project_pos "
            "WHERE project_id = %s AND po_path IS NOT NULL ORDER BY id LIMIT 1",
            (project_id,))
        row = cursor.fetchone()
        if isinstance(row, dict):
            row = (row['po_filename'], row['po_path'])
        cursor.execute("UPDATE projects SET po_filename = %s, po_path = %s WHERE id = %s",
                       (row[0] if row else None, row[1] if row else None, project_id))

    def add_project_po_doc(self, project_id: int, po_filename: Optional[str],
                           po_path: Optional[str],
                           label: Optional[str] = None) -> Tuple[Optional[int], Optional[str]]:
        """Add a PO document to a project. Returns (doc_id, None) or (None, error).

        Its gist starts as 'failed / Not processed yet' and is filled in by the
        extraction that follows the upload."""
        self.ensure_project_pos_table()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id FROM projects WHERE id = %s FOR UPDATE", (project_id,))
                if cursor.fetchone() is None:
                    conn.rollback()
                    cursor.close()
                    return None, 'missing_project'
                cursor.execute(
                    "INSERT INTO project_pos (project_id, label, po_filename, po_path, "
                    "  source_filename, extraction_status, extraction_error) "
                    "VALUES (%s, %s, %s, %s, %s, 'failed', 'Not processed yet')",
                    (project_id, (label or '').strip() or None, po_filename, po_path, po_filename))
                doc_id = cursor.lastrowid
                self._sync_po_mirror(cursor, project_id)
                conn.commit()
                cursor.close()
                return doc_id, None
        except Exception as e:
            return None, str(e)

    def replace_project_po_doc_file(self, project_id: int, doc_id: int, po_filename: str,
                                    po_path: str) -> Tuple[Optional[str], Optional[str]]:
        """Swap the file behind one PO document, returning the old path.

        A PO does get superseded — a revised document from the client, or a
        fresh order replacing it. The caller keeps the old file on disk (upload
        names are timestamped, so nothing is overwritten) rather than deleting
        a document that bills may already cite.
        """
        self.ensure_project_pos_table()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT po_path FROM project_pos WHERE id = %s AND project_id = %s",
                               (doc_id, project_id))
                row = cursor.fetchone()
                if not row:
                    cursor.close()
                    return None, 'missing_document'
                old_path = row[0]
                cursor.execute("UPDATE project_pos SET po_filename = %s, po_path = %s "
                               "WHERE id = %s", (po_filename, po_path, doc_id))
                self._sync_po_mirror(cursor, project_id)
                conn.commit()
                cursor.close()
                return old_path, None
        except Exception as e:
            return None, str(e)

    def delete_project_po_doc(self, project_id: int, doc_id: int) -> Tuple[bool, Optional[str]]:
        """Remove one PO document (its gist goes; the file stays on disk)."""
        self.ensure_project_pos_table()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM project_pos WHERE id = %s AND project_id = %s",
                               (doc_id, project_id))
                if cursor.rowcount == 0:
                    conn.rollback()
                    cursor.close()
                    return False, 'not_found'
                self._sync_po_mirror(cursor, project_id)
                conn.commit()
                cursor.close()
                return True, None
        except Exception as e:
            return False, str(e)

    def resolve_po_doc_id(self, project_id: int, doc_id=None) -> Tuple[Optional[int], Optional[str]]:
        """The document a per-document action means: the one named, or the only
        one there is. Returns (doc_id, None) or (None, 'no_document' |
        'doc_id_required' | 'not_found')."""
        docs = [d['id'] for d in self.list_project_po_docs(project_id)]
        if doc_id not in (None, ''):
            try:
                doc_id = int(doc_id)
            except (TypeError, ValueError):
                return None, 'not_found'
            return (doc_id, None) if doc_id in docs else (None, 'not_found')
        if not docs:
            return None, 'no_document'
        if len(docs) > 1:
            return None, 'doc_id_required'
        return docs[0], None

    # ── Project PO gist (project_pos) ────────────────────────

    @staticmethod
    def _parse_po_date(value):
        """Accept 'DD-MM-YYYY' / 'DD-MMM-YYYY' (or a few common forms) -> date / None."""
        if not value:
            return None
        s = str(value).strip()
        for fmt in ('%d-%b-%Y', '%d-%B-%Y', '%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    def upsert_project_po(self, project_id: int, data: dict, *, doc_id: int,
                          model: Optional[str] = None,
                          status: str = 'success',
                          error: Optional[str] = None,
                          raw_json: Optional[str] = None,
                          source_filename: Optional[str] = None,
                          force: bool = False) -> Tuple[bool, Optional[str]]:
        """Write the extracted gist onto one PO document.

        A document previously edited by hand (extraction_status='manual') is
        left untouched unless force=True, so a reprocess can't silently clobber
        a manual correction.
        """
        self.ensure_project_pos_table()
        data = data or {}
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT extraction_status FROM project_pos WHERE id = %s AND project_id = %s",
                    (doc_id, project_id))
                existing = cursor.fetchone()
                if not existing:
                    cursor.close()
                    return False, 'missing_document'
                if not force and existing[0] == 'manual':
                    cursor.close()
                    return False, 'manual_locked'

                cursor.execute(
                    """
                    UPDATE project_pos SET
                        po_number = %s, po_date = %s, client_name = %s, currency = %s,
                        taxable_value = %s, total_tax = %s, total_value = %s,
                        amount_in_words = %s, line_item_count = %s, line_items = %s,
                        payment_terms = %s, source_filename = %s, extracted_model = %s,
                        extraction_status = %s, extraction_error = %s, raw_json = %s
                    WHERE id = %s
                    """,
                    (
                        data.get('po_number') or None,
                        self._parse_po_date(data.get('po_date')),
                        data.get('client_name') or None,
                        data.get('currency') or 'INR',
                        data.get('taxable_value') or 0,
                        data.get('total_tax') or 0,
                        data.get('total_value') or 0,
                        data.get('amount_in_words') or None,
                        int(data.get('line_item_count') or 0),
                        (json.dumps(data.get('line_items'), ensure_ascii=False)
                         if data.get('line_items') else None),
                        data.get('payment_terms') or None,
                        source_filename,
                        model,
                        status,
                        error,
                        raw_json,
                        doc_id,
                    )
                )
                conn.commit()
                cursor.close()
                return True, None
        except Exception as e:
            return False, str(e)

    _PO_DOC_COLUMNS = (
        "id, project_id, label, po_filename, po_path, po_number, po_date, client_name, "
        "currency, taxable_value, total_tax, total_value, amount_in_words, "
        "line_item_count, line_items, payment_terms, source_filename, "
        "extracted_model, extraction_status, extraction_error, created_at, updated_at")

    @staticmethod
    def _decorate_po_doc(row: Dict) -> Dict:
        for k in ('taxable_value', 'total_tax', 'total_value'):
            if row.get(k) is not None:
                row[k] = float(row[k])
        for k in ('po_date', 'created_at', 'updated_at'):
            if row.get(k) is not None and hasattr(row[k], 'isoformat'):
                row[k] = row[k].isoformat()
        # line_items is stored as a JSON string -> hand back a list.
        try:
            row['line_items'] = json.loads(row['line_items']) if row.get('line_items') else []
        except (ValueError, TypeError):
            row['line_items'] = []
        row['has_file'] = bool(row.get('po_path'))
        return row

    def list_project_po_docs(self, project_id: int) -> List[Dict]:
        """Every PO document on a project, oldest first."""
        self.ensure_project_pos_table()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(f"SELECT {self._PO_DOC_COLUMNS} FROM project_pos "
                               "WHERE project_id = %s ORDER BY id", (project_id,))
                rows = cursor.fetchall()
                cursor.close()
                return [self._decorate_po_doc(r) for r in rows]
        except Exception as e:
            print(f"[!] Error listing PO documents for {project_id}: {e}")
            return []

    def get_project_po(self, project_id: int) -> Optional[Dict]:
        """The project's PO baseline: all its documents rolled into one gist.

        With one document this is exactly that document's gist. With several,
        the figures are summed, the line items run on in document order, and
        the identifying fields join; `documents` carries each one as read, for
        the places that show them separately. None when there are none.
        """
        docs = self.list_project_po_docs(project_id)
        if not docs:
            return None
        if len(docs) == 1:
            out = dict(docs[0])
            out['documents'] = docs
            return out

        def joined(key):
            seen = []
            for d in docs:
                v = (str(d.get(key) or '')).strip()
                if v and v not in seen:
                    seen.append(v)
            return ', '.join(seen) or None

        statuses = {d.get('extraction_status') for d in docs}
        failed = [d for d in docs if d.get('extraction_status') == 'failed']
        items = []
        for d in docs:
            items.extend(d['line_items'])
        dates = sorted(d['po_date'] for d in docs if d.get('po_date'))
        return {
            'project_id': project_id,
            'po_number': joined('po_number'),
            'po_date': dates[0] if dates else None,
            'client_name': joined('client_name'),
            'currency': joined('currency') or 'INR',
            'taxable_value': round(sum(d.get('taxable_value') or 0 for d in docs), 2),
            'total_tax': round(sum(d.get('total_tax') or 0 for d in docs), 2),
            'total_value': round(sum(d.get('total_value') or 0 for d in docs), 2),
            'amount_in_words': None,
            'line_item_count': sum(int(d.get('line_item_count') or 0) for d in docs),
            'line_items': items,
            'payment_terms': joined('payment_terms'),
            'source_filename': joined('po_filename'),
            'extracted_model': joined('extracted_model'),
            'extraction_status': ('failed' if failed else
                                  'manual' if 'manual' in statuses else 'success'),
            'extraction_error': (f"{len(failed)} of {len(docs)} documents could not be read"
                                 if failed else None),
            'documents': docs,
        }

    # Every figure po_processor can pull off a line of the ORDER table, so the
    # editor can hand back a corrected copy of exactly what was extracted.
    # gst_rate/tax_amount are editor-only: the extractor doesn't read a per-line
    # tax split, but the document often prices GST per line, so a correction has
    # somewhere to land instead of being forced up into the header total.
    PO_LINE_ITEM_TEXT_FIELDS = ('description', 'unit')
    PO_LINE_ITEM_NUM_FIELDS = ('quantity', 'rate', 'amount', 'gst_rate', 'tax_amount')

    @classmethod
    def _sanitize_po_line_items(cls, value) -> List[Dict]:
        """Coerce a client-supplied line-item list into the stored shape.

        Raises ValueError on anything that isn't a list of item objects, so the
        caller reports it as a bad field rather than writing junk JSON. A row
        with neither a description nor a single figure is dropped — that's a
        draft row the user tabbed through — mirroring po_processor's normalizer.
        """
        if value is None:
            return []
        if isinstance(value, str):
            value = json.loads(value)  # ValueError propagates to the caller
        if not isinstance(value, list):
            raise ValueError('line_items must be a list')
        if len(value) > 500:
            raise ValueError('too many line items')

        items = []
        for raw in value:
            if not isinstance(raw, dict):
                raise ValueError('each line item must be an object')
            item = {}
            for f in cls.PO_LINE_ITEM_TEXT_FIELDS:
                item[f] = str(raw.get(f) or '').strip()[:1000]
            for f in cls.PO_LINE_ITEM_NUM_FIELDS:
                v = raw.get(f)
                if v is None or (isinstance(v, str) and not v.strip()):
                    item[f] = None
                    continue
                item[f] = round(float(str(v).replace(',', '').strip()), 2)
            if not item['description'] and all(
                    item[f] is None for f in cls.PO_LINE_ITEM_NUM_FIELDS):
                continue
            items.append(item)
        return items

    def update_project_po_fields(self, project_id: int, fields: dict,
                                 doc_id: Optional[int] = None) -> Tuple[bool, Optional[str]]:
        """Apply user-corrected gist fields to one PO document; flips its
        extraction_status to 'manual'.

        doc_id may be left out when the project has one document (or none: a
        contract typed in with no document behind it becomes a file-less one).
        Only a whitelist of gist columns is writable.
        """
        self.ensure_project_pos_table()
        fields = dict(fields or {})
        # The count is derived from the items themselves whenever they're sent,
        # so the two can't drift into disagreeing about the same document.
        if 'line_items' in fields:
            fields.pop('line_item_count', None)
        allowed = {
            'label': lambda v: (str(v).strip()[:255] or None),
            'po_number': lambda v: (str(v).strip() or None),
            'po_date': self._parse_po_date,
            'client_name': lambda v: (str(v).strip() or None),
            'currency': lambda v: (str(v).strip() or 'INR'),
            'taxable_value': lambda v: float(v or 0),
            'total_tax': lambda v: float(v or 0),
            'total_value': lambda v: float(v or 0),
            'amount_in_words': lambda v: (str(v).strip() or None),
            'line_item_count': lambda v: int(v or 0),
            'payment_terms': lambda v: (str(v).strip() or None),
        }
        sets, params = [], []
        for key, coerce in allowed.items():
            if key in fields:
                try:
                    params.append(coerce(fields[key]))
                except (ValueError, TypeError):
                    return False, f'invalid value for {key}'
                sets.append(f"{key} = %s")

        # Line items travel as a list but land as a JSON string in one LONGTEXT
        # column, and bring their own count with them.
        if 'line_items' in fields:
            try:
                items = self._sanitize_po_line_items(fields['line_items'])
            except (ValueError, TypeError):
                return False, 'invalid value for line_items'
            sets.append("line_items = %s")
            params.append(json.dumps(items, ensure_ascii=False) if items else None)
            sets.append("line_item_count = %s")
            params.append(len(items))

        if not sets:
            return False, 'no_editable_fields'
        # Naming a document isn't correcting what was read off it.
        if any(k in fields for k in allowed if k != 'label') or 'line_items' in fields:
            sets.append("extraction_status = 'manual'")

        if doc_id is None:
            doc_id, err = self.resolve_po_doc_id(project_id)
            if err == 'no_document':
                doc_id, err = self.add_project_po_doc(project_id, None, None)
            if err:
                return False, err
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE project_pos SET {', '.join(sets)} WHERE id = %s AND project_id = %s",
                    tuple(params) + (int(doc_id), project_id)
                )
                if cursor.rowcount == 0:
                    cursor.execute("SELECT 1 FROM project_pos WHERE id = %s AND project_id = %s",
                                   (int(doc_id), project_id))
                    if cursor.fetchone() is None:
                        conn.rollback()
                        cursor.close()
                        return False, 'not_found'
                conn.commit()
                cursor.close()
                return True, None
        except Exception as e:
            return False, str(e)

    # ── PO ledger CRUD: one implementation for variations and actuals ───────
    # See PO_LEDGERS for what the two are and why they share everything below.
    # `kind` is never user input — the routes map a fixed URL slug onto it — so
    # interpolating spec['table'] into these statements can't be reached by a
    # caller. _ledger() raises on anything unknown regardless.

    @staticmethod
    def _ledger_row(kind: str, r: Dict) -> Dict:
        for k in ('quantity', 'rate', 'gst_rate', 'basic_amount', 'tax_amount', 'total_amount'):
            if r.get(k) is not None:
                r[k] = float(r[k])
        for k in (DatabaseManager._ledger(kind)['date_col'], 'created_at', 'updated_at'):
            if r.get(k) is not None and hasattr(r[k], 'isoformat'):
                r[k] = r[k].isoformat()
        return r

    @classmethod
    def _ledger_select(cls, kind: str) -> str:
        spec = cls._ledger(kind)
        return (
            "SELECT id, project_id, description, quantity, unit, rate, gst_rate, "
            f"       basic_amount, tax_amount, total_amount, {spec['date_col']}, "
            "       created_at, updated_at "
            f"FROM {spec['table']}"
        )

    def list_po_ledger(self, project_id: int, kind: str) -> List[Dict]:
        """Every row of one ledger for a project, oldest first (the order added).

        No ensure-table here: both ledgers are created at startup (the
        ensure_projects_table chain), and this read runs twice per
        _po_summary_for_response — i.e. on every committed cell edit in the
        grid — so a CREATE TABLE IF NOT EXISTS round trip on each would double
        that hot path's latency for a table that always already exists. The
        write paths still ensure, so a genuinely cold table self-heals on first
        insert; a read against one simply returns [] via the except below.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(
                    self._ledger_select(kind) + " WHERE project_id = %s ORDER BY id",
                    (project_id,)
                )
                rows = cursor.fetchall()
                cursor.close()
                return [self._ledger_row(kind, r) for r in rows]
        except Exception as e:
            print(f"[!] Error listing PO {kind}s for {project_id}: {e}")
            return []

    def _coerce_ledger_row(self, kind: str, fields: dict) -> Tuple[Optional[Dict], Optional[str]]:
        """Validate + price one ledger payload. Returns (values, error)."""
        spec = self._ledger(kind)
        try:
            quantity = float(fields.get('quantity') or 0)
            rate = float(fields.get('rate') or 0)
        except (ValueError, TypeError):
            return None, 'quantity and rate must be numbers'
        # A line the auditor marked N/A arrives as 0 and must stay 0; a line that
        # says nothing about GST is priced at the standard rate. resolve_ledger_gst_rate
        # owns that distinction so the merge in update_po_ledger_row can't blur it.
        gst_rate, err = resolve_ledger_gst_rate(fields.get('gst_rate'))
        if err:
            return None, err
        # Negatives are legal in both fields of both ledgers: a discount or a
        # deduction is a line that reduces the total, typed as a minus on the
        # weight or the rate. compute_ledger_amounts makes either sign (or both)
        # a reduction, so two minuses can't cancel into an addition.
        if not (math.isfinite(quantity) and math.isfinite(rate)):
            return None, 'quantity and rate must be numbers'
        description = str(fields.get('description') or '').strip()
        if not description:
            return None, 'description is required'
        basic, tax, total = compute_ledger_amounts(quantity, rate, gst_rate)
        return {
            'description': description[:500],
            'quantity': quantity,
            'unit': (str(fields.get('unit') or '').strip() or None),
            'rate': rate,
            'gst_rate': gst_rate,
            'basic_amount': basic,
            'tax_amount': tax,
            'total_amount': total,
            'entry_date': self._parse_po_date(
                fields.get(spec['date_col']) or fields.get('entry_date')),
        }, None

    def _check_ledger_total(self, project_id: int, kind: str, *,
                            drop_id: Optional[int] = None,
                            add_total: float = 0.0) -> Optional[str]:
        """Refuse a change that would leave a no_negative_total ledger below zero.

        The ledger's total after the change is the stored rows, less `drop_id`
        (the row being replaced or deleted), plus `add_total` (its new value).
        A change is refused only if it lands below zero *and* is lower than
        where the ledger already stands, so a total that is somehow negative
        already (written before this rule) can still be edited back upward.
        """
        if not self._ledger(kind).get('no_negative_total'):
            return None
        rows = self.list_po_ledger(project_id, kind)
        before = round(sum(float(r.get('total_amount') or 0) for r in rows), 2)
        after = round(sum(float(r.get('total_amount') or 0) for r in rows
                          if r['id'] != drop_id) + float(add_total or 0), 2)
        if after < 0 and after < before:
            return (f'This would take the actuals total below zero (to {after:,.2f}). '
                    'Discounts and deductions can reduce the final PO value to zero, '
                    'not past it.')
        return None

    def add_po_ledger_row(self, project_id: int, kind: str,
                          fields: dict) -> Tuple[Optional[Dict], Optional[str]]:
        """Record one ledger row. Returns (row, error)."""
        spec = self._ledger(kind)
        self.ensure_po_ledger_table(kind)
        values, err = self._coerce_ledger_row(kind, fields)
        if err:
            return None, err
        err = self._check_ledger_total(project_id, kind, add_total=values['total_amount'])
        if err:
            return None, err
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"INSERT INTO {spec['table']} "
                    "(project_id, description, quantity, unit, rate, gst_rate, "
                    f" basic_amount, tax_amount, total_amount, {spec['date_col']}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (project_id, values['description'], values['quantity'], values['unit'],
                     values['rate'], values['gst_rate'], values['basic_amount'],
                     values['tax_amount'], values['total_amount'], values['entry_date'])
                )
                new_id = cursor.lastrowid
                conn.commit()
                cursor.close()
        except Exception as e:
            return None, str(e)
        return self.get_po_ledger_row(kind, new_id), None

    def get_po_ledger_row(self, kind: str, row_id: int) -> Optional[Dict]:
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor(dictionary=True)
                cursor.execute(self._ledger_select(kind) + " WHERE id = %s", (row_id,))
                row = cursor.fetchone()
                cursor.close()
                return self._ledger_row(kind, row) if row else None
        except Exception as e:
            print(f"[!] Error fetching PO {kind} {row_id}: {e}")
            return None

    def update_po_ledger_row(self, project_id: int, kind: str, row_id: int,
                             fields: dict) -> Tuple[Optional[Dict], Optional[str]]:
        """Re-price and save one ledger row. Scoped by project_id so a stale
        modal can't reach a row belonging to some other project."""
        spec = self._ledger(kind)
        self.ensure_po_ledger_table(kind)
        existing = self.get_po_ledger_row(kind, row_id)
        if not existing or existing['project_id'] != project_id:
            return None, 'not_found'
        # Merge over the stored row: the grid sends one field at a time, and the
        # amounts have to be re-derived from the *combined* qty/rate, not from
        # whichever half happens to be in this request.
        merged = {**existing, **fields}
        values, err = self._coerce_ledger_row(kind, merged)
        if err:
            return None, err
        err = self._check_ledger_total(project_id, kind, drop_id=row_id,
                                       add_total=values['total_amount'])
        if err:
            return None, err
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE {spec['table']} SET description = %s, quantity = %s, "
                    "unit = %s, rate = %s, gst_rate = %s, basic_amount = %s, "
                    f"tax_amount = %s, total_amount = %s, {spec['date_col']} = %s "
                    "WHERE id = %s AND project_id = %s",
                    (values['description'], values['quantity'], values['unit'], values['rate'],
                     values['gst_rate'], values['basic_amount'], values['tax_amount'],
                     values['total_amount'], values['entry_date'], row_id, project_id)
                )
                conn.commit()
                cursor.close()
        except Exception as e:
            return None, str(e)
        return self.get_po_ledger_row(kind, row_id), None

    def delete_po_ledger_row(self, project_id: int, kind: str,
                             row_id: int) -> Tuple[bool, Optional[str]]:
        spec = self._ledger(kind)
        self.ensure_po_ledger_table(kind)
        # Removing a positive line can strand the discounts below zero too.
        err = self._check_ledger_total(project_id, kind, drop_id=row_id)
        if err:
            return False, err
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"DELETE FROM {spec['table']} WHERE id = %s AND project_id = %s",
                    (row_id, project_id)
                )
                deleted = cursor.rowcount
                conn.commit()
                cursor.close()
                # Unlike an UPDATE, a DELETE's rowcount is unambiguous: 0 rows
                # means the row genuinely wasn't there.
                return (True, None) if deleted else (False, 'not_found')
        except Exception as e:
            return False, str(e)

    def clear_po_ledger(self, project_id: int, kind: str) -> Tuple[int, Optional[str]]:
        """Empty one ledger for a project. Returns (rows_deleted, error).

        Only one caller has any business doing this: replacing the PO with a
        *different* order. Variations and actuals are both written against a
        specific contract — a variation is a delta on that PO's scope and an
        actual is that PO's scope as measured — so carrying them over onto an
        unrelated order would quietly restate the new contract by the old one's
        history. Row-at-a-time deletion is the only route for everything else,
        so a misclick in the grid can still only cost one line.
        """
        spec = self._ledger(kind)
        self.ensure_po_ledger_table(kind)
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"DELETE FROM {spec['table']} WHERE project_id = %s", (project_id,))
                deleted = cursor.rowcount
                conn.commit()
                cursor.close()
                return deleted, None
        except Exception as e:
            return 0, str(e)

    def update_bill(self, invoice_id: int, bill_data: Dict) -> Tuple[bool, Optional[str]]:
        """
        Update a bill invoice and its line items in the database.

        Args:
            invoice_id: The ID of the invoice to update
            bill_data: Updated bill data with all fields and line_items

        Returns:
            Tuple of (success, error_message)
        """
        # Parse invoice date
        invoice_date = _parse_invoice_date(bill_data.get('invoice_date', ''))

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                conn.autocommit = False

                # Update main invoice record
                update_query = """
                UPDATE bill_invoices SET
                    invoice_number = %s,
                    invoice_date = %s,
                    irn = %s,
                    ack_number = %s,
                    eway_bill_number = %s,
                    vendor_name = %s,
                    vendor_gstin = %s,
                    vendor_address = %s,
                    vendor_state = %s,
                    vendor_pan = %s,
                    vendor_phone = %s,
                    vendor_bank_name = %s,
                    vendor_bank_account = %s,
                    vendor_bank_ifsc = %s,
                    buyer_name = %s,
                    buyer_gstin = %s,
                    buyer_address = %s,
                    buyer_state = %s,
                    ship_to_name = %s,
                    ship_to_address = %s,
                    subtotal = %s,
                    total_cgst = %s,
                    total_sgst = %s,
                    total_igst = %s,
                    other_charges = %s,
                    round_off = %s,
                    total_amount = %s,
                    amount_in_words = %s,
                    vehicle_number = %s,
                    transporter_name = %s,
                    project = %s,
                    validation_status = %s,
                    validation_diff = %s,
                    validation_notes = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                """

                # Re-validate from the updated numbers so every edit / reprocess
                # refreshes the reconciliation verdict (validate_db_row reads the
                # same flat keys this update writes).
                validation = validate_db_row(bill_data, bill_data.get('line_items', []))

                cursor.execute(update_query, (
                    _fit(bill_data.get('invoice_number', ''), 100),
                    invoice_date,
                    _fit(bill_data.get('irn', ''), 255),
                    _fit(bill_data.get('ack_number', ''), 100),
                    _fit(bill_data.get('eway_bill_number', ''), 100),
                    _fit(bill_data.get('vendor_name', ''), 255),
                    _fit(bill_data.get('vendor_gstin', ''), 20),
                    bill_data.get('vendor_address', ''),
                    _fit(bill_data.get('vendor_state', ''), 100),
                    _fit(bill_data.get('vendor_pan', ''), 20),
                    _fit(bill_data.get('vendor_phone', ''), 50),
                    _fit(bill_data.get('vendor_bank_name', ''), 255),
                    _fit(bill_data.get('vendor_bank_account', ''), 50),
                    _fit(bill_data.get('vendor_bank_ifsc', ''), 20),
                    _fit(bill_data.get('buyer_name', ''), 255),
                    _fit(bill_data.get('buyer_gstin', ''), 20),
                    bill_data.get('buyer_address', ''),
                    _fit(bill_data.get('buyer_state', ''), 100),
                    _fit(bill_data.get('ship_to_name', ''), 255),
                    bill_data.get('ship_to_address', ''),
                    float(bill_data.get('subtotal', 0) or 0),
                    float(bill_data.get('total_cgst', 0) or 0),
                    float(bill_data.get('total_sgst', 0) or 0),
                    float(bill_data.get('total_igst', 0) or 0),
                    float(bill_data.get('other_charges', 0) or 0),
                    float(bill_data.get('round_off', 0) or 0),
                    float(bill_data.get('total_amount', 0) or 0),
                    bill_data.get('amount_in_words', ''),
                    _fit(bill_data.get('vehicle_number', ''), 50),
                    _fit(bill_data.get('transporter_name', ''), 255),
                    bill_data.get('project', '') or None,
                    validation['status'],
                    validation['diff'],
                    notes_from_result(validation),
                    invoice_id
                ))

                # Delete existing line items
                cursor.execute("DELETE FROM bill_line_items WHERE invoice_id = %s", (invoice_id,))

                # Insert updated line items
                line_items = bill_data.get('line_items', [])
                if line_items:
                    line_item_query = """
                    INSERT INTO bill_line_items (
                        invoice_id, sl_no, description, hsn_sac_code, quantity, uom,
                        rate_per_unit, discount_percent, discount_amount, taxable_value,
                        cgst_rate, cgst_amount, sgst_rate, sgst_amount, igst_rate, igst_amount, amount
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """

                    for idx, item in enumerate(line_items):
                        if item.get('description'):  # Only insert if has description
                            cursor.execute(line_item_query, (
                                invoice_id,
                                item.get('sl_no', idx + 1),
                                item.get('description', ''),
                                _fit(item.get('hsn_sac_code', ''), 20),
                                float(item.get('quantity', 0) or 0),
                                _fit(item.get('uom', ''), 20),
                                float(item.get('rate_per_unit', 0) or 0),
                                float(item.get('discount_percent', 0) or 0),
                                float(item.get('discount_amount', 0) or 0),
                                float(item.get('taxable_value', 0) or 0),
                                float(item.get('cgst_rate', 0) or 0),
                                float(item.get('cgst_amount', 0) or 0),
                                float(item.get('sgst_rate', 0) or 0),
                                float(item.get('sgst_amount', 0) or 0),
                                float(item.get('igst_rate', 0) or 0),
                                float(item.get('igst_amount', 0) or 0),
                                float(item.get('amount', 0) or 0)
                            ))

                # Keep the unsplit default allocation in sync with the edited
                # project / money columns (no-op for split bills).
                self._resync_default_allocation(cursor, invoice_id)

                conn.commit()
                cursor.close()

                print(f"[+] Updated bill ID: {invoice_id}")
                return True, None

        except Exception as e:
            print(f"[!] Error updating bill: {e}")
            import traceback
            traceback.print_exc()
            return False, str(e)


# ============================================================================
# Helper Functions
# ============================================================================

def test_connection(config: DatabaseConfig = None) -> bool:
    """Test database connection"""
    db = DatabaseManager(config)
    connected = db.connect()
    if connected:
        db.disconnect()
    return connected


def process_and_insert_statement(file_path: str, db: DatabaseManager) -> Dict:
    """Process a bank statement and insert into database"""
    from bank_statement_processor import process_bank_statement
    import os

    try:
        print(f"[*] Processing: {file_path}")
        df = process_bank_statement(file_path)

        print(f"[*] Inserting {len(df)} transactions...")
        results = db.insert_transactions_bulk(df)

        db.log_upload(
            filename=os.path.basename(file_path),
            records_processed=results['total'],
            records_inserted=results['inserted'],
            records_duplicated=results['duplicates'],
            status='success' if results['errors'] == 0 else 'partial',
            error_message='; '.join(results['error_messages'][:5]) if results['error_messages'] else None
        )

        print(f"[+] Done: {results['inserted']} inserted, {results['duplicates']} duplicates")
        return results

    except Exception as e:
        print(f"[!] Error: {e}")
        return {'total': 0, 'inserted': 0, 'duplicates': 0, 'errors': 1, 'error_messages': [str(e)]}


if __name__ == "__main__":
    print("=" * 60)
    print("DATABASE CONNECTION TEST")
    print("=" * 60)

    if test_connection():
        print("\n[+] Connection successful!")
        db = DatabaseManager()
        if db.connect():
            print(f"[*] Transactions: {db.get_transaction_count()}")
            db.disconnect()
    else:
        print("\n[!] Connection failed!")
