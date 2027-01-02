"""Railway value objects with no service or framework dependencies."""
from dataclasses import dataclass, asdict


@dataclass
class Station:
    """车站信息"""
    name: str
    code: str
    pinyin: str
    short_pinyin: str
    city: str = ""


@dataclass
class TrainInfo:
    """车次信息"""
    train_no: str
    train_code: str
    start_station: str
    end_station: str
    from_station: str
    to_station: str
    from_station_code: str
    to_station_code: str
    start_time: str
    arrive_time: str
    duration: str
    can_buy: bool
    train_date: str

    # 各席别余票
    business_seat: str = "--"
    premier_first: str = "--"
    first_seat: str = "--"
    second_seat: str = "--"
    advanced_soft_sleeper: str = "--"
    soft_sleeper: str = "--"
    hard_sleeper: str = "--"
    soft_seat: str = "--"
    hard_seat: str = "--"
    no_seat: str = "--"
    first_sleeper: str = "--"
    second_sleeper: str = "--"

    is_support_card: bool = False
    remark: str = ""
    secret_str: str = ""

    def to_dict(self) -> dict:
        """转换为字典"""
        return asdict(self)
