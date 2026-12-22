from bot.utils.cooldown import CooldownLimiter


def test_cooldown_blocks_until_elapsed() -> None:
    limiter = CooldownLimiter(60)
    assert limiter.try_acquire(1) == 0
    wait = limiter.try_acquire(1)
    assert 1 <= wait <= 60
    # Different user is unaffected
    assert limiter.try_acquire(2) == 0


def test_cooldown_release_on_failure() -> None:
    limiter = CooldownLimiter(60)
    assert limiter.try_acquire(1) == 0
    assert limiter.try_acquire(1) > 0
    limiter.release(1)
    assert limiter.try_acquire(1) == 0


def test_cooldown_disabled_when_zero() -> None:
    limiter = CooldownLimiter(0)
    assert limiter.try_acquire(1) == 0
    assert limiter.try_acquire(1) == 0
