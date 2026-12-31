"""Payment schemas"""
import re
from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator, model_validator

from app.enums import PaymentType

class InitiatePayment(BaseModel):
    course_id: Optional[int] = None
    path_id: Optional[int] = None
    payment_type: Optional[PaymentType] = None
    plan_id: Optional[int] = None          # SubscriptionPlan.id → creates Paystack sub
    discount_code: Optional[str] = None
    instructor_led: bool        = Field(False, description="Opt into instructor-led mode (adds instructor_led_fee)")
    callback_url:   Optional[str] = Field(None,  description="Paystack return URL; defaults to server config if not set")


class PaymentVerify(BaseModel):
    tx_ref: str


class DiscountCreate(BaseModel):
    code: str
    description: Optional[str] = None
    discount_type: str = "percentage"  # percentage | fixed
    value: float
    max_uses: Optional[int] = None
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None
    applies_to: str = "all"  # all | course | path | selected
    course_id: Optional[int] = None
    path_id: Optional[int] = None
    course_ids: List[int] = []   # several courses with one code
    path_ids: List[int] = []     # several paths with one code

    @field_validator("code")
    @classmethod
    def _code(cls, v):
        v = (v or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,50}", v):
            raise ValueError("Code must be 3-50 letters, numbers, - or _")
        return v

    @field_validator("discount_type")
    @classmethod
    def _type(cls, v):
        if v not in ("percentage", "fixed"):
            raise ValueError("discount_type must be percentage or fixed")
        return v

    @field_validator("applies_to")
    @classmethod
    def _applies(cls, v):
        if v not in ("all", "course", "path", "selected"):
            raise ValueError("applies_to must be all, course, path or selected")
        return v

    @model_validator(mode="after")
    def _rules(self):
        if not self.value or self.value <= 0:
            raise ValueError("Discount value must be greater than 0")
        if self.discount_type == "percentage" and self.value > 100:
            raise ValueError("A percentage discount cannot exceed 100")
        if self.max_uses is not None and self.max_uses < 1:
            raise ValueError("max_uses must be at least 1")
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("valid_until must be after valid_from")
        return self


class DiscountValidate(BaseModel):
    code: str
    course_id: Optional[int] = None
    path_id: Optional[int] = None


class DiscountValidateResponse(BaseModel):
    valid: bool
    discount_type: Optional[str] = None
    value: Optional[float] = None
    original_price: Optional[float] = None
    final_price: Optional[float] = None
    savings: Optional[float] = None
    message: str
