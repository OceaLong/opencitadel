from app.domain.evaluation.payload_diff import first_divergent_field


def test_first_divergent_field_handles_nested_arrays():
    expected = {"messages": [{"role": "system", "content": "a"}, {"role": "user", "content": "b"}]}
    actual = {"messages": [{"role": "system", "content": "a"}, {"role": "user", "content": "c"}]}
    assert first_divergent_field(expected, actual) == "/messages/1/content"


def test_first_divergent_field_is_none_for_equal_documents_regardless_of_key_order():
    assert first_divergent_field({"a": 1, "b": [1, (2, 3)]}, {"b": [1, [2, 3]], "a": 1}) is None


def test_first_divergent_field_reports_missing_keys_and_extra_items_in_key_order():
    assert first_divergent_field({"a": 1, "z": 2}, {"a": 1}) == "/z"
    assert first_divergent_field({"b": 1}, {"a": 1, "b": 1}) == "/a"
    assert first_divergent_field({"m": [1]}, {"m": [1, 2]}) == "/m/1"


def test_first_divergent_field_distinguishes_types_and_escapes_pointer_tokens():
    assert first_divergent_field({"x": 1}, {"x": True}) == "/x"
    assert first_divergent_field({"x": 1}, {"x": 1.5}) == "/x"
    assert first_divergent_field({"a/b": {"~k": 1}}, {"a/b": {"~k": 2}}) == "/a~1b/~0k"
    assert first_divergent_field([1], {"a": 1}) == ""
