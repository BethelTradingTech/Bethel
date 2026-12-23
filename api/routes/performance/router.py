"""Protected performance API for Bethel master-account analytics."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request

from api.auth.dependency import require_admin, require_super_admin
from api.admin.router import read_settings
from api.database import SessionLocal
from api.models import EquitySnapshot
from api.services.account_risk_profile import get_account_risk_profile, get_finalized_account_profile
from api.services.analytics_comparison import get_analytics_comparison
from api.services.analytics_v2 import get_audited_analytics
from api.services.daily_performance import get_daily_performance
from api.services.fxblue_banked_return import get_fxblue_banked_return_preview
from api.services.ledger_var import get_signed_ledger_var
from api.services.master_account import resolve_active_master_account, resolve_public_master_account
from api.services.monthly_performance import get_monthly_performance
from api.services.normalized_return_preview import get_normalized_return_preview
from api.services.performance_engine import get_performance_analytics
from api.services.performance_report import get_performance_analytics as get_period_return_preview
from api.services.trade_performance import get_trade_performance


router = APIRouter(prefix="/performance", tags=["Performance History"])


def _active_master_account() -> str | None:
    db = SessionLocal()
    try:
        return resolve_active_master_account(db)
    finally:
        db.close()


def _public_master_account() -> str | None:
    db = SessionLocal()
    try:
        return resolve_public_master_account(db)
    finally:
        db.close()


def _round_metric(value, digits: int = 2):
    try:
        return round(float(value), digits) if value is not None else None
    except (TypeError, ValueError):
        return None


def _mask_account(value: str) -> str:
    value = str(value or "")
    return ("•" * max(0, len(value) - 4)) + value[-4:]


def _finalized_monthly_returns(rows) -> list[dict]:
    """Return only completed calendar months for public reporting.

    The current month is always excluded. It becomes eligible automatically on
    the first day of the following month, preventing intramonth account activity
    from changing the public report.
    """
    current_period = datetime.now(timezone.utc).strftime("%Y-%m")
    finalized = []
    for row in rows if isinstance(rows, list) else []:
        period = str(row.get("period") or "")
        if len(period) != 7 or period[4] != "-" or period >= current_period:
            continue
        try:
            value = round(float(row.get("return_percent")), 2)
        except (TypeError, ValueError):
            continue
        finalized.append({"period": period, "return_percent": value})
    finalized.sort(key=lambda item: item["period"])
    return finalized


def _yearly_returns_from_monthly(monthly: list[dict], performance_start=None) -> list[dict]:
    """Compound finalized monthly returns into completed-year/YTD figures."""
    factors: dict[str, float] = {}
    restart_month = str(performance_start or "")[:7]
    if not any(str(row["period"]) >= restart_month for row in monthly):
        restart_month = ""
    for row in monthly:
        year = str(row["period"])[:4]
        if restart_month and year == restart_month[:4] and str(row["period"]) < restart_month:
            continue
        factors[year] = factors.get(year, 1.0) * (1.0 + float(row["return_percent"]) / 100.0)
    return [
        {"period": year, "return_percent": round((factor - 1.0) * 100.0, 2)}
        for year, factor in sorted(factors.items())
    ]


def _apply_fxblue_total_return(data: dict) -> dict:
    if data.get("status") != "success":
        return data
    account = str(data.get("master_account") or "").strip()
    if not account:
        return data
    audit = get_fxblue_banked_return_preview()
    if audit.get("status") != "available":
        return data
    if str(audit.get("master_account") or "").strip() != account:
        return data
    try:
        banked_return = float(audit["banked_return_percent"])
        current_balance = float(data["current_balance"])
        current_equity = float(data["current_equity"])
    except (KeyError, TypeError, ValueError):
        return data
    if current_balance <= 0 or banked_return <= -100.0:
        return data
    total_factor = (1.0 + banked_return / 100.0) * (current_equity / current_balance)
    data["total_return_percent"] = round((total_factor - 1.0) * 100.0, 2)
    return data


def _apply_audited_var(data: dict) -> dict:
    """Use active-master equity VaR, with reconciled signed-ledger fallback."""
    if data.get("status") != "success":
        return data
    account = str(data.get("master_account") or "").strip()
    if not account:
        return data

    data["legacy_value_at_risk_95_percent"] = data.get("value_at_risk_95_percent")
    data["legacy_value_at_risk_95_amount"] = data.get("value_at_risk_95_amount")

    try:
        audited = get_audited_analytics(account)
        risk = audited.get("risk_analytics", {}) if isinstance(audited, dict) else {}
    except Exception:
        risk = {"status": "error", "reason": "audited_risk_engine_unavailable"}

    if risk.get("status") != "available":
        try:
            ledger_risk = get_signed_ledger_var(account)
        except Exception:
            ledger_risk = {"status": "error", "reason": "signed_ledger_var_unavailable"}
        if ledger_risk.get("status") == "available":
            risk = ledger_risk
        else:
            equity_days = int(risk.get("available_exposed_days") or risk.get("lookback_exposed_days") or 0)
            ledger_days = int(ledger_risk.get("available_exposed_days") or 0)
            if ledger_days > equity_days:
                risk = ledger_risk

    data["var_status"] = risk.get("status", "not_available")
    data["var_reason"] = risk.get("reason")
    data["var_method"] = risk.get("method", "monthly_95_var_block_bootstrap_monte_carlo")
    data["var_source"] = risk.get("source")
    data["var_confidence_percent"] = risk.get("confidence_percent", 95)
    data["var_horizon_trading_days"] = risk.get("monthly_horizon_trading_days", 21)
    data["var_required_exposed_days"] = risk.get("required_exposed_days", 45)
    data["var_available_exposed_days"] = risk.get("available_exposed_days", risk.get("lookback_exposed_days"))
    data["var_scenario_count"] = risk.get("scenario_count", 10000)

    if risk.get("status") != "available":
        data["value_at_risk_95_percent"] = None
        data["value_at_risk_95_amount"] = None
        data["expected_shortfall_95_percent"] = None
        data["expected_shortfall_95_amount"] = None
        return data

    try:
        var_percent = float(risk["monthly_var_95_percent"])
        es_percent = float(risk["monthly_expected_shortfall_95_percent"])
        current_equity = float(data.get("current_equity") or 0.0)
    except (KeyError, TypeError, ValueError):
        data["var_status"] = "error"
        data["var_reason"] = "invalid_risk_output"
        data["value_at_risk_95_percent"] = None
        data["value_at_risk_95_amount"] = None
        data["expected_shortfall_95_percent"] = None
        data["expected_shortfall_95_amount"] = None
        return data

    data["value_at_risk_95_percent"] = round(var_percent, 2)
    data["expected_shortfall_95_percent"] = round(es_percent, 2)
    data["value_at_risk_95_amount"] = round(current_equity * var_percent / 100.0, 2) if current_equity > 0 else None
    data["expected_shortfall_95_amount"] = round(current_equity * es_percent / 100.0, 2) if current_equity > 0 else None
    return data


def _apply_account_risk_profile(data: dict) -> dict:
    """Use one active-master profile for risk, grade, and consistency."""
    if data.get("status") != "success":
        return data
    account = str(data.get("master_account") or "").strip()
    if not account:
        return data
    try:
        profile = get_account_risk_profile(account)
    except Exception:
        return data
    if profile.get("status") != "available":
        return data

    data.update({
        "risk_reward_ratio": _round_metric(profile.get("risk_reward_ratio")),
        "consistency_score": _round_metric(profile.get("consistency_score")),
        "risk_score": _round_metric(profile.get("risk_score")),
        "risk_level": profile.get("risk_level"),
        "performance_score": _round_metric(profile.get("performance_score")),
        "performance_grade": profile.get("performance_grade"),
        "volatility": _round_metric(profile.get("annualized_volatility_percent")),
        "sharpe_ratio": _round_metric(profile.get("sharpe_ratio")),
        "sortino_ratio": _round_metric(profile.get("sortino_ratio")),
        "maximum_drawdown_percent": _round_metric(profile.get("deepest_valley_percent")),
        "maximum_drawdown_amount": None,
    })
    return data


def _dashboard_values(data: dict) -> dict:
    """Return only clean user-facing values for the main Performance dashboard."""
    visible = (
        "master_account",
        "starting_capital", "funding_base", "deposits", "withdrawals",
        "current_balance", "current_equity", "floating_profit_loss",
        "closed_profit", "total_profit",
        "total_return_percent", "banked_return_percent",
        "daily_return_percent", "weekly_return_percent", "monthly_return_percent",
        "history_days",
        "profit_factor", "total_trades", "winning_trades", "losing_trades",
        "breakeven_trades", "win_rate", "gross_profit", "gross_loss",
        "average_win", "average_loss", "payoff_ratio", "expectancy",
        "recovery_factor", "maximum_drawdown_percent", "volatility", "calmar_ratio",
        "sharpe_ratio", "sortino_ratio", "risk_reward_ratio",
        "value_at_risk_95_percent", "value_at_risk_95_amount",
        "expected_shortfall_95_percent", "expected_shortfall_95_amount",
        "consistency_score", "risk_score", "risk_level",
        "performance_score", "performance_grade",
        "cash_flow_events", "snapshots_analyzed",
    )
    return {key: data[key] for key in visible if key in data and data[key] is not None}


@router.get("/public-summary")
def public_performance_summary():
    """Public report containing finalized monthly returns and Year/YTD only."""
    controls = read_settings()["website"]["public_controls"]
    if not controls.get("show_monthly_yearly_returns", True):
        return {"available": False, "read_only": True, "monthly_returns": [], "yearly_returns": []}
    return _rollover_summary(public=True)


@router.get("/annual-rollover-preview")
def annual_rollover_preview(_admin=Depends(require_super_admin)):
    result = _rollover_summary(public=False)
    result["third_party_records"] = {"myfxbook": "https://www.myfxbook.com/members/Kunkuni/betheltradingtech/12094181", "fxblue": "https://www.fxblue.com/users/Kunkuni"}
    return result


def _rollover_summary(public: bool):
    account = _public_master_account()
    if not account:
        return {"available": False, "read_only": True, "monthly_returns": [], "yearly_returns": []}

    try:
        profile = get_finalized_account_profile(account)
    except Exception:
        profile = {"status": "not_available"}
    if profile.get("status") != "available":
        return {"available": False, "read_only": True, "monthly_returns": [], "yearly_returns": []}

    monthly = _finalized_monthly_returns(profile.get("monthly_returns", []))
    enabled = read_settings()["website"]["public_controls"].get("show_annual_rollover") is True
    if public and not enabled:
        monthly = [row for row in monthly if row["period"] < "2026-12"] + [row for row in monthly if row["period"] >= "2026-12" and not row["period"].endswith("-12")]
    yearly = _yearly_returns_from_monthly(monthly, profile.get("performance_start") if profile.get("funding_restart_count") else None)
    return {
        "annual_rollover_enabled": enabled,
        "available": True,
        "read_only": True,
        "monthly_returns": monthly,
        "yearly_returns": yearly,
    }


@router.get("/public-history")
def public_performance_history(request: Request, _admin=Depends(require_admin)):
    """Legacy balance/equity history retained for authenticated admin use only."""
    account = _active_master_account()
    if not account:
        return {"available": False, "read_only": True, "points": []}
    db = SessionLocal()
    try:
        rows = db.query(EquitySnapshot).filter(
            EquitySnapshot.account_number == account
        ).order_by(EquitySnapshot.timestamp.asc()).all()
        if not rows:
            return {"available": False, "read_only": True, "points": []}
        max_points = 120
        step = max(1, len(rows) // max_points)
        sampled = rows[::step]
        if sampled[-1].id != rows[-1].id:
            sampled.append(rows[-1])
        points = [
            {
                "timestamp": row.timestamp.isoformat() + "Z" if row.timestamp else None,
                "balance": _round_metric(row.balance),
                "equity": _round_metric(row.equity),
            }
            for row in sampled[-max_points:]
        ]
        return {"available": True, "read_only": True, "points": points}
    finally:
        db.close()


@router.get("/equity-history")
def equity_history(request: Request, _admin=Depends(require_admin)):
    db = SessionLocal()
    try:
        snapshots = db.query(EquitySnapshot).order_by(EquitySnapshot.timestamp.asc()).all()
        history = [
            {
                "id": snapshot.id,
                "account_number": snapshot.account_number,
                "balance": snapshot.balance,
                "equity": snapshot.equity,
                "profit": snapshot.profit,
                "drawdown": snapshot.drawdown,
                "timestamp": snapshot.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            }
            for snapshot in snapshots
        ]
        return {"status": "success", "count": len(history), "history": history}
    finally:
        db.close()


@router.get("/analytics")
def analytics(request: Request, _admin=Depends(require_admin)):
    data = _apply_fxblue_total_return(get_performance_analytics())
    data = _apply_audited_var(data)
    data = _apply_account_risk_profile(data)
    return _dashboard_values(data)


@router.get("/analytics-period-returns-preview")
def analytics_period_returns_preview(request: Request, _admin=Depends(require_admin)):
    return get_period_return_preview()


@router.get("/analytics-normalized-returns-preview")
def analytics_normalized_returns_preview(request: Request, _admin=Depends(require_admin)):
    return get_normalized_return_preview()


@router.get("/analytics-fxblue-banked-return-preview")
def analytics_fxblue_banked_return_preview(request: Request, _admin=Depends(require_admin)):
    return get_fxblue_banked_return_preview()


@router.get("/analytics-v2")
def analytics_v2(request: Request, _admin=Depends(require_admin)):
    account_number = _active_master_account()
    if not account_number:
        return {"status": "error", "message": "No active master account available"}
    return get_audited_analytics(account_number)


@router.get("/analytics-comparison")
def analytics_comparison(request: Request, _admin=Depends(require_admin)):
    account_number = _active_master_account()
    if not account_number:
        return {"status": "error", "message": "No active master account available"}
    return get_analytics_comparison(account_number)


@router.get("/daily")
def daily_performance(request: Request, _admin=Depends(require_admin)):
    return get_daily_performance()


@router.get("/monthly")
def monthly_performance(request: Request, _admin=Depends(require_admin)):
    return get_monthly_performance()


@router.get("/trades")
def trade_performance(request: Request, _admin=Depends(require_admin)):
    return get_trade_performance()
