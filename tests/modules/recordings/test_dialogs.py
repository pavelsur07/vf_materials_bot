from datetime import datetime

import pytest

from vashfindir.modules.recordings.dialogs import format_moscow, format_size


def test_naive_utc_is_shown_in_moscow_time() -> None:
    assert format_moscow(datetime(2026, 12, 10, 9, 0)) == "10.12.2026 12:00"
    assert format_moscow(datetime(2026, 6, 30, 22, 30)) == "01.07.2026 01:30"


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 Б"),
        (5, "5 Б"),
        (1536, "1,5 КБ"),
        (350 * 1024**2, "350,0 МБ"),
        (3 * 1024**3, "3,0 ГБ"),
    ],
)
def test_size_is_human_readable(size: int, text: str) -> None:
    assert format_size(size) == text
