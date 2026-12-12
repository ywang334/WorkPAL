import pytest
from pydantic import ValidationError

from packages.contracts.requirements import CardBaseline, CardGenerate, EngineeringValue


def test_card_selection_is_explicit_and_unambiguous():
    assert CardGenerate(schema_version="1.0", current_information="启动与停机需求").baseline is None
    with pytest.raises(ValidationError):
        CardBaseline(kind="uploaded_card")
    with pytest.raises(ValidationError):
        CardGenerate(schema_version="1.0", operation="audit", current_information="不能混入新输入")


def test_engineering_numbers_and_estimates_cannot_masquerade_as_design():
    data = dict(name="响应时间", value=1.0, unit=None, evidence_status="estimate", evidence_ids=[])
    with pytest.raises(ValidationError):
        EngineeringValue(**data)
    data.update(
        unit="s",
        method="初步估算",
        assumptions="条件待确认",
        uncertainty="尚未验证",
        verification="项目试验",
    )
    assert EngineeringValue(**data).approved is False
    with pytest.raises(ValidationError):
        EngineeringValue(**data, approved=True)
    with pytest.raises(ValidationError):
        EngineeringValue(**{**data, "value": float("nan")})
    with pytest.raises(ValidationError):
        EngineeringValue(**data, extra_field="不能靠放宽模型处理错误")
