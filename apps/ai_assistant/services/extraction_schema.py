"""Provider-independent, strict product observations and safe public errors."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError

class StrictSchema(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Observation(StrictSchema):
    value: str | None = Field(max_length=200)
    confidence: float = Field(ge=0, le=1)
    source: Literal['ocr', 'vlm', 'vlm_label', 'fusion', 'seller'] = 'vlm'


class CategoryProposal(StrictSchema):
    suggested_name: str | None = Field(max_length=100)
    existing_category_id: int | None
    confidence: float = Field(ge=0, le=1)


class ProductExtraction(StrictSchema):
    identification: Literal['single_product', 'multiple_products', 'unclear']
    product_name: Observation
    product_type: Observation
    brand: Observation
    model: Observation
    category: CategoryProposal
    color: Observation
    material: Observation = Field(default_factory=lambda: Observation(value=None, confidence=0.0))
    visible_features: list[str] = Field(max_length=30)
    visible_text: list[str] = Field(max_length=30)
    verify_label: Literal['brand', 'model'] | None = None
    short_description: str = Field(max_length=500)
    description: str = Field(max_length=10000)
    seo_title: str = Field(default='', max_length=70)
    seo_description: str = Field(default='', max_length=160)
    price: None
    compare_price: None
    cost_per_item: None
    stock_quantity: None
    sku: None
    barcode: None
    weight: None
    dimensions: None
    uncertain_fields: list[str] = Field(max_length=30)
    analysis_warnings: list[str] = Field(default_factory=list, max_length=10)
    description_guidance: str = Field(default='', max_length=500)
    ocr_result: dict = Field(default_factory=dict)
    vlm_result: dict = Field(default_factory=dict)


class VisionError(Exception):
    """Safe public error, without provider credentials or raw output."""


def validate_extraction(data):
    try:
        parsed = ProductExtraction.model_validate(data)
        for text in parsed.visible_features + parsed.visible_text + parsed.uncertain_fields:
            if not text.strip() or len(text) > 500:
                raise ValueError('Invalid observation length')
        if parsed.identification == 'single_product' and not (
            parsed.product_name.value and parsed.product_name.value.strip() and parsed.description.strip()
        ):
            raise ValueError('Empty identification')
        return parsed.model_dump()
    except (ValidationError, ValueError, TypeError) as exc:
        raise VisionError('The image analysis returned invalid details. Try another image or enter details manually.') from exc


