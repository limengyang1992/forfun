from datetime import datetime
from typing import Optional

from sqlalchemy import Column, Integer, String, DateTime, Text
from pydantic import BaseModel

from app.database import Base


# ─── SQLAlchemy ORM model ────────────────────────────────────────────────────

class VehicleRecord(Base):
    __tablename__ = "vehicle_records"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # ── 行驶证正页 fields ──────────────────────────────────────────────────
    plate_no = Column(String)            # 号牌号码
    vehicle_type = Column(String)        # 车辆类型
    owner = Column(String)               # 所有人
    address = Column(Text)               # 住址
    use_character = Column(String)       # 使用性质
    model = Column(String)               # 品牌型号
    vin = Column(String, index=True)     # 车辆识别代码
    engine_no = Column(String)           # 发动机号码
    register_date = Column(String)       # 注册日期
    issue_date = Column(String)          # 发证日期

    # ── 行驶证副页 fields ──────────────────────────────────────────────────
    seats = Column(String)               # 乘坐人数
    gross_weight = Column(String)        # 总质量
    curb_weight = Column(String)         # 整备质量
    rated_load = Column(String)          # 核定载质量
    dimensions = Column(String)          # 外廓尺寸
    inspection_expiry = Column(String)   # 检验有效期至
    towing_weight = Column(String)       # 准拖挂车总质量

    # ── 随车清单 vehicle info ──────────────────────────────────────────────
    vehicle_model = Column(String)       # 车辆型号 (01)
    brand = Column(String)               # 商标/厂牌 (02)
    vehicle_class = Column(String)       # 汽车分类 (03)
    emission_stage = Column(String)      # 排放阶段 (04)
    manufacturer = Column(String)        # 车辆制造商名称 (05)
    manufacturer_address = Column(Text)  # 生产厂地址 (06)
    vin_location = Column(String)        # 车型铭牌位置/识别方法 (07)

    # ── 随车清单 engine info ───────────────────────────────────────────────
    engine_model = Column(String)        # 发动机型号 (11)
    engine_manufacturer = Column(String) # 制造商名称 (12)
    engine_manufacturer_address = Column(Text)  # 生产厂地址 (13)
    engine_brand = Column(String)        # 厂牌 (14)
    engine_no_env = Column(String)       # 发动机编号 (15)
    engine_family = Column(String)       # 系族名称
    max_power = Column(String)           # 最大净功率/转速
    max_torque = Column(String)          # 最大净扭矩/转速
    fuel_supply_type = Column(String)    # 燃料供给系统类型

    # ── Supplementary fields ───────────────────────────────────────────────
    plate_color = Column(String)         # 车牌颜色 (user-provided or inferred)
    fuel_type = Column(String)           # 燃料类型 (inferred)
    vehicle_attribute = Column(String)   # 车辆属性
    phone = Column(String)               # 手机号 (user-provided)

    # ── Raw OCR texts (for debugging / re-extraction) ─────────────────────
    raw_ocr_text = Column(Text)


# ─── Pydantic schemas ─────────────────────────────────────────────────────────

class VehicleRecordSchema(BaseModel):
    # 行驶证正页
    plate_no: Optional[str] = None
    vehicle_type: Optional[str] = None
    owner: Optional[str] = None
    address: Optional[str] = None
    use_character: Optional[str] = None
    model: Optional[str] = None
    vin: Optional[str] = None
    engine_no: Optional[str] = None
    register_date: Optional[str] = None
    issue_date: Optional[str] = None

    # 行驶证副页
    seats: Optional[str] = None
    gross_weight: Optional[str] = None
    curb_weight: Optional[str] = None
    rated_load: Optional[str] = None
    dimensions: Optional[str] = None
    inspection_expiry: Optional[str] = None
    towing_weight: Optional[str] = None

    # 随车清单 vehicle
    vehicle_model: Optional[str] = None
    brand: Optional[str] = None
    vehicle_class: Optional[str] = None
    emission_stage: Optional[str] = None
    manufacturer: Optional[str] = None
    manufacturer_address: Optional[str] = None
    vin_location: Optional[str] = None

    # 随车清单 engine
    engine_model: Optional[str] = None
    engine_manufacturer: Optional[str] = None
    engine_manufacturer_address: Optional[str] = None
    engine_brand: Optional[str] = None
    engine_no_env: Optional[str] = None
    engine_family: Optional[str] = None
    max_power: Optional[str] = None
    max_torque: Optional[str] = None
    fuel_supply_type: Optional[str] = None

    # Supplementary
    plate_color: Optional[str] = None
    fuel_type: Optional[str] = None
    vehicle_attribute: Optional[str] = None
    phone: Optional[str] = None

    class Config:
        from_attributes = True


class VehicleRecordResponse(VehicleRecordSchema):
    id: int
    created_at: datetime

    class Config:
        from_attributes = True


class ParseResponse(BaseModel):
    success: bool
    record_id: Optional[int] = None
    data: Optional[VehicleRecordSchema] = None
    doc_types_detected: list[str] = []
    message: str = ""
