"""Offline options backtest harness (slice J), ready for the ORATS historical API.

Nothing here runs in the trading process or places orders. Modules:

- `orats_hist`: cached, metered ORATS `/datav2/hist/*` client (token from the
  environment, never logged or cached);
- `normalize`: ORATS rows -> typed per-contract quotes (put delta from the call
  delta on the row, IV percent vs decimal);
- `fills`: the fill model (ORATS leg-count spread fractions, quote admission, fees);
- `families`: wave 1 leg selection and exits, numbers from playbook_rules.md v1;
- `engine`: day-by-day simulation (signal at t, entry at t+1, daily exits,
  early assignment, expiry at intrinsic);
- `metrics`, `walkforward`: per-family statistics and the rolling 3y/1y split;
- `__main__`: `python -m stock_agent.options_backtest plan|pull|run`.
"""
