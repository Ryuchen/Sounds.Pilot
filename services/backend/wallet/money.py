"""Unit conversions shared by wallet accounting and offline cash evidence."""

# 1 yuan = 10 coins = 100 fen. The old ledger stored 10 units per coin.
COIN_HUNDREDTHS_PER_FEN = 10
COIN_HUNDREDTHS_PER_LEGACY_UNIT = 10
LEGACY_COIN_UNITS = 10
COIN_HUNDREDTHS = 100
COIN_UNIT_CHOICES = ((LEGACY_COIN_UNITS, '十分位'), (COIN_HUNDREDTHS, '百分位'))
LEGACY_AMOUNT_LIMIT = 2_147_483_647


def submitted_coin_units(value):
    if type(value) in (int, str) and str(value) in (str(LEGACY_COIN_UNITS), str(COIN_HUNDREDTHS)):
        return int(value)
    raise ValueError('店币金额单位无效，请重新载入钱包')


def convert_coin_units(amount, source_units, target_units):
    """Convert signed amounts exactly between the supported ledger units."""
    if (type(amount) is not int
            or source_units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or target_units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)):
        raise ValueError('店币金额或单位无效')
    converted, remainder = divmod(amount * target_units, source_units)
    if remainder:
        raise ValueError('当前账本无法准确记下这笔店币')
    return converted


def coin_amount_limit(units):
    return convert_coin_units(LEGACY_AMOUNT_LIMIT, LEGACY_COIN_UNITS, units)


def coin_cash_parts(amount, units):
    return split_coin_hundredths_at_fen(convert_coin_units(amount, units, COIN_HUNDREDTHS))


def legacy_coin_units_to_hundredths(units):
    return units * COIN_HUNDREDTHS_PER_LEGACY_UNIT


def split_coin_hundredths_at_fen(hundredths):
    """Return whole payable RMB fen and the unpayable coin hundredths."""
    if type(hundredths) is not int or hundredths < 0:
        raise ValueError('待兑换店币须为非负整数百分位')
    return divmod(hundredths, COIN_HUNDREDTHS_PER_FEN)
