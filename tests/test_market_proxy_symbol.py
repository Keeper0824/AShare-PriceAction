from pa_rule_engine.data import _baostock_code, _qualified_symbol, secid


def test_explicit_exchange_is_preserved_for_ambiguous_csi_a500_code():
    qualified = _qualified_symbol("sh.000510", "000510")

    assert qualified == "sh000510"
    assert secid(qualified) == "1.000510"
    assert _baostock_code(qualified) == "sh.000510"


def test_unqualified_stock_code_keeps_existing_exchange_inference():
    qualified = _qualified_symbol("000510", "000510")

    assert qualified == "000510"
    assert secid(qualified) == "0.000510"
    assert _baostock_code(qualified) == "sz.000510"
