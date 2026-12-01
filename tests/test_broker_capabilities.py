from api.brokers.capabilities import capability_summary, worker_capability_result


def test_futu_supports_stock_auto_but_blocks_option_auto():
    assert worker_capability_result("futunn", "auto_trader")["supported"] is True
    result = worker_capability_result("futu", "qqq_0dte")
    assert result["supported"] is False
    assert {"option_chain", "option_quote", "option_greeks"}.issubset(set(result["missing"]))


def test_longbridge_supports_option_auto():
    assert capability_summary("longport")["option_auto_supported"] is True
    assert worker_capability_result("longbridge", "stock_options_swing")["supported"] is True
