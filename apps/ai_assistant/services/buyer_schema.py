"""Validated read-only tool arguments. None means retain an existing constraint."""
from typing import Literal,Annotated
from pydantic import BaseModel, ConfigDict, Field

ShoppingQuestion = Literal['product', 'use_case', 'budget']


def _require_controls(schema):
    schema['required']=list(dict.fromkeys(schema.get('required',[])+['reference_indices','cheaper','exclude_previous','reset']))


class BuyerPlan(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True,str_strip_whitespace=True,json_schema_extra=_require_controls)
    intent: Literal['greeting', 'identity', 'general', 'appreciation', 'thanks', 'farewell', 'search', 'refine', 'compare', 'detail', 'feedback',
                    'top_rated', 'bestsellers', 'trending', 'featured', 'categories', 'order', 'clarify']
    query: str | None = Field(default=None, max_length=100)
    category: str | None = Field(default=None, max_length=100)
    brand: str | None = Field(default=None, max_length=100)
    color: str | None = Field(default=None, max_length=50)
    material: str | None = Field(default=None, max_length=50)
    min_price: str | None = Field(default=None, pattern=r'^\d{1,9}(\.\d{1,2})?$')
    max_price: str | None = Field(default=None, pattern=r'^\d{1,9}(\.\d{1,2})?$')
    currency: Literal['USD', 'PKR', 'SAR', 'AED', 'EUR', 'GBP'] | None = None
    sort: Literal['relevance', 'price_asc', 'price_desc', 'rating', 'sales'] = 'relevance'
    stock: Literal['in_stock', 'out_of_stock'] | None = None
    clarify_for: ShoppingQuestion | None = None
    use_case: str | None = Field(default=None, max_length=120)
    reference_indices: list[Annotated[int,Field(ge=1,le=4)]] = Field(default_factory=list, max_length=4)
    comparison_queries: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=2)
    cheaper: bool = False
    exclude_previous: bool = False
    reset: bool = False
    feature_question: str | None = Field(default=None, max_length=100)
    language: Literal['en', 'ur', 'roman_ur'] = 'en'
