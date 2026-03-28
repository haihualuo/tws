"""
IBKR Margin Analyzer
====================
Reads a YAML config with real positions and what-if positions,
then calculates maintenance margin for both scenarios via the TWS API.

Requirements:
    pip install ib_insync pandas pyyaml

Usage:
    python margin_analyzer.py                          # uses portfolio_config.yaml
    python margin_analyzer.py my_portfolio.yaml        # uses custom config

NO orders are placed. This script is read-only + whatIfOrder simulations.
"""

import math
import sys
import time
import yaml
from datetime import datetime
from ib_insync import IB, Stock, Option, LimitOrder
from ib_insync.objects import UNSET_DOUBLE

# ============================================================================
# CONFIG LOADING & VALIDATION
# ============================================================================

VALID_TYPES = {"stock", "protective_put"}


def load_config(path):
    """Load and validate the YAML config."""
    with open(path, "r") as f:
        config = yaml.safe_load(f)

    errors = []

    # Validate connection
    conn = config.get("connection", {})
    if "host" not in conn:
        config.setdefault("connection", {})["host"] = "127.0.0.1"
    if "port" not in conn:
        config.setdefault("connection", {})["port"] = 7497
    if "client_id" not in conn:
        config.setdefault("connection", {})["client_id"] = 10
    # account_id is optional — if omitted, we auto-detect

    # Normalize sections: treat None or missing as empty list
    for section in ["real_positions", "what_if_positions"]:
        positions = config.get(section)
        if positions is None:
            config[section] = []
            continue

        for i, pos in enumerate(positions):
            label = f"{section}[{i}]"

            if "type" not in pos:
                errors.append(f"{label}: missing 'type'")
                continue

            if pos["type"] not in VALID_TYPES:
                errors.append(
                    f"{label}: invalid type '{pos['type']}'. "
                    f"Must be one of: {VALID_TYPES}"
                )

            if "ticker" not in pos:
                errors.append(f"{label}: missing 'ticker'")

            if "count" not in pos:
                errors.append(f"{label}: missing 'count'")
            elif not isinstance(pos["count"], (int, float)) or pos["count"] <= 0:
                errors.append(f"{label}: 'count' must be a positive number")

            if pos["type"] == "protective_put":
                if "strike" not in pos:
                    errors.append(f"{label}: protective_put requires 'strike'")
                if "expiry" not in pos:
                    errors.append(f"{label}: protective_put requires 'expiry'")
                else:
                    # Validate date format
                    try:
                        exp = pos["expiry"]
                        if isinstance(exp, str):
                            datetime.strptime(exp, "%Y-%m-%d")
                        elif isinstance(exp, datetime):
                            pos["expiry"] = exp.strftime("%Y-%m-%d")
                    except ValueError:
                        errors.append(
                            f"{label}: 'expiry' must be YYYY-MM-DD format"
                        )

    if errors:
        print("CONFIG ERRORS:")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)

    return config


# ============================================================================
# ACCOUNT SELECTION
# ============================================================================

def resolve_account_id(ib, config_account_id=None):
    """
    Determine which account to use.

    Priority:
      1. Explicit account_id from YAML config
      2. If only one account exists, use it automatically
      3. If multiple accounts, list them and ask user to set account_id in config
    """
    managed = ib.managedAccounts()

    if config_account_id:
        if config_account_id in managed:
            return config_account_id
        else:
            print(f"\nERROR: account_id '{config_account_id}' not found.")
            print(f"  Available accounts: {managed}")
            sys.exit(1)

    if len(managed) == 1:
        account_id = managed[0]
        print(f"  Auto-selected account: {account_id}")
        return account_id

    # Multiple accounts — require explicit selection
    print(f"\nMULTIPLE ACCOUNTS DETECTED:")
    for i, acct in enumerate(managed):
        print(f"  {i + 1}. {acct}")
    print(f"\nPlease set 'account_id' in your YAML config under 'connection:'")
    print(f"  Example:")
    print(f"    connection:")
    print(f"      host: \"127.0.0.1\"")
    print(f"      port: 7497")
    print(f"      client_id: 10")
    print(f"      account_id: \"{managed[0]}\"")
    sys.exit(1)


# ============================================================================
# IBKR CONTRACT HELPERS
# ============================================================================

def make_contract(ib, pos):
    """Create and qualify an IBKR contract from a position dict."""
    if pos["type"] == "stock":
        contract = Stock(pos["ticker"], "SMART", "USD")
    elif pos["type"] == "protective_put":
        expiry_str = pos["expiry"].replace("-", "")
        contract = Option(
            symbol=pos["ticker"],
            lastTradeDateOrContractMonth=expiry_str,
            strike=float(pos["strike"]),
            right="P",
            exchange="SMART",
            currency="USD",
        )
    else:
        return None

    qualified = ib.qualifyContracts(contract)
    if not qualified:
        print(f"  WARNING: Could not qualify contract for {pos}")
        return None

    return contract


def bs_put_price(S, K, T, sigma, r=0.045):
    """Black-Scholes put price given underlying S, strike K, years T, IV sigma."""
    if T <= 0:
        return max(K - S, 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    N = lambda x: 0.5 * math.erfc(-x / math.sqrt(2))
    return max(K * math.exp(-r * T) * N(-d2) - S * N(-d1), max(K - S, 0.0))


def get_option_price(ib, contract, pos=None, account_id=None):
    """
    Compute a put price via Black-Scholes for use as the whatIfOrder limit price.

    Uses the underlying's current market price from the portfolio (already
    fetched via reqAccountUpdates — no extra API call needed) and 60% IV as a
    conservative estimate for TSLA. The resulting price is close enough to the
    market price to pass IBKR's whatIfOrder collar check.
    """
    if not pos or not account_id:
        return None

    under_price = None
    for item in ib.portfolio():
        if (item.account == account_id
                and item.contract.symbol == pos["ticker"]
                and item.contract.secType == "STK"):
            under_price = item.marketPrice
            break

    if not under_price or under_price <= 0:
        return None

    expiry_dt = datetime.strptime(pos["expiry"], "%Y-%m-%d")
    years = max(0.01, (expiry_dt - datetime.now()).days / 365)
    return round(bs_put_price(under_price, float(pos["strike"]), years, sigma=0.60), 2)


def get_price(ib, contract, timeout=5):
    """Get price using delayed market data (no subscription required)."""
    ib.reqMarketDataType(3)  # delayed data
    ib.reqMktData(contract, "", False, False)
    ib.sleep(timeout)
    ticker = ib.ticker(contract)

    price = ticker.midpoint()
    if not price or price != price or price <= 0:
        price = ticker.last
    if not price or price != price or price <= 0:
        price = ticker.close
    if not price or price != price or price <= 0:
        price = ticker.bid if ticker.bid and ticker.bid > 0 else None

    ib.cancelMktData(contract)
    ib.reqMarketDataType(1)  # restore to live
    return price if price and price > 0 and price == price else None


# ============================================================================
# MARGIN CALCULATION
# ============================================================================

def parse_margin(value):
    """Parse a margin string, returning None if unset or invalid."""
    try:
        f = float(value)
        return None if f >= UNSET_DOUBLE / 2 else f
    except (TypeError, ValueError):
        return None


def get_account_margin(ib, account_id):
    """Get current account maintenance margin and related values."""
    values = {}
    for av in ib.accountValues():
        if av.account == account_id and av.currency == "USD":
            if av.tag in (
                "MaintMarginReq",
                "InitMarginReq",
                "NetLiquidation",
                "ExcessLiquidity",
                "FullMaintMarginReq",
                "FullInitMarginReq",
                "BuyingPower",
                "GrossPositionValue",
                "TotalCashValue",
            ):
                try:
                    values[av.tag] = float(av.value)
                except (ValueError, TypeError):
                    pass
    return values


def calc_whatif_margin(ib, positions, account_id):
    """
    Calculate the margin impact of a list of positions using whatIfOrder.

    For each position, we simulate a BUY order and capture the post-trade
    maintenance margin. Each whatIfOrder shows the margin impact of ONE
    additional order on top of your current real portfolio.

    For a true combined what-if, use the Risk Navigator What-If in TWS.
    This script provides per-position margin impact as an approximation.
    """
    results = []

    for pos in positions:
        contract = make_contract(ib, pos)
        if contract is None:
            results.append({
                "position": pos,
                "error": "Could not qualify contract",
            })
            continue

        if pos["type"] == "protective_put":
            price = get_option_price(ib, contract, pos, account_id)
        else:
            # Try portfolio data first (no subscription needed)
            price = next(
                (item.marketPrice for item in ib.portfolio()
                 if item.account == account_id
                 and item.contract.symbol == pos["ticker"]
                 and item.contract.secType == "STK"),
                None,
            )
            if not price or price <= 0:
                # Historical data (no subscription needed)
                bars = ib.reqHistoricalData(
                    contract, endDateTime="", durationStr="5 D",
                    barSizeSetting="1 day", whatToShow="TRADES",
                    useRTH=True, keepUpToDate=False)
                if bars:
                    price = bars[-1].close
            if not price or price <= 0:
                price = get_price(ib, contract)
        if price is None:
            results.append({"position": pos, "error": "Could not get market price"})
            continue

        order = LimitOrder(action="BUY", totalQuantity=int(pos["count"]), lmtPrice=round(price, 2), tif="GTC")
        order.account = account_id

        try:
            state = ib.whatIfOrder(contract, order)
            if state:
                margin_before = parse_margin(state.maintMarginBefore)
                margin_after = parse_margin(state.maintMarginAfter)
                init_before = parse_margin(state.initMarginBefore)
                init_after = parse_margin(state.initMarginAfter)

                margin_change = None
                if margin_before is not None and margin_after is not None:
                    margin_change = margin_after - margin_before

            if state and (margin_before is not None or margin_after is not None):
                results.append({
                    "position": pos,
                    "price": price,
                    "maint_margin_before": margin_before,
                    "maint_margin_after": margin_after,
                    "maint_margin_change": margin_change,
                    "init_margin_before": init_before,
                    "init_margin_after": init_after,
                    "commission": parse_margin(state.commission),
                    "warning": state.warningText if state.warningText else None,
                    "error": None,
                })
            else:
                warning = state.warningText if state else "No response"
                if warning and "not immediately executable" in warning:
                    error_msg = "Price collar rejected — run during market hours (9:30 AM – 4:00 PM ET)"
                else:
                    error_msg = f"whatIfOrder failed: {warning}"
                results.append({
                    "position": pos,
                    "error": error_msg,
                })

        except Exception as e:
            results.append({
                "position": pos,
                "error": str(e),
            })

        ib.sleep(0.5)

    return results


# ============================================================================
# DISPLAY
# ============================================================================

def format_position_label(pos):
    """Create a readable label for a position."""
    if pos["type"] == "stock":
        return f"{pos['count']} shares {pos['ticker']}"
    elif pos["type"] == "protective_put":
        return (
            f"{pos['count']}x {pos['ticker']} "
            f"P{pos['strike']} exp {pos['expiry']}"
        )
    return str(pos)


def display_account_summary(margin_values, account_id):
    """Print current account margin summary."""
    print("\n" + "=" * 70)
    print(f"CURRENT ACCOUNT MARGIN SUMMARY — {account_id}")
    print("=" * 70)

    fields = [
        ("NetLiquidation", "Net Liquidation Value"),
        ("GrossPositionValue", "Gross Position Value"),
        ("TotalCashValue", "Total Cash"),
        ("MaintMarginReq", "Maintenance Margin"),
        ("InitMarginReq", "Initial Margin"),
        ("ExcessLiquidity", "Excess Liquidity"),
        ("BuyingPower", "Buying Power"),
    ]

    for key, label in fields:
        val = margin_values.get(key)
        if val is not None:
            print(f"  {label:<30s} ${val:>15,.2f}")
        else:
            print(f"  {label:<30s} {'N/A':>15s}")

    maint = margin_values.get("MaintMarginReq")
    nlv = margin_values.get("NetLiquidation")
    if maint and nlv and nlv > 0:
        pct = (maint / nlv) * 100
        print(f"\n  Margin Usage:                {pct:>14.1f}%")
        print(f"  Buffer to Margin Call:       ${nlv - maint:>14,.2f}")


def display_whatif_results(results, section_name, nlv=None):
    """Print what-if margin results."""
    print(f"\n{'=' * 70}")
    print(f"MARGIN IMPACT: {section_name}")
    print(f"{'=' * 70}")

    for r in results:
        label = format_position_label(r["position"])

        if r.get("error"):
            print(f"\n  {label}")
            print(f"    ERROR: {r['error']}")
            continue

        print(f"\n  {label}")
        pos = r["position"]
        before = r.get("maint_margin_before")
        after = r.get("maint_margin_after")

        # Stock what-ifs are transfers: NLV increases by position value
        transfer_value = r["price"] * pos["count"] if pos["type"] == "stock" and r.get("price") else 0
        nlv_after = (nlv + transfer_value) if nlv else None

        if before is not None:
            pct_before = f"  ({before / nlv * 100:.1f}% of NLV)" if nlv else ""
            print(f"    Maint Margin Before: ${before:>12,.2f}{pct_before}")
        if after is not None:
            pct_after = f"  ({after / nlv_after * 100:.1f}% of NLV)" if nlv_after else ""
            print(f"    Maint Margin After:  ${after:>12,.2f}{pct_after}")
        if nlv and nlv_after and before is not None and after is not None:
            pp = (after / nlv_after - before / nlv) * 100
            arrow = "↓" if pp < 0 else "↑"
            color_note = "(MARGIN RATE DECREASED — good)" if pp < 0 else "(MARGIN RATE INCREASED)"
            print(f"    Margin Rate Change:  {arrow} {abs(pp):>5.2f}pp  {color_note}")

        if r.get("commission"):
            print(f"    Est. Commission:  ${r['commission']:>12,.2f}")

        if r.get("warning"):
            print(f"    ⚠ Warning: {r['warning']}")


# ============================================================================
# MAIN
# ============================================================================

def main():
    # Load config
    config_path = sys.argv[1] if len(sys.argv) > 1 else "portfolio_config.yaml"
    print(f"Loading config from: {config_path}")
    config = load_config(config_path)

    conn = config["connection"]
    real_positions = config.get("real_positions", [])
    whatif_positions = config.get("what_if_positions", [])

    print(f"\nReal positions:    {len(real_positions)}")
    print(f"What-if positions: {len(whatif_positions)}")

    # Connect
    print(f"\nConnecting to TWS at {conn['host']}:{conn['port']}...")
    ib = IB()

    try:
        ib.connect(conn["host"], conn["port"], clientId=conn["client_id"])
    except Exception as e:
        print(f"\nERROR: Could not connect to TWS/IB Gateway.")
        print(f"  {e}")
        print(f"\n  Make sure TWS is running with API enabled on port {conn['port']}")
        sys.exit(1)

    print("Connected!\n")

    # ---- Resolve account ----
    config_account_id = conn.get("account_id")
    account_id = resolve_account_id(ib, config_account_id)
    print(f"  Using account: {account_id}")

    # Wait for account data
    ib.client.reqAccountUpdates(True, account_id)
    ib.sleep(2)

    # ---- Step 1: Current account margin ----
    margin_values = get_account_margin(ib, account_id)
    display_account_summary(margin_values, account_id)

    # ---- Step 2: What-if margin impact ----
    if whatif_positions:
        whatif_results = calc_whatif_margin(ib, whatif_positions, account_id)
        current_nlv = margin_values.get("NetLiquidation")
        display_whatif_results(whatif_results, "WHAT-IF POSITIONS", nlv=current_nlv)

        # Summary
        print(f"\n{'=' * 70}")
        print("SUMMARY")
        print(f"{'=' * 70}")

        current_maint = margin_values.get("MaintMarginReq")

        if current_maint is not None:
            print(f"  Current Maint Margin:  ${current_maint:>14,.2f}")

        total_margin_change = 0
        for r in whatif_results:
            if r.get("maint_margin_change") is not None:
                total_margin_change += r["maint_margin_change"]

        # Per-position breakdown
        print()
        for r in whatif_results:
            pos = r["position"]
            label = format_position_label(pos)
            if r.get("error"):
                print(f"  {label:<42s}  ERROR")
            elif r.get("maint_margin_change") is not None:
                before = r["maint_margin_before"]
                after = r["maint_margin_after"]
                transfer_value = r["price"] * pos["count"] if pos["type"] == "stock" and r.get("price") else 0
                nlv_after = (current_nlv + transfer_value) if current_nlv else None
                pp = (after / nlv_after - before / current_nlv) * 100 if current_nlv and nlv_after and before is not None and after is not None else None
                arrow = "↓" if (pp is not None and pp < 0) else "↑"
                pp_str = f"{abs(pp):>5.2f}pp" if pp is not None else ""
                premium_str = ""
                if r.get("price") and pos.get("type") == "protective_put":
                    premium = r["price"] * pos["count"] * 100
                    premium_str = f"    cost ${premium:>10,.2f}"
                print(f"  {label:<42s}  {arrow} {pp_str}{premium_str}")
        print()

        pass
    else:
        # No what-ifs — just display current margin (already shown above)
        print(f"\n{'=' * 70}")
        print("NO WHAT-IF POSITIONS")
        print(f"{'=' * 70}")
        maint = margin_values.get("MaintMarginReq")
        nlv = margin_values.get("NetLiquidation")
        if maint is not None:
            print(f"  Current Maintenance Margin: ${maint:>14,.2f}")
        if nlv is not None and maint is not None:
            print(f"  Excess Liquidity:          ${nlv - maint:>14,.2f}")
        print(f"\n  Add positions to 'what_if_positions' in your YAML to simulate changes.")

    # Cleanup
    ib.disconnect()
    print(f"\nDone. Disconnected from TWS.")


if __name__ == "__main__":
    main()
