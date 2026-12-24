from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class RegistrationRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    company_name: str = Field(..., min_length=1, max_length=255)
    country: str = Field(..., min_length=1, max_length=100)
    contact_name: str = Field(..., min_length=1, max_length=255)
    work_email: EmailStr
    phone: str = Field(..., min_length=1, max_length=64)
    note: str = Field(default="", max_length=2000)


class RegistrationRequestOut(BaseModel):
    status: Literal["pending"] = "pending"
    message: str = "Registration request received. Our team will be in touch."
