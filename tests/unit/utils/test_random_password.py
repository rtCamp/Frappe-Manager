import re

from frappe_manager.utils.helpers import random_password_generate

URLSAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def test_symbols_false_never_adds_punctuation():
    """A secret asked for without symbols (the postgres root password) is URL-safe, so nothing has to escape it."""
    for _ in range(200):
        assert URLSAFE.match(random_password_generate(password_length=24, symbols=False))


def test_symbols_true_can_add_punctuation():
    """symbols=True still mixes in punctuation, so the MariaDB passwords keep their wider alphabet."""
    generated = "".join(random_password_generate(password_length=24, symbols=True) for _ in range(50))
    assert set(generated) & set("!@%+?")
