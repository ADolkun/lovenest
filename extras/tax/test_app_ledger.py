"""Money back on spending — ADR 0086's spending offsets and ADR 0033's reimbursement
allocations — stays out of income and comes off write-offs. Income counts what user
P&L counts; write-offs keep their own inclusion rules.

The query tests need Postgres: point TAX_TEST_DATABASE_URL at a disposable
database. Every table is TEMP, so nothing outlives the test's session.
"""

import ast
import os
import pathlib
import re
import unittest
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any, override
from unittest import mock

import app
import psycopg
from psycopg import sql

TEST_DB = os.environ.get("TAX_TEST_DATABASE_URL", "")
BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend" / "app"
SEMANTICS = BACKEND / "services" / "transaction_semantics.py"
WS = str(uuid.uuid4())

SCHEMA = """
CREATE TEMP TABLE accounts (
    id uuid PRIMARY KEY,
    type text NOT NULL,
    external_id text,
    connection_id uuid,
    is_closed boolean NOT NULL DEFAULT false
);
CREATE TEMP TABLE asset_groups (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL,
    account_id uuid,
    tax_treatment text NOT NULL
);
CREATE TEMP TABLE assets (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL,
    group_id uuid,
    connection_id uuid,
    account_external_id text,
    ticker text
);
CREATE TEMP TABLE category_groups (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TEMP TABLE categories (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    group_id uuid,
    is_income boolean NOT NULL DEFAULT false,
    is_ignored boolean NOT NULL DEFAULT false,
    treat_as_transfer boolean NOT NULL DEFAULT false
);
CREATE TEMP TABLE transactions (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL,
    account_id uuid NOT NULL,
    category_id uuid,
    type text NOT NULL,
    amount numeric(15, 2) NOT NULL,
    amount_primary numeric(15, 2),
    date date NOT NULL,
    description text NOT NULL,
    notes text,
    external_id text,
    status text NOT NULL DEFAULT 'posted',
    source text NOT NULL DEFAULT 'manual',
    is_ignored boolean NOT NULL DEFAULT false,
    exclude_from_pnl boolean NOT NULL DEFAULT false,
    transfer_pair_id uuid,
    card_credit_kind text
);
CREATE TEMP TABLE transaction_category_lines (
    id uuid PRIMARY KEY,
    transaction_id uuid NOT NULL,
    category_id uuid NOT NULL,
    amount numeric(15, 2) NOT NULL CHECK (amount > 0)
);
CREATE TEMP TABLE transaction_splits (
    id uuid PRIMARY KEY,
    transaction_id uuid NOT NULL
);
CREATE TEMP TABLE reimbursement_allocations (
    id uuid PRIMARY KEY,
    workspace_id uuid NOT NULL,
    anchor_id uuid NOT NULL,
    counterpart_id uuid NOT NULL,
    amount numeric(15, 2) NOT NULL CHECK (amount > 0),
    created_at timestamptz NOT NULL DEFAULT now()
);
"""


class CardPaymentMarkersTest(unittest.TestCase):
    @unittest.skipUnless(SEMANTICS.exists(), "backend source not checked out")
    def test_markers_match_the_backend(self) -> None:
        """A repayment the backend recognizes but this app does not would be
        taxed as income.
        """
        names = [
            "_BANK_DEBIT_CARD_PAYMENT_MARKERS",
            "_CARD_CREDIT_PAYMENT_MARKERS",
            "_FILED_PAYMENT_MARKERS",
            "_FILED_REFUND_MARKERS",
        ]
        # Some are built from the word lists beside them, so the assignments are run, not read.
        needed = {*names, "CARD_REFUND_PREFIXES", "CARD_PAYMENT_WORDS"}
        assignments: list[ast.stmt] = [
            node
            for node in ast.parse(SEMANTICS.read_text()).body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in needed
        ]
        backend: dict[str, object] = {}
        exec(compile(ast.Module(assignments, []), str(SEMANTICS), "exec"), backend)  # noqa: S102 -- this repository's source
        for name in names:
            with self.subTest(name):
                self.assertEqual(backend[name], getattr(app, name))


class SchemaTest(unittest.TestCase):
    @unittest.skipUnless(BACKEND.exists(), "backend source not checked out")
    def test_every_column_the_queries_get_here_is_the_backends(self) -> None:
        """This app reads the backend's tables itself, so a renamed or dropped one
        would pass the query tests below and fail in production.
        """
        models: dict[str, set[str]] = {}
        for path in (BACKEND / "models").glob("*.py"):
            for node in ast.parse(path.read_text()).body:
                if not isinstance(node, ast.ClassDef):
                    continue
                assigned = {
                    target.id: item.value
                    for item in node.body
                    if isinstance(item, ast.Assign | ast.AnnAssign)
                    for target in (item.targets if isinstance(item, ast.Assign) else [item.target])
                    if isinstance(target, ast.Name)
                }
                table = assigned.get("__tablename__")
                if isinstance(table, ast.Constant):
                    models[str(table.value)] = set(assigned)
        tables = re.findall(r"CREATE TEMP TABLE (\w+) \((.*?)\);", SCHEMA, re.DOTALL)
        self.assertGreater(len(tables), 1)
        for table, body in tables:
            with self.subTest(table):
                self.assertIn(table, models)
                columns = set(re.findall(r"(?:^|,)\s*([a-z_]+) ", body))
                self.assertEqual(columns - models[table], set())


@unittest.skipUnless(TEST_DB, "set TAX_TEST_DATABASE_URL to a disposable Postgres")
class LedgerQueryTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.conn = psycopg.connect(TEST_DB, autocommit=True)
        self.addCleanup(self.conn.close)
        self.conn.execute(SCHEMA)
        self.checking = self._row("accounts", type="checking")
        self.card = self._row("accounts", type="credit_card")
        self.business = self._row("category_groups", name="Business / Schedule C")
        self.salary = self._row("categories", name="Salary", is_income=True)
        self.dining = self._row("categories", name="Dining")
        self.software = self._row("categories", name="Software", group_id=self.business)
        self.travel = self._row("categories", name="Travel", group_id=self.business)

    def _row(self, table: str, **values: object) -> object:
        values.setdefault("id", uuid.uuid4())
        self.conn.execute(
            sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(table),
                sql.SQL(", ").join(map(sql.Identifier, values)),
                sql.SQL(", ").join(map(sql.Placeholder, values)),
            ),
            values,
        )
        return values["id"]

    def _txn(
        self, type_: str, amount: float, category: object = None, account: object = None, **extra: object
    ) -> object:
        extra.setdefault("date", "2026-03-01")
        extra.setdefault("description", "TEST")
        extra.setdefault("workspace_id", WS)
        return self._row(
            "transactions",
            account_id=account or self.checking,
            category_id=category,
            type=type_,
            amount=amount,
            **extra,
        )

    def _link(self, counterpart: object, anchor: object, amount: float) -> None:
        self._row(
            "reimbursement_allocations",
            workspace_id=WS,
            counterpart_id=counterpart,
            anchor_id=anchor,
            amount=amount,
        )

    @contextmanager
    def _db(self) -> Generator[psycopg.Connection[tuple[Any, ...]]]:
        yield self.conn

    def _call(self, endpoint: Callable[[dict[str, str]], dict[str, Any]], investments: str = "") -> dict[str, Any]:
        """`investments` is a second workspace the caller belongs to."""
        with (
            mock.patch.object(app, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(app, "HUB_WORKSPACE_ID", WS),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", investments),
            mock.patch.object(app, "_confirm_membership"),
            mock.patch.object(app, "db_conn", self._db),
            mock.patch.object(app, "_ytd_end", return_value="2027-01-01"),
            mock.patch.object(app, "_reportable_gain", return_value={}),
            mock.patch.object(app, "_reportable_income", return_value={}),
        ):
            result = endpoint({"X-Workspace-Id": WS})
        self.assertNotIn("error", result)
        return result

    def test_income_leaves_out_credits_that_offset_spending(self) -> None:
        rewards = self._row("categories", name="Card rewards", is_income=True)
        self._txn("credit", 5000, self.salary)
        self._txn("credit", 15, rewards, self.card)
        self._txn("credit", 100)
        self._txn("credit", 40, self.dining, description="EMPLOYER REIMBURSEMENT")
        self._txn("credit", 25, None, self.card, description="AMAZON REFUND")

        self.assertEqual(self._call(app.prefill)["total_income"], 5115)

    def test_income_skips_what_user_pnl_skips(self) -> None:
        pair = uuid.uuid4()
        self._txn("credit", 300, transfer_pair_id=pair)
        self._txn("debit", 300, transfer_pair_id=pair)
        self._txn("credit", 500, None, self.card, description="AUTOPAY PAYMENT - THANK YOU")
        self._txn("credit", 70, self.salary, exclude_from_pnl=True)
        self._txn("credit", 60, self.salary, is_ignored=True)
        self._txn("credit", 1000, source="opening_balance")
        self._txn("credit", 20, source="settlement")
        self._txn("credit", 10, self.salary, status="pending")
        self._txn("credit", 80, self._row("categories", name="Moves", treat_as_transfer=True))
        self._txn("credit", 90, self._row("categories", name="Hidden", is_income=True, is_ignored=True))
        self._txn("credit", 1, self.salary)

        self.assertEqual(self._call(app.prefill)["total_income"], 1)

    def test_linked_reimbursement_leaves_income_and_shrinks_the_expense(self) -> None:
        self._txn("credit", 1000, self.salary)
        flight = self._txn("debit", 200, self.travel, date="2026-03-02")
        repaid = self._txn("credit", 120, description="ACME PAYROLL EXPENSES")
        self._link(repaid, flight, 120)
        hotel = self._txn("debit", 300, self.travel)
        over_paid = self._txn("credit", 100, description="ACME PAYROLL EXPENSES")
        self._link(over_paid, hotel, 40)

        self.assertEqual(self._call(app.prefill)["total_income"], 1060)
        writeoffs = self._call(app.writeoffs)
        self.assertEqual(writeoffs["schedule_c"][0]["category"], "Travel")
        self.assertEqual([i["amount"] for i in writeoffs["schedule_c"][0]["items"]], [80, 260])

    def test_a_link_counts_only_while_both_rows_are_in_user_pnl(self) -> None:
        """ADR 0033: a link whose other row left user P&L, or is split among people,
        moves nothing, so the credit is income in full again. A closed account keeps
        its rows in user P&L, so its link counts.
        """
        moves = self._row("categories", name="Moves", treat_as_transfer=True)
        hidden = self._row("categories", name="Hidden", is_ignored=True)
        closed = self._row("accounts", type="checking", is_closed=True)
        expenses = [
            self._txn("debit", 10, self.dining, is_ignored=True),
            self._txn("debit", 10, self.dining, exclude_from_pnl=True),
            self._txn("debit", 10, moves),
            self._txn("debit", 10, hidden),
            self._txn("debit", 10, self.dining, description="CHASE CREDIT CRD AUTOPAY 4410"),
            self._txn("debit", 10, self.dining, source="settlement"),
            self._txn("debit", 10, self.dining),
        ]
        self._row("transaction_splits", transaction_id=expenses[-1])
        expenses.append(self._txn("debit", 10, self.dining, account=closed))
        for expense in expenses:
            self._link(self._txn("credit", 10, description="ACME PAYROLL EXPENSES"), expense, 10)
        counted = self._txn("debit", 10, self.dining)
        self._link(self._txn("credit", 10, description="ACME PAYROLL EXPENSES"), counted, 10)

        self.assertEqual(self._call(app.prefill)["total_income"], 70)

    def test_what_is_paid_back_beyond_the_expense_counts_the_other_way(self) -> None:
        self._txn("debit", 80, self.software)
        software = self._txn("debit", 100, self.software)
        self._link(self._txn("credit", 150, description="ACME PAYROLL EXPENSES"), software, 150)

        self.assertEqual(self._call(app.prefill)["total_income"], 50)
        self.assertEqual(self._call(app.writeoffs)["totals"]["schedule_c_total"], 30)

    def test_a_credit_shrunk_below_its_links_scales_them_down(self) -> None:
        payback = self._txn("credit", 100, description="ACME PAYROLL EXPENSES")
        for _ in range(2):
            self._link(payback, self._txn("debit", 100, self.software), 80)

        self.assertEqual(self._call(app.prefill)["total_income"], 0)
        self.assertEqual(self._call(app.writeoffs)["totals"]["schedule_c_total"], 100)

    def test_a_link_moves_both_sides_at_the_credits_rate(self) -> None:
        flight = self._txn("debit", 600, self.travel, amount_primary=600)
        self._link(self._txn("credit", 120, amount_primary=480, description="ACME PAYROLL EXPENSES"), flight, 100)

        self.assertEqual(self._call(app.prefill)["total_income"], 80)
        self.assertEqual(self._call(app.writeoffs)["totals"]["schedule_c_total"], 200)

    def test_the_banks_word_on_a_card_credit_comes_first(self) -> None:
        cases = [
            # (description, card_credit_kind, income, taken off write-offs)
            ("THANK YOU", "payment", 0, 0),
            ("AUTOPAY PAYMENT", "refund", 0, 10),
            ("AUTOPAY PAYMENT", None, 0, 0),
            ("AMAZON REFUND", None, 0, 10),
        ]
        self._txn("debit", 100, None, self.card, notes="#ded")
        for description, kind, _, _ in cases:
            self._txn("credit", 10, None, self.card, description=description, card_credit_kind=kind, notes="#ded")

        self.assertEqual(self._call(app.prefill)["total_income"], sum(case[2] for case in cases))
        self.assertEqual(self._call(app.writeoffs)["totals"]["ded_total"], 100 - sum(case[3] for case in cases))

    def test_a_card_credit_filed_as_a_transfer_is_read_by_its_words(self) -> None:
        moves = self._row("categories", name="Bill", group_id=self.business, treat_as_transfer=True)
        cases = [
            # (description, account, card_credit_kind, taken off write-offs)
            ("Pagamento recebido", self.card, None, 0),
            ("DEBITO AUTOMATICO", self.card, None, 0),
            ("Deb Aut fatura", self.card, None, 0),
            ("THANK YOU FOR YOUR PAYMENT", self.card, None, 0),
            ("Estorno de pagamento", self.card, None, 10),
            ("Refund of your payment", self.card, None, 10),
            ("Pagamento recebido", self.card, "refund", 10),
            ("GROCERY CREDIT", self.card, None, 10),
        ]
        self._txn("debit", 100, None, self.card, notes="#ded")
        for description, account, kind, _ in cases:
            self._txn("credit", 10, moves, account, description=description, card_credit_kind=kind, notes="#ded")

        writeoffs = self._call(app.writeoffs)

        self.assertEqual(writeoffs["totals"]["ded_total"], 100 - sum(case[3] for case in cases))

    def _split(self, row: object, *parts: tuple[object, float]) -> None:
        for category, amount in parts:
            self._row("transaction_category_lines", transaction_id=row, category_id=category, amount=amount)

    def test_a_split_row_counts_line_by_line(self) -> None:
        moves = self._row("categories", name="Moves", treat_as_transfer=True)
        self._split(self._txn("debit", 100, notes="#ded-gift"), (self.software, 40), (self.dining, 60))
        # On a card, a split credit is not one uncategorized refund: the salary
        # line is income, the other two give spending back or move money.
        credit = self._txn("credit", 100, None, self.card, description="INTEREST AND MORE", notes="#ded-gift")
        self._split(credit, (self.salary, 70), (self.software, 30))
        self._split(self._txn("credit", 50), (self.salary, 20), (moves, 30))

        income = self._call(app.prefill)
        result = self._call(app.writeoffs)

        self.assertEqual((income["total_income"], income["interest_income"]), (90, 70))
        self.assertEqual([(c["category"], c["total"], c["count"]) for c in result["schedule_c"]], [("Software", 10, 2)])
        self.assertEqual([(t["tag"], t["total"], t["count"]) for t in result["deduction_tags"]], [("#ded-gift", 70, 2)])

    def test_a_link_counts_by_the_smaller_counted_share_of_its_rows(self) -> None:
        """The backend's rule (reimbursement_netting): half of an expense counting
        halves what its payback moves, and so does a payback counting in part.
        What comes off a split row comes off its counting lines only.
        """
        moves = self._row("categories", name="Moves", treat_as_transfer=True)
        part_expense = self._txn("debit", 100)
        self._split(part_expense, (self.software, 50), (moves, 50))
        self._link(self._txn("credit", 50, description="ACME PAYROLL EXPENSES"), part_expense, 50)
        flight = self._txn("debit", 50, self.travel)
        part_credit = self._txn("credit", 100, description="ACME PAYROLL EXPENSES")
        self._split(part_credit, (self.salary, 70), (moves, 30))
        self._link(part_credit, flight, 50)

        writeoffs = self._call(app.writeoffs)

        self.assertEqual(self._call(app.prefill)["total_income"], 25 + 35)
        self.assertEqual({c["category"]: c["total"] for c in writeoffs["schedule_c"]}, {"Software": 25, "Travel": 15})

    def test_a_second_workspace_adds_its_taxable_interest_and_nothing_else(self) -> None:
        """Pay moved on to a broker is no second income there, and interest in a
        retirement or HSA account is none this year.
        """
        invest = str(uuid.uuid4())
        self._txn("credit", 5000, self.salary)
        self._txn("credit", 3, description="INTEREST PAID")

        def wallet(treatment: str, account: object = None) -> object:
            return self._row("asset_groups", workspace_id=invest, account_id=account, tax_treatment=treatment)

        bank = self._row("accounts", type="savings")
        broker = self._row("accounts", type="investment")
        ira = self._row("accounts", type="investment")
        link, other_link = uuid.uuid4(), uuid.uuid4()

        def synced(external_id: str, connection: object) -> object:
            return self._row("accounts", type="investment", external_id=external_id, connection_id=connection)

        def holding(treatment: str, external_id: str) -> None:
            self._row(
                "assets",
                workspace_id=invest,
                group_id=wallet(treatment),
                connection_id=link,
                account_external_id=external_id,
            )

        hsa = synced("synced-hsa", link)
        mixed = synced("synced-mixed", link)
        # The same provider id under another connection is another account.
        namesake = synced("synced-hsa", other_link)
        wallet("taxable", broker)
        wallet("roth", ira)
        holding("hsa", "synced-hsa")
        holding("taxable", "synced-mixed")
        holding("other", "synced-mixed")
        for amount, account in ((10, bank), (20, broker), (40, ira), (80, hsa), (160, mixed), (320, namesake)):
            self._txn("credit", amount, account=account, workspace_id=invest, description="INTEREST EARNED")
        self._txn("credit", 5000, account=broker, workspace_id=invest, description="DEPOSIT FROM CHECKING")
        payer = synced("synced-payer", link)
        self._row("assets", workspace_id=invest, account_external_id="synced-payer", ticker="SIFX")
        fund = "DIVIDEND RECEIVED SHORT INTEREST FUND (SIFX)"
        self._txn("credit", 640, account=payer, workspace_id=invest, description=fund)
        self._txn("credit", 1280, account=payer, workspace_id=invest, description="DIVIDEND & INTEREST (Cash)")
        # One savings account synced into both: its credit is the same money.
        for workspace in (WS, invest):
            shared = self._row("accounts", type="savings", external_id="both")
            self._txn(
                "credit", 30, account=shared, workspace_id=workspace, external_id="t1", description="INTEREST PAID"
            )

        result = self._call(app.prefill, invest)

        without_wallet = 10 + 320 + 1280
        self.assertEqual(
            (result["total_income"], result["interest_income"], result["interest_without_wallet"]),
            (5033, 3 + 30 + 20 + 160 + without_wallet, without_wallet),
        )

    def test_a_shared_credit_the_hub_leaves_out_still_counts(self) -> None:
        invest = str(uuid.uuid4())
        moves = self._row("categories", name="Moves", treat_as_transfer=True)
        hub_copies: list[tuple[object, dict[str, object]]] = [
            (None, {}),
            (None, {"is_ignored": True}),
            (None, {"exclude_from_pnl": True}),
            (None, {"status": "pending"}),
            (moves, {}),
            (self.dining, {}),
        ]
        for number, (category, state) in enumerate(hub_copies):
            account = self._row("accounts", type="savings", external_id=f"both-{number}")
            shared = {"account": account, "external_id": "t1", "description": "INTEREST PAID"}
            self._txn("credit", 10, category, **shared, **state)
            self._txn("credit", 10, workspace_id=invest, **shared)

        self.assertEqual(self._call(app.prefill, invest)["interest_income"], 10 * len(hub_copies))

    def test_interest_is_income_that_says_so(self) -> None:
        moves = self._row("categories", name="Moves", treat_as_transfer=True)
        self._txn("credit", 3, self.salary, description="INTEREST PAID")
        self._txn("credit", 5, description="Interest earned")
        self._txn("credit", 100, moves, description="TRANSFER OF INTEREST")
        self._txn("credit", 7, self.dining, description="INTEREST CHARGE REFUND")
        self._txn("credit", 2, None, self.card, description="INTEREST CHARGE REVERSAL")

        self.assertEqual(self._call(app.prefill)["interest_income"], 8)

    def test_writeoffs_keep_the_full_expense_when_its_link_is_inert(self) -> None:
        """Both directions: a repaying credit out of user P&L, and a deductible
        expense user P&L leaves out, each leave the other row whole.
        """
        moves = self._row("categories", name="Moves", treat_as_transfer=True)
        flight = self._txn("debit", 200, self.travel)
        self._link(self._txn("credit", 200, is_ignored=True), flight, 200)
        fee = self._txn("debit", 40, moves, notes="#ded")
        self._link(self._txn("credit", 40, self.salary), fee, 40)

        writeoffs = self._call(app.writeoffs)
        self.assertEqual(writeoffs["totals"], {"schedule_c_total": 200, "ded_total": 40})
        self.assertEqual(self._call(app.prefill)["total_income"], 40)

    def test_writeoffs_net_refunds_and_drop_what_was_paid_back(self) -> None:
        self._txn("debit", 300, self.software, self.card, date="2026-02-01")
        self._txn("credit", 50, self.software, self.card, date="2026-02-10")
        fully_repaid = self._txn("debit", 90, self.travel)
        self._link(self._txn("credit", 90), fully_repaid, 90)
        meals = self._row("categories", name="Meals", group_id=self.business)
        self._txn("credit", 30, meals, description="REFUND FOR LAST YEAR")

        result = self._call(app.writeoffs)

        self.assertEqual(
            result["schedule_c"],
            [
                {
                    "category": "Software",
                    "total": 250.0,
                    "count": 2,
                    "items": [
                        {"date": "2026-02-10", "description": "TEST", "amount": -50.0},
                        {"date": "2026-02-01", "description": "TEST", "amount": 300.0},
                    ],
                }
            ],
        )
        self.assertEqual(result["totals"]["schedule_c_total"], 250)

    def test_writeoffs_keep_rows_user_pnl_leaves_out(self) -> None:
        """The category or tag is the user saying a row is deductible; P&L's
        reasons for dropping a row are about reporting, not tax.
        """
        transfers = self._row("categories", name="Internal Transfers", treat_as_transfer=True)
        self._txn("debit", 42.50, transfers, notes="CoinLedger #ded", date="2026-04-07")
        self._txn("debit", 42.49, transfers, notes="CoinLedger #ded", date="2026-04-07")
        pair = uuid.uuid4()
        self._txn("debit", 50, self.software, transfer_pair_id=pair)
        self._txn("credit", 50, transfer_pair_id=pair)
        self._txn("debit", 100, self.software, exclude_from_pnl=True)
        self._txn("debit", 20, self.software, source="settlement")
        self._txn("debit", 999, self.software, is_ignored=True)
        self._txn("debit", 999, self.software, status="pending")

        result = self._call(app.writeoffs)

        self.assertEqual(result["totals"]["ded_total"], 84.99)
        self.assertEqual(result["totals"]["schedule_c_total"], 170)

    def test_deduction_tags_net_refunds_and_reimbursements(self) -> None:
        self._txn("debit", 60, notes="gift #ded-charity")
        self._txn("credit", 10, None, self.card, notes="partial refund #ded-charity")
        visit = self._txn("debit", 100, notes="#ded-medical")
        self._link(self._txn("credit", 100, description="INSURER"), visit, 100)

        result = self._call(app.writeoffs)

        self.assertEqual(
            [(t["tag"], t["total"], t["count"]) for t in result["deduction_tags"]], [("#ded-charity", 50.0, 2)]
        )
        self.assertEqual(result["totals"]["ded_total"], 50)


if __name__ == "__main__":
    unittest.main()
