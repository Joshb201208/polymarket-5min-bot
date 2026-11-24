from stock_agent.ibkr import errors, mapping


def test_error_kinds():
    assert errors.error_kind(100) == "rate_limited"
    assert errors.error_kind(1100) == "network"
    assert errors.error_kind(135) == "not_found"
    assert errors.error_kind(104) == "conflict"
    assert errors.error_kind(201) == "rejected"


def test_mapping_reexports_the_same_objects():
    for name in errors.__all__:
        assert getattr(mapping, name) is getattr(errors, name)
