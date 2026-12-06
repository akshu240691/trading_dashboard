import streamlit as st
import yfinance as yf
import pandas as pd
import altair as alt
from upcoming_strategies.helpers import plot_portfolio_value_chart, calculate_xirr_from_data
from upcoming_strategies.helpers import plot_adaptive_portfolio_chart
from upcoming_strategies.helpers import calculate_xirr_from_data_v2


# ============================================================================
# Helpers used by the optimizer (pure functions — no Streamlit calls here)
# ============================================================================

def _compute_metrics_for_config(df, dip_thresholds, amounts,
                                monthly_cap_min, monthly_cap_max):
    """Run the adaptive-dip backtest for one config and return (xirr, profit).

    Two phases:
      Phase 1 (dip-day buys): on days where price falls ≥ smallest threshold,
        invest the amount matching the deepest threshold reached, capped so the
        month's total never exceeds `monthly_cap_max`.
      Phase 2 (month-end top-up): if a month's total is below
        `monthly_cap_min`, top up the shortfall on the last trading day of
        that month at that day's close.

    Returns (xirr_pct, profit_rupees). Both are 0.0 when the config is invalid
    or produces no trades.

    `df` must have columns Date, Close, Change %.
    """
    rules = sorted(zip(dip_thresholds, amounts), key=lambda x: x[0])
    has_rules = bool(rules) and any(a > 0 for _, a in rules)
    has_floor = monthly_cap_min > 0
    if not has_rules and not has_floor:
        return 0.0, 0.0

    monthly_invested = {}
    tx_dates, tx_closes, tx_invests = [], [], []

    # ----- Phase 1: dip-day buys -----
    if has_rules:
        min_dip = rules[0][0]
        dip_days = (df[df["Change %"] <= -min_dip]
                    .copy()
                    .sort_values("Date")
                    .reset_index(drop=True))
        for _, row in dip_days.iterrows():
            fall = float(abs(row["Change %"]))
            date_value = row["Date"]
            if isinstance(date_value, pd.Series):
                date_value = date_value.iloc[0]
            month = pd.to_datetime(date_value).strftime("%Y-%m")
            already = monthly_invested.get(month, 0)

            base_invest = 0
            for pct, amt in rules:
                if fall >= pct:
                    base_invest = amt

            remaining = monthly_cap_max - already
            final_invest = min(base_invest, remaining) if remaining > 0 else 0
            if final_invest > 0:
                tx_dates.append(date_value)
                tx_closes.append(float(row["Close"]))
                tx_invests.append(float(final_invest))
                monthly_invested[month] = already + final_invest

    # ----- Phase 2: month-end top-ups -----
    if has_floor:
        df_local = df.copy()
        df_local["__month"] = pd.to_datetime(df_local["Date"]).dt.to_period("M").astype(str)
        last_dates = df_local.groupby("__month")["Date"].max()
        for month, last_date in last_dates.items():
            already = monthly_invested.get(month, 0)
            shortfall = monthly_cap_min - already
            if shortfall > 0:
                last_close = float(
                    df_local[df_local["Date"] == last_date]["Close"].iloc[0]
                )
                tx_dates.append(last_date)
                tx_closes.append(last_close)
                tx_invests.append(float(shortfall))
                monthly_invested[month] = monthly_cap_min

    if not tx_invests:
        return 0.0, 0.0

    inv = pd.Series(tx_invests, dtype=float)
    close = pd.Series(tx_closes, dtype=float)
    total_invested = float(inv.sum())
    if total_invested <= 0:
        return 0.0, 0.0
    total_units = float((inv / close).sum())
    current_price = float(df["Close"].iloc[-1])
    current_value = float(total_units * current_price)
    profit = current_value - total_invested

    tx = pd.DataFrame({"Date": tx_dates, "Investment": inv.values})
    try:
        xirr = calculate_xirr_from_data_v2(tx, current_value)
    except Exception:
        return 0.0, float(profit)
    if xirr is None or pd.isna(xirr):
        return 0.0, float(profit)
    return float(xirr), float(profit)


def _objective_score(xirr, profit, objective):
    """Convert (xirr, profit) into the scalar Optuna maximizes.

    'xirr'   → annualized return %
    'profit' → absolute rupees
    'both'   → product of clamped XIRR and profit-in-lakhs, balancing the two
    """
    if objective == "xirr":
        return xirr
    if objective == "profit":
        return profit
    # "both" — clamp negatives to 0 so a losing config can't win via two negatives
    return max(xirr, 0.0) * (max(profit, 0.0) / 100000.0)


def _optimize_config(df, dip_thresholds, n_trials, progress_callback=None,
                     monotonic=True, objective="both",
                     amount_max=25000, amount_step=500,
                     increment_max=5000,
                     cap_low=50000, cap_high=200000, cap_step=5000):
    """Bayesian search (Optuna) for the best per-bucket amounts + monthly caps.

    Searches a max-cap in `[cap_low, cap_high]` and a min-cap (floor) in
    `[cap_low, max_cap_sampled]` — the floor is never smaller than `cap_low`
    and never exceeds the sampled max.

    `objective`: 'xirr' | 'profit' | 'both' — what to maximize.

    Returns dict with keys: amounts, cap_min, cap_max, xirr, profit, score.
    """
    try:
        import optuna
    except ImportError as e:
        raise RuntimeError(
            "optuna is not installed. Run `pip install optuna` "
            "(it's now in requirements.txt)."
        ) from e

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    n = len(dip_thresholds)

    def objective_fn(trial):
        if monotonic:
            amounts = [trial.suggest_int("amt_0", 0, amount_max, step=amount_step)]
            for i in range(1, n):
                inc = trial.suggest_int(f"inc_{i}", 0, increment_max, step=amount_step)
                amounts.append(min(amounts[-1] + inc, amount_max))
        else:
            amounts = [
                trial.suggest_int(f"amt_{i}", 0, amount_max, step=amount_step)
                for i in range(n)
            ]
        cap_max = trial.suggest_int("cap_max", cap_low, cap_high, step=cap_step)
        cap_min = trial.suggest_int("cap_min", cap_low, cap_max, step=cap_step)
        xirr, profit = _compute_metrics_for_config(
            df, dip_thresholds, amounts, cap_min, cap_max
        )
        # Stash both metrics on the trial so the winner reports both.
        trial.set_user_attr("xirr", xirr)
        trial.set_user_attr("profit", profit)
        return _objective_score(xirr, profit, objective)

    callbacks = [progress_callback] if progress_callback else []
    study = optuna.create_study(direction="maximize")
    study.optimize(objective_fn, n_trials=n_trials, callbacks=callbacks)

    if monotonic:
        best_amounts = [study.best_params["amt_0"]]
        for i in range(1, n):
            best_amounts.append(
                min(best_amounts[-1] + study.best_params[f"inc_{i}"], amount_max)
            )
    else:
        best_amounts = [study.best_params[f"amt_{i}"] for i in range(n)]
    best_trial = study.best_trial
    return {
        "amounts": best_amounts,
        "cap_min": study.best_params["cap_min"],
        "cap_max": study.best_params["cap_max"],
        "xirr": float(best_trial.user_attrs.get("xirr", 0.0)),
        "profit": float(best_trial.user_attrs.get("profit", 0.0)),
        "score": float(study.best_value),
    }


def run():
    st.header("📊 NiftyBees Adaptive Dip-Buy Strategy")

    st.write("""
    This strategy allocates capital dynamically based on the magnitude of daily dips in NiftyBees,
     with larger declines triggering proportionally higher investments. A strict monthly cap of ₹50,000 
     ensures disciplined deployment and prevents over-allocation. This adaptive dip-buying approach can
      potentially offer better returns than a fixed single-day SIP by taking advantage of market volatility.
    """)

    # ----------------------------
    # Inputs
    # ----------------------------
    # Nifty 50 ticker options (Yahoo Finance symbols)
    nifty50_tickers = {
        "NIFTYBEES (Default)": "NIFTYBEES.NS",
        "Reliance Industries": "RELIANCE.NS",
        "HDFC Bank": "HDFCBANK.NS",
        "ICICI Bank": "ICICIBANK.NS",
        "Infosys": "INFY.NS",
        "TCS": "TCS.NS",
        "Hindustan Unilever": "HINDUNILVR.NS",
        "ITC": "ITC.NS",
        "Kotak Mahindra Bank": "KOTAKBANK.NS",
        "Axis Bank": "AXISBANK.NS",
        "Larsen & Toubro": "LT.NS",
        "SBI": "SBIN.NS",
        "Bharti Airtel": "BHARTIARTL.NS",
        "Bajaj Finance": "BAJFINANCE.NS",
        "Asian Paints": "ASIANPAINT.NS",
        "Maruti Suzuki": "MARUTI.NS",
        "HCL Technologies": "HCLTECH.NS",
        "Nestle India": "NESTLEIND.NS",
        "UltraTech Cement": "ULTRACEMCO.NS",
        "Sun Pharma": "SUNPHARMA.NS",
        "Titan": "TITAN.NS",
        "Power Grid": "POWERGRID.NS",
        "NTPC": "NTPC.NS",
        "JSW Steel": "JSWSTEEL.NS",
        "Coal India": "COALINDIA.NS",
        "Tata Motors": "TATAMOTORS.NS",
        "Tata Steel": "TATASTEEL.NS",
        "Adani Ports": "ADANIPORTS.NS",
        "BPCL": "BPCL.NS",
        "Tech Mahindra": "TECHM.NS",
        "Eicher Motors": "EICHERMOT.NS",
        "Wipro": "WIPRO.NS",
        "Grasim": "GRASIM.NS",
        "Britannia": "BRITANNIA.NS",
        "HDFC Life": "HDFCLIFE.NS",
        "Cipla": "CIPLA.NS",
        "Apollo Hospitals": "APOLLOHOSP.NS",
        "ONGC": "ONGC.NS",
        "IndusInd Bank": "INDUSINDBK.NS",
        "SBI Life": "SBILIFE.NS",
        "UPL": "UPL.NS",
        "Divi's Labs": "DIVISLAB.NS",
        "Tata Consumer": "TATACONSUM.NS",
        "Bajaj Auto": "BAJAJ-AUTO.NS",
        "Hindalco": "HINDALCO.NS",
        "Mahindra & Mahindra": "M&M.NS",
        "Dr. Reddy's": "DRREDDY.NS",
        "Adani Enterprises": "ADANIENT.NS",
        "Hero MotoCorp": "HEROMOTOCO.NS",
    }
    # Default values for the form — priority: applied (from optimizer) >
    # last-submitted (bt_inputs) > hardcoded defaults.
    if "applied_config" in st.session_state:
        default_rules = st.session_state["applied_config"]
        default_cap_min = int(st.session_state.get("applied_cap_min", 50000))
        default_cap_max = int(st.session_state.get("applied_cap_max", 200000))
    elif "bt_inputs" in st.session_state:
        default_rules = st.session_state["bt_inputs"]["rules_df"]
        default_cap_min = int(st.session_state["bt_inputs"]["monthly_cap_min"])
        default_cap_max = int(st.session_state["bt_inputs"]["monthly_cap_max"])
    else:
        default_rules = pd.DataFrame({
            "Dip % (≥)":      [0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 1.00],
            "Investment (₹)": [2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000, 10000],
        })
        default_cap_min = 50000
        default_cap_max = 200000

    with st.form("config"):
        selected_stock = st.selectbox(
            "Select Stock (Nifty 50):", list(nifty50_tickers.keys()), index=0
        )
        start_date = st.date_input("Start Date", pd.to_datetime("2023-01-01"))
        end_date = st.date_input("End Date", pd.to_datetime("today"))

        st.markdown("### 🧩 Investment Rules")
        st.caption("Edit amounts, add rows, or delete rows. Higher dip overrides lower.")
        rules_df = st.data_editor(
            default_rules,
            num_rows="dynamic",
            use_container_width=True,
            column_config={
                "Dip % (≥)": st.column_config.NumberColumn(
                    min_value=0.0, step=0.1, format="%.2f"
                ),
                "Investment (₹)": st.column_config.NumberColumn(
                    min_value=0, step=500
                ),
            },
        )

        st.markdown("### 💰 Monthly Investment Bounds")
        col_min, col_max = st.columns(2)
        with col_min:
            monthly_cap_min = st.number_input(
                "Minimum monthly investment (₹)",
                min_value=50000, max_value=200000,
                value=max(50000, min(200000, default_cap_min)),
                step=5000,
                help="If dip-day buys haven't reached this floor by month-end, "
                     "the strategy tops up on the last trading day of the month.",
            )
        with col_max:
            monthly_cap_max = st.number_input(
                "Maximum monthly investment (₹)",
                min_value=50000, max_value=200000,
                value=max(50000, min(200000, default_cap_max)),
                step=5000,
                help="Hard ceiling — the strategy will never deploy more than this in a single month.",
            )

        submitted = st.form_submit_button("Run backtest")

    if submitted:
        if monthly_cap_min > monthly_cap_max:
            st.error("Minimum monthly investment cannot be greater than the maximum.")
            return
        st.session_state["bt_inputs"] = {
            "selected_stock": selected_stock,
            "ticker": nifty50_tickers[selected_stock],
            "start_date": start_date,
            "end_date": end_date,
            "rules_df": rules_df.dropna().reset_index(drop=True),
            "monthly_cap_min": monthly_cap_min,
            "monthly_cap_max": monthly_cap_max,
        }
        # A fresh run invalidates any prior optimization result and applied state.
        st.session_state.pop("opt_result", None)
        st.session_state.pop("applied_config", None)
        st.session_state.pop("applied_cap_min", None)
        st.session_state.pop("applied_cap_max", None)

    bt = st.session_state.get("bt_inputs")
    if not bt:
        st.info("Configure rules above and click **Run backtest**.")
        return

    selected_stock = bt["selected_stock"]
    ticker = bt["ticker"]
    start_date = bt["start_date"]
    end_date = bt["end_date"]
    rules_df = bt["rules_df"]
    monthly_cap_min = bt["monthly_cap_min"]
    monthly_cap_max = bt["monthly_cap_max"]

    st.write(f"📈 Selected Stock: **{selected_stock}** ({ticker})")

    # ----------------------------
    # Fetch Data
    # ----------------------------
    df = yf.download(ticker, start=start_date, end=end_date)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if df.empty:
        st.warning("⚠️ No data found for this ticker and date range.")
        return

    df = df.reset_index()

    # ✅ Approximate 3 PM price as the midpoint between Open and Close
    df["Close"] = (df["Open"] + df["Close"]) / 2

    # Calculate % change using this adjusted price
    df["Change %"] = df["Close"].pct_change() * 100

    rules_df = rules_df.dropna()
    sorted_rules = sorted(
        [(float(r["Dip % (≥)"]), float(r["Investment (₹)"])) for _, r in rules_df.iterrows()],
        key=lambda x: x[0],
    )
    if not sorted_rules:
        st.warning("Add at least one rule.")
        return

    min_dip = sorted_rules[0][0]
    buy_days = df[df["Change %"] <= -min_dip].copy()
    if buy_days.empty:
        st.warning("No buy signals found in the given period.")
        return

    # ----------------------------
    # ✅ MONTHLY CAP LOGIC (configurable, min + max)
    # ----------------------------
    monthly_invested = {}
    investments = []

    buy_days = buy_days.sort_values("Date").reset_index(drop=True)
    buy_days["Month"] = buy_days["Date"].dt.to_period("M").astype(str)

    # Phase 1: dip-day buys, capped by monthly_cap_max
    for idx, row in buy_days.iterrows():
        fall = float(abs(row["Change %"]))
        date_value = row["Date"]
        if isinstance(date_value, pd.Series):
            date_value = date_value.iloc[0]
        month = pd.to_datetime(date_value).strftime("%Y-%m")
        already = monthly_invested.get(month, 0)

        base_invest = 0
        for pct, amt in sorted_rules:
            if fall >= pct:
                base_invest = amt

        remaining = monthly_cap_max - already
        final_invest = min(base_invest, remaining) if remaining > 0 else 0

        investments.append(final_invest)
        monthly_invested[month] = already + final_invest

    buy_days["Investment"] = investments

    # Phase 2: month-end top-ups to reach monthly_cap_min
    top_up_count = 0
    if monthly_cap_min > 0:
        df_month_col = pd.to_datetime(df["Date"]).dt.to_period("M").astype(str)
        df["Month"] = df_month_col
        last_dates = df.groupby("Month")["Date"].max()

        top_up_rows = []
        for month, last_date in last_dates.items():
            already = monthly_invested.get(month, 0)
            shortfall = monthly_cap_min - already
            if shortfall > 0:
                last_close = float(df.loc[df["Date"] == last_date, "Close"].iloc[0])
                row = {col: pd.NA for col in buy_days.columns}
                row["Date"] = last_date
                row["Close"] = last_close
                row["Change %"] = 0.0
                row["Investment"] = float(shortfall)
                row["Month"] = month
                top_up_rows.append(row)
                monthly_invested[month] = monthly_cap_min

        if top_up_rows:
            top_up_count = len(top_up_rows)
            top_up_df = pd.DataFrame(top_up_rows)[buy_days.columns]
            buy_days = pd.concat([buy_days, top_up_df], ignore_index=True)
            buy_days = buy_days.sort_values("Date").reset_index(drop=True)

    if top_up_count:
        st.caption(f"💡 {top_up_count} month-end top-up(s) added to reach the ₹{monthly_cap_min:,} monthly floor.")

    inv = buy_days["Investment"]
    if isinstance(inv, pd.DataFrame):
        inv = inv.iloc[:, 0]

    close = buy_days["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]

    buy_days["Units Bought"] = inv.astype(float) / close.astype(float)

    # ----------------------------
    # Portfolio Calculation
    # ----------------------------
    total_invested = float(buy_days["Investment"].sum())
    total_units = float(buy_days["Units Bought"].sum())
    current_price = float(df["Close"].iloc[-1])
    current_value = float(total_units * current_price)
    profit = current_value - total_invested
    profit_percent = (profit / total_invested) * 100 if total_invested > 0 else 0

    # ----------------------------
    # Monthly Summary
    # ----------------------------
    buy_days["Month"] = buy_days["Date"].dt.to_period("M").astype(str)
    monthly_investment = buy_days.groupby("Month")["Investment"].sum().reset_index()

    # ----------------------------
    # Display Section
    # ----------------------------


    transactions_df = buy_days[["Date", "Investment"]].copy()
    # st.write("Transaction DF sample:", transactions_df.head())
    # st.write("🧾 Debug: Transactions DF")
    # st.dataframe(transactions_df)
    #
    # st.write("💰 Current Value:", current_value)
    xirr = calculate_xirr_from_data_v2(transactions_df, current_value)

    # xirr = calculate_xirr_from_data_v2(transactions_df)
    st.subheader("💰 Portfolio Summary")
    col1, col2, col3, col4, col5 = st.columns([2, 2, 2, 2, 2])
    col1.metric("Total Invested", f"₹{total_invested:,.0f}")
    col2.metric("Current Value", f"₹{current_value:,.0f}")
    col3.metric("Profit / Loss", f"₹{profit:,.0f}")
    col4.metric("Return %", f"{profit_percent:.2f}%")
    if xirr is not None:
        col5.metric("XIRR (%)", f"{xirr:.2f}%")
    else:
        col5.metric("XIRR (%)", "N/A")

    st.markdown("### 📈 Monthly Investment Pattern")
    chart = (
        alt.Chart(monthly_investment)
        .mark_bar(color="#2196f3")
        .encode(x="Month", y="Investment")
        .properties(height=300)
    )
    st.altair_chart(chart, use_container_width=True)

    # ----------------------------
    # Portfolio Growth Over Time
    # ----------------------------
    portfolio_value = []
    total_units_so_far = 0
    total_invested_so_far = 0

    df["Date"] = pd.to_datetime(df["Date"]).dt.normalize()
    buy_days["Date"] = pd.to_datetime(buy_days["Date"]).dt.normalize()
    buy_dates = set(buy_days["Date"])

    for i in range(len(df)):
        date_raw = df.loc[i, "Date"]

        # Handle if it's a Series (e.g., multiple values with same index)
        if isinstance(date_raw, pd.Series):
            date_raw = date_raw.iloc[0]

        date_value = pd.to_datetime(date_raw)
        if isinstance(date_value, pd.Timestamp):
            date_value = date_value.normalize()
        if date_value in buy_dates:
            day_data = buy_days.loc[buy_days["Date"] == date_value]
            total_units_so_far += float(day_data["Units Bought"].sum())
            total_invested_so_far += float(day_data["Investment"].sum())

        value = total_units_so_far * float(df.loc[i, "Close"])
        portfolio_value.append({
            "Date": date_value,
            "Portfolio Value": value,
            "Invested": total_invested_so_far
        })

    portfolio_df = pd.DataFrame(portfolio_value)

    plot_adaptive_portfolio_chart(portfolio_df, buy_days)

    # ----------------------------
    # XIRR Calculation
    # ----------------------------
    # transactions = [
    #     {"Date": pd.to_datetime(idx), "CashFlow": -float(row["Investment"])}
    #     for idx, row in buy_days.iterrows()
    # ]
    # transactions.append({"Date": pd.to_datetime(df["Date"].iloc[-1]), "CashFlow": float(current_value)})
    # transactions_df = pd.DataFrame(transactions)
    #
    # xirr = calculate_xirr_from_data(transactions_df)
    # st.metric("📆 XIRR (Annualized Return)", f"{xirr:.2f}%")

    st.subheader("📅 Transaction Log")
    st.dataframe(
        buy_days[["Date", "Close", "Change %", "Investment", "Units Bought"]],
        use_container_width=True
    )

    # ----------------------------
    # 🔍 Optimization Section
    # ----------------------------
    st.divider()
    st.subheader("🔍 Find Best Configuration")
    st.caption(
        "Runs a Bayesian search (Optuna) to tune the rupee amounts plus the "
        "minimum and maximum monthly investment (both searched between ₹50,000 "
        "and ₹2,00,000) for maximum XIRR on this period. "
        "⚠️ The optimizer sees the same history you're scoring on, so the XIRR shown "
        "is optimistic — future performance will typically be lower (in-sample overfitting). "
        "We'll add an honest train/test split in step 2."
    )

    st.markdown("**Optimization settings**")

    objective_label = st.radio(
        "Optimize for",
        options=[
            "Both (balanced — XIRR × profit-in-lakhs)",
            "XIRR only (annualized return %)",
            "Profit only (absolute ₹)",
        ],
        index=0,
        horizontal=False,
        help=(
            "XIRR favours high returns even on tiny investments. "
            "Profit favours configs that deploy more capital. "
            "Both balances them — best for honest comparisons."
        ),
    )
    objective_map = {
        "Both (balanced — XIRR × profit-in-lakhs)": "both",
        "XIRR only (annualized return %)": "xirr",
        "Profit only (absolute ₹)": "profit",
    }
    chosen_objective = objective_map[objective_label]

    monotonic = st.checkbox(
        "Enforce monotonic rules (bigger dip ⇒ bigger or equal investment)",
        value=True,
        help=(
            "Matches the strategy's intent. Recommended ON — the optimizer can "
            "still tune amounts freely, but the table will never show a smaller "
            "investment at a deeper dip. Turn off to let the optimizer explore "
            "any combination, which may produce 'gaming the history' configs."
        ),
    )
    n_trials = st.slider("Optimization trials", min_value=30, max_value=300,
                         value=100, step=10,
                         help="More trials = better config, slower search.")
    run_opt = st.button("🔍 Find best configuration", key="run_opt_btn")

    if run_opt:
        thresholds = [float(r["Dip % (≥)"]) for _, r in rules_df.iterrows()]
        progress_bar = st.progress(0.0, text="Initializing search…")

        score_label = {"xirr": "XIRR", "profit": "Profit", "both": "Score"}[chosen_objective]

        def _progress_cb(study, trial):
            done = trial.number + 1
            best_so_far = study.best_value if study.best_value is not None else 0.0
            progress_bar.progress(
                min(done / n_trials, 1.0),
                text=f"Trial {done}/{n_trials} — best {score_label} so far: {best_so_far:.2f}",
            )

        try:
            result = _optimize_config(
                df, thresholds, n_trials=n_trials,
                progress_callback=_progress_cb,
                monotonic=monotonic,
                objective=chosen_objective,
            )
            progress_bar.empty()
            st.session_state["opt_result"] = {
                "thresholds": thresholds,
                "amounts": result["amounts"],
                "cap_min": result["cap_min"],
                "cap_max": result["cap_max"],
                "xirr": result["xirr"],
                "profit": result["profit"],
                "monotonic": monotonic,
                "objective": chosen_objective,
            }
        except RuntimeError as e:
            progress_bar.empty()
            st.error(str(e))

    opt = st.session_state.get("opt_result")
    if opt:
        objective_human = {
            "xirr": "XIRR only",
            "profit": "Profit only",
            "both": "Both (balanced)",
        }.get(opt.get("objective", "xirr"), "XIRR only")
        st.markdown(f"### 🏆 Best Configuration Found  ·  *optimized for {objective_human}*")
        current_xirr = float(xirr) if xirr is not None else 0.0
        current_profit = float(profit) if profit is not None else 0.0
        xirr_delta = opt["xirr"] - current_xirr
        profit_delta = opt["profit"] - current_profit

        c1, c2 = st.columns(2)
        c1.metric("Current XIRR", f"{current_xirr:.2f}%")
        c2.metric("Optimized XIRR", f"{opt['xirr']:.2f}%", delta=f"{xirr_delta:+.2f}%")

        c3, c4 = st.columns(2)
        c3.metric("Current Profit", f"₹{current_profit:,.0f}")
        c4.metric("Optimized Profit", f"₹{opt['profit']:,.0f}",
                  delta=f"₹{profit_delta:+,.0f}")

        opt_rules_df = pd.DataFrame({
            "Dip % (≥)": opt["thresholds"],
            "Investment (₹)": opt["amounts"],
        })
        c5, c6 = st.columns(2)
        c5.metric("Optimized Min Monthly", f"₹{opt['cap_min']:,}")
        c6.metric("Optimized Max Monthly", f"₹{opt['cap_max']:,}")
        st.dataframe(opt_rules_df, use_container_width=True)

        if opt.get("monotonic"):
            st.caption(
                "✅ Monotonicity enforced — amounts never decrease as dip grows, "
                "matching the strategy's intent."
            )
        else:
            st.caption(
                "ℹ️ Monotonicity OFF — amounts are picked independently per bucket, "
                "so the table may not increase with dip %. The strategy uses the "
                "amount at the highest matching threshold."
            )

        if st.button("Apply this config and re-run", key="apply_opt_btn"):
            new_inputs = dict(st.session_state["bt_inputs"])
            new_inputs["rules_df"] = opt_rules_df
            new_inputs["monthly_cap_min"] = int(opt["cap_min"])
            new_inputs["monthly_cap_max"] = int(opt["cap_max"])
            st.session_state["bt_inputs"] = new_inputs
            st.session_state["applied_config"] = opt_rules_df
            st.session_state["applied_cap_min"] = int(opt["cap_min"])
            st.session_state["applied_cap_max"] = int(opt["cap_max"])
            st.session_state.pop("opt_result", None)
            st.rerun()

