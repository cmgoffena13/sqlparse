from src.parse.parse_utils import python_source_span


def _span_target() -> None:
    return None


def test_python_source_span_covers_the_function_body() -> None:
    line_start, line_end = python_source_span(_span_target)
    assert line_start == 4
    assert line_end == 5
