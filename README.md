# IBKR Margin What-If Analyzer

A simple script that connects to Interactive Brokers TradeWorkStation (TWS) and lets you define what-if positions in a YAML file to see how they impact your maintenance margin.

## What it does

- Reads your current account margin data from TWS
- For each what-if position, simulates adding it to your portfolio and reports the margin rate change (maintenance margin / NLV)
- Supports two position types: **stock transfers** and **protective puts**
- For stocks, calculates margin rate as if the asset were transferred into the account (NLV increases)
- For protective puts, shows how hedging reduces your margin requirement, along with the estimated premium cost

## Usage

```
pip install ib_insync pyyaml
python risk_nav.py example_portfolio.yaml
```

TWS must be running with the API enabled. See `example_portfolio.yaml` for the configuration format.

## Important: what-if positions are evaluated independently

Each what-if position is sent to TWS as a separate `whatIfOrder` call. TWS evaluates each one **independently against your current real portfolio** -- not cumulatively.

This means if you list:

```yaml
what_if_positions:
  - type: stock
    ticker: AAPL
    count: 400

  - type: stock
    ticker: MSFT
    count: 200
```

You get the margin impact of adding AAPL **alone**, and the margin impact of adding MSFT **alone**. You do **not** get the combined impact of adding both simultaneously.

This is a constraint of the TWS API, not of this script. TWS does not expose a way to simulate multiple hypothetical positions together in a single margin calculation via the API. For combined what-if analysis, use the Risk Navigator What-If feature in the TWS GUI.

## Requirements

- Python 3.8+
- `ib_insync`, `pyyaml`
- TWS or IB Gateway running with API connections enabled
- Works during US market hours (9:30 AM - 4:00 PM ET). Outside market hours, TWS may reject what-if simulations due to price collar restrictions.
