import pytest
from pydantic import ValidationError

from bot.config import Settings


def test_bot_mode_default_and_normalization() -> None:
    assert Settings(bot_token="1:abc", _env_file=None).bot_mode == "ALL"
    assert Settings(bot_token="1:abc", bot_mode="only_inline", _env_file=None).bot_mode == "ONLY_INLINE"
    assert (
        Settings(bot_token="1:abc", bot_mode=" only_message ", _env_file=None).bot_mode
        == "ONLY_MESSAGE"
    )
    with pytest.raises(ValidationError):
        Settings(bot_token="1:abc", bot_mode="INVALID", _env_file=None)
