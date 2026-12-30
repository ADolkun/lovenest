"""The estimator's gain feed carries Reportable Gain only (issue #78)."""

import email.message
import io
import json
import pathlib
import unittest
import urllib.error
import urllib.request
from typing import Any
from unittest import mock
from unittest.mock import Mock

import app
from fastapi import HTTPException

AUTH = {"Authorization": "Bearer t"}
ASSET_GROUP_SCHEMA = pathlib.Path(__file__).resolve().parents[2] / "backend/app/schemas/asset_group.py"


def _urlopen_returning(payload: object) -> Mock:
    return mock.Mock(return_value=io.BytesIO(json.dumps(payload).encode()))


class ReportableGainFeedTest(unittest.TestCase):
    def test_unknown_totals_retain_known_subtotals_without_becoming_zero(self) -> None:
        with mock.patch(
            "urllib.request.urlopen",
            _urlopen_returning(
                {
                    "reportable_gain": None,
                    "non_reportable_gain": None,
                    "known_reportable_gain": 12.5,
                    "known_non_reportable_gain": 0,
                    "basis_complete": False,
                    "non_reportable_basis_complete": False,
                }
            ),
        ):
            result = app._reportable_gain(AUTH)
        self.assertIsNone(result["reportable_gain"])
        self.assertIsNone(result["non_reportable_gain"])
        self.assertEqual(result["known_reportable_gain"], 12.5)
        self.assertEqual(result["known_non_reportable_gain"], 0)
        self.assertIn("gain_error", result)
        self.assertIn("non_reportable_gain_error", result)

    def test_asks_the_gated_backend_endpoint_for_the_ytd_window(self) -> None:
        """The gate lives in the backend, so this app must not compute gains
        itself — it may only read the endpoint that applies the allowlist.
        """
        urlopen = _urlopen_returning({"reportable_gain": 1.0, "non_reportable_gain": 0.0})
        with mock.patch("urllib.request.urlopen", urlopen):
            app._reportable_gain(AUTH)
        url = urlopen.call_args.args[0].full_url
        self.assertIn("/api/assets/reportable-gain", url)
        self.assertIn(f"start={app.YTD_START}", url)

    def test_forwards_reportable_and_non_reportable_gain_separately(self) -> None:
        with mock.patch(
            "urllib.request.urlopen",
            _urlopen_returning({"reportable_gain": 1200.5, "non_reportable_gain": 900.0}),
        ):
            self.assertEqual(
                app._reportable_gain(AUTH),
                {"reportable_gain": 1200.5, "non_reportable_gain": 900.0},
            )

    def test_backend_failure_reports_instead_of_guessing_a_gain(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            result = app._reportable_gain(AUTH)
        self.assertNotIn("reportable_gain", result)
        self.assertIn("gain_error", result)


class ReportableIncomeFeedTest(unittest.TestCase):
    def test_asks_the_gated_backend_endpoint_for_the_ytd_window(self) -> None:
        """Same reason as the gain: the Taxable-Wallet allowlist lives in the
        backend, and a Roth dividend summed here is money the user is taxed on
        and should not be.
        """
        urlopen = _urlopen_returning({"ordinary_dividends": 1.0})
        with mock.patch("urllib.request.urlopen", urlopen):
            app._reportable_income(AUTH)
        url = urlopen.call_args.args[0].full_url
        self.assertIn("/api/assets/reportable-income", url)
        self.assertIn(f"start={app.YTD_START}", url)

    def test_forwards_dividends_and_other_ordinary_income(self) -> None:
        payload = {
            "interest_income": 3.0,
            "ordinary_dividends": 609.19,
            "other_ordinary_income": 70.49,
            "non_reportable_income": 167.3,
        }
        with mock.patch("urllib.request.urlopen", _urlopen_returning(payload)):
            result = app._reportable_income(AUTH)
        self.assertEqual(result["ordinary_dividends"], 609.19)
        self.assertEqual(result["other_ordinary_income"], 70.49)
        self.assertEqual(result["non_reportable_income"], 167.3)

    def test_leaves_interest_to_the_estimators_own_query(self) -> None:
        """The backend figure covers income a description attributed to a
        Holding; the estimator's query covers every account including the
        banks. Taking both would double-count where they overlap.
        """
        with mock.patch("urllib.request.urlopen", _urlopen_returning({"interest_income": 3.0})):
            self.assertNotIn("interest_income", app._reportable_income(AUTH))

    def test_backend_failure_reports_instead_of_guessing_income(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            result = app._reportable_income(AUTH)
        self.assertNotIn("ordinary_dividends", result)
        self.assertIn("income_error", result)


FEED = {
    "as_of": "2026-08-25",
    "tax_year": 2026,
    "trad_401k": 10.0,
    "roth_ira": 20.0,
    "hsa": 30.0,
    "taxable": 40.0,
    "roth_basis": 15.0,
    "annual_trad_401k": 1.0,
    "annual_roth": 2.0,
    "annual_hsa": 3.0,
    "annual_taxable": 4.0,
    "annual_is_year_to_date": True,
    "excluded": {"other": 5.0, "ungrouped": 6.0},
    "live": ["trad_401k", "roth_ira", "hsa", "taxable", "roth_basis"],
}


def _urlopen_status(status: int) -> Mock:
    """Stand-in for urlopen used as a context manager, as require_auth does."""
    response = mock.MagicMock()
    response.__enter__.return_value = mock.Mock(status=status)
    return mock.Mock(return_value=response)


class ProjectionFeedTest(unittest.TestCase):
    def test_asks_the_backend_projection_endpoint(self) -> None:
        urlopen = _urlopen_returning(FEED)
        with mock.patch("urllib.request.urlopen", urlopen):
            app._projection_feed(AUTH)
        self.assertIn("/api/assets/projection-feed", urlopen.call_args.args[0].full_url)

    def test_forwards_the_engine_key_fields_unchanged(self) -> None:
        """The keys are the engine's input names, so any renaming here would
        silently drop a balance from the projection.
        """
        with mock.patch("urllib.request.urlopen", _urlopen_returning(FEED)):
            result = app._projection_feed(AUTH)
        for key in (
            "trad_401k",
            "roth_ira",
            "hsa",
            "taxable",
            "roth_basis",
            "annual_trad_401k",
            "annual_roth",
            "annual_hsa",
            "annual_taxable",
        ):
            self.assertEqual(result[key], FEED[key])
        self.assertTrue(result["annual_is_year_to_date"])
        self.assertEqual(result["excluded"], {"other": 5.0, "ungrouped": 6.0})

    def test_backend_failure_omits_the_balances_instead_of_zeroing_them(self) -> None:
        """A zero balance is an answer the projection would act on; absence is
        the only honest report of a feed that never arrived.
        """
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            result = app._projection_feed(AUTH)
        self.assertIn("projection_error", result)
        for key in (
            "trad_401k",
            "roth_ira",
            "hsa",
            "taxable",
            "roth_basis",
            "annual_trad_401k",
            "annual_roth",
            "annual_hsa",
            "annual_taxable",
        ):
            self.assertNotIn(key, result)


class WorkspaceGateTest(unittest.TestCase):
    """Config constants are read at import time, so patch the module attrs."""

    def _auth(self, workspace_id: str) -> dict[str, str]:
        with mock.patch("urllib.request.urlopen", _urlopen_status(200)):
            return app.require_auth(authorization="Bearer t", workspace_id=workspace_id)

    def test_accepts_either_configured_workspace(self) -> None:
        with (
            mock.patch.object(app, "HUB_WORKSPACE_ID", "ws-hub"),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", "ws-invest"),
        ):
            self.assertEqual(self._auth("ws-hub")["X-Workspace-Id"], "ws-hub")
            self.assertEqual(self._auth("ws-invest")["X-Workspace-Id"], "ws-invest")

    def test_rejects_a_workspace_that_is_configured_for_neither(self) -> None:
        with (
            mock.patch.object(app, "HUB_WORKSPACE_ID", "ws-hub"),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", "ws-invest"),
            self.assertRaises(HTTPException) as caught,
        ):
            self._auth("ws-other")
        self.assertEqual(caught.exception.status_code, 403)

    def test_unconfigured_sidecar_still_verifies_membership_of_the_workspace(self) -> None:
        urlopen = _urlopen_status(200)
        with (
            mock.patch.object(app, "HUB_WORKSPACE_ID", ""),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", ""),
            mock.patch("urllib.request.urlopen", urlopen),
        ):
            app.require_auth(authorization="Bearer t", workspace_id="ws-any")
        request = urlopen.call_args.args[0]
        self.assertIn("/api/workspaces/current", request.full_url)
        self.assertEqual(request.get_header("X-workspace-id"), "ws-any")

    def test_a_workspace_the_caller_does_not_belong_to_is_refused(self) -> None:
        not_found = urllib.error.HTTPError("u", 404, "Not Found", email.message.Message(), None)
        for configured in ("", "ws-hub"):
            with (
                mock.patch.object(app, "HUB_WORKSPACE_ID", configured),
                mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", ""),
                mock.patch("urllib.request.urlopen", side_effect=not_found),
                self.assertRaises(HTTPException) as caught,
            ):
                app.require_auth(authorization="Bearer t", workspace_id="ws-hub")
            self.assertEqual(caught.exception.status_code, 403)

    def test_an_expired_session_is_unauthorized(self) -> None:
        expired = urllib.error.HTTPError("u", 401, "Unauthorized", email.message.Message(), None)
        with (
            mock.patch.object(app, "HUB_WORKSPACE_ID", ""),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", ""),
            mock.patch("urllib.request.urlopen", side_effect=expired),
            self.assertRaises(HTTPException) as caught,
        ):
            app.require_auth(authorization="Bearer t", workspace_id="ws-any")
        self.assertEqual(caught.exception.status_code, 401)


class WorkspaceClauseTest(unittest.TestCase):
    def test_scopes_to_the_caller_workspace_not_the_configured_one(self) -> None:
        """The caller of this function verified membership of the id it
        passes, so the clause must not swap in a configured one.
        """
        with (
            mock.patch.object(app, "HUB_WORKSPACE_ID", "ws-hub"),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", "ws-invest"),
        ):
            sql, params = app._workspace_clause("t", "ws-invest")
        self.assertIn("t.workspace_id = %(ws)s", sql)
        self.assertEqual(params, {"ws": "ws-invest"})

    def test_a_missing_workspace_matches_nothing(self) -> None:
        sql, params = app._workspace_clause("t", "")
        self.assertIn("t.workspace_id = %(ws)s", sql)
        self.assertEqual(params, {"ws": ""})


HUB, INVEST = "ws-hub", "ws-invest"
#: (all income, interest in it) per ledger.
LEDGERS = {HUB: (1000.0, 5.0), INVEST: (300.0, 7.0)}


class _Backend:
    """urlopen for a backend where the caller belongs to `member_of`. Feed
    answers name the workspace they were read from.
    """

    def __init__(self, *member_of: str, down: tuple[str, ...] = (), status: int = 0) -> None:
        self.member_of = member_of
        self.down = down
        self.status = status

    def __call__(self, request: urllib.request.Request, **_: object) -> io.BytesIO:
        # As the backend does, no header means the caller's default workspace.
        workspace = request.get_header("X-workspace-id") or self.member_of[0]
        if request.full_url.endswith("/api/workspaces/current"):
            if workspace in self.down:
                if self.status:
                    raise urllib.error.HTTPError(request.full_url, self.status, "", email.message.Message(), None)
                raise TimeoutError
            if workspace not in self.member_of:
                raise urllib.error.HTTPError(request.full_url, 404, "Not Found", email.message.Message(), None)
            response = io.BytesIO()
            response.status = 200  # pyrefly: ignore[missing-attribute] -- what urlopen's response carries
            return response
        if workspace not in self.member_of:
            raise AssertionError("read a workspace the caller does not belong to")
        payload = {
            "from": workspace,
            "reportable_gain": {HUB: 1, INVEST: 2}[workspace],
            "non_reportable_gain": 0,
            "ordinary_dividends": {HUB: 3, INVEST: 4}[workspace],
        }
        return io.BytesIO(json.dumps(payload).encode())


class TwoWorkspacesTest(unittest.TestCase):
    def _call(
        self, endpoint: str, selected: str, backend: _Backend, configured: tuple[str, str] = (HUB, INVEST)
    ) -> dict[str, Any]:
        def ledger(
            _cur: object, workspace_id: str, extra_sql: str = "true", _hub_counted: object = ()
        ) -> tuple[float, float, list[str]]:
            self.assertIn(workspace_id, backend.member_of)
            return (*((0.0, 2.0) if extra_sql.endswith("IS NULL") else LEDGERS[workspace_id]), [])

        self.connect = mock.MagicMock()
        with (
            mock.patch.object(app, "HUB_WORKSPACE_ID", configured[0]),
            mock.patch.object(app, "INVESTMENT_WORKSPACE_ID", configured[1]),
            mock.patch.object(app, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(app, "db_conn", self.connect),
            mock.patch.object(app, "_ledger_income", ledger),
            mock.patch("urllib.request.urlopen", backend),
        ):
            auth = app.require_auth(authorization="Bearer t", workspace_id=selected)
            return getattr(app, endpoint)(auth)

    def _writeoffs_read_from(self) -> str:
        cursor = self.connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        return cursor.execute.call_args.args[1]["ws"]

    def test_member_of_both_sees_the_same_picture_from_either(self) -> None:
        both = _Backend(HUB, INVEST)
        for selected in (HUB, INVEST):
            with self.subTest(selected):
                result = self._call("prefill", selected, both)
                self.assertNotIn("error", result)
                self.assertEqual(result["total_income"], 1000)
                self.assertEqual((result["interest_income"], result["interest_without_wallet"]), (14, 2))
                self.assertEqual(result["reportable_gain"], 2)
                self.assertEqual(result["ordinary_dividends"], 4)
                self.assertEqual(self._call("projection_prefill", selected, both)["from"], INVEST)
                self.assertNotIn("error", self._call("writeoffs", selected, both))
                self.assertEqual(self._writeoffs_read_from(), HUB)

    def test_member_of_one_gets_that_one_without_a_word_of_the_other(self) -> None:
        for own in (HUB, INVEST):
            with self.subTest(own):
                only = _Backend(own)
                result = self._call("prefill", own, only)
                self.assertEqual([key for key in result if "error" in key], [])
                self.assertEqual((result["total_income"], result["interest_income"]), LEDGERS[own])
                self.assertEqual(result["reportable_gain"], {HUB: 1, INVEST: 2}[own])
                self.assertEqual(self._call("projection_prefill", own, only)["from"], own)
                self.assertNotIn("error", self._call("writeoffs", own, only))
                self.assertEqual(self._writeoffs_read_from(), own)

    def test_an_unreadable_investment_side_is_reported_and_adds_nothing(self) -> None:
        for status in (0, 500):
            with self.subTest(status=status):
                self._assert_investments_withheld(_Backend(HUB, INVEST, down=(INVEST,), status=status))

    def _assert_investments_withheld(self, backend: _Backend) -> None:
        result = self._call("prefill", HUB, backend)
        self.assertEqual(result["error"], app._UNREADABLE)
        self.assertEqual((result["total_income"], result["interest_income"]), (0, 0))
        self.assertNotIn("reportable_gain", result)
        self.assertNotIn("ordinary_dividends", result)
        self.assertIn("gain_error", result)
        self.assertIn("income_error", result)
        self.assertEqual(
            self._call("projection_prefill", HUB, backend), {"projection_error": "live balances unavailable"}
        )
        self.assertNotIn("error", self._call("writeoffs", HUB, backend))

    def test_an_unreadable_hub_is_reported_and_keeps_the_investments(self) -> None:
        backend = _Backend(HUB, INVEST, down=(HUB,))
        result = self._call("prefill", INVEST, backend)
        self.assertEqual(result["error"], app._UNREADABLE)
        self.assertEqual((result["total_income"], result["interest_income"]), (0, 0))
        self.assertEqual(result["reportable_gain"], 2)
        self.assertEqual(self._call("projection_prefill", INVEST, backend)["from"], INVEST)
        self.assertEqual(self._call("writeoffs", INVEST, backend)["error"], app._UNREADABLE)
        self.connect.assert_not_called()

    def test_one_configured_id_reads_only_the_selected_workspace(self) -> None:
        both = _Backend(HUB, INVEST)
        for configured, selected in (((HUB, ""), HUB), (("", INVEST), INVEST), ((HUB, HUB), HUB)):
            with self.subTest(configured=configured):
                result = self._call("prefill", selected, both, configured)
                self.assertEqual((result["total_income"], result["interest_income"]), LEDGERS[selected])
                self.assertEqual(self._call("projection_prefill", selected, both, configured)["from"], selected)


class ReportableAccountsTest(unittest.TestCase):
    @unittest.skipUnless(ASSET_GROUP_SCHEMA.exists(), "backend source not checked out")
    def test_the_interest_filter_counts_what_the_backend_reports(self) -> None:
        self.assertIn('REPORTABLE_TAX_TREATMENTS = frozenset({"taxable"})', ASSET_GROUP_SCHEMA.read_text())
        self.assertIn("w.tax_treatment = 'taxable'", app._ACCOUNT_TAXABLE_SQL)


if __name__ == "__main__":
    unittest.main()
