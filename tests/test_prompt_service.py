"""提示词版本：出过报告的版本锁定模板与模型参数（成绩单按版本归档，不能事后换内容）。"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import PromptVersion, Report, Stock
from app.schemas import PromptVersionCreate
from app.services.prompt_service import PromptService


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        yield s


def _payload(**kw) -> PromptVersionCreate:
    base = dict(version="v2.0", name="实验", template="分析 {symbol}\n{data_text}", model_name="deepseek-chat",
                temperature=0.2, top_p=1.0, max_tokens=4096, web_search=False, deep_think=True,
                status="draft", is_active=False)
    base.update(kw)
    return PromptVersionCreate(**base)


def _with_report(db, prompt: PromptVersion) -> None:
    st = Stock(code="600519", name="茅台")
    db.add(st)
    db.flush()
    db.add(Report(stock_id=st.id, prompt_version_id=prompt.id, status="completed", market_data_cutoff=datetime(2026, 1, 5)))
    db.commit()


def test_prompt_without_reports_is_freely_editable(db):
    svc = PromptService()
    p = svc.create_prompt(db, _payload())
    out = svc.update_prompt(db, p.id, _payload(template="全新模板 {symbol}", temperature=0.5, version="v2.0b"))
    assert out.template == "全新模板 {symbol}" and out.temperature == 0.5 and out.version == "v2.0b"


@pytest.mark.parametrize(
    "change",
    [
        {"template": "改过的模板 {symbol}"},
        {"model_name": "deepseek-reasoner"},
        {"temperature": 0.7},
        {"max_tokens": 1024},
        {"web_search": True},
        {"version": "v2.0-renamed"},
    ],
)
def test_prompt_with_reports_rejects_locked_changes(db, change):
    svc = PromptService()
    p = svc.create_prompt(db, _payload())
    _with_report(db, p)
    with pytest.raises(ValueError, match="复制为新版本"):
        svc.update_prompt(db, p.id, _payload(**change))
    db.refresh(p)
    assert p.template == "分析 {symbol}\n{data_text}" and p.version == "v2.0"


def test_prompt_with_reports_allows_name_status_active(db):
    svc = PromptService()
    p = svc.create_prompt(db, _payload())
    _with_report(db, p)
    out = svc.update_prompt(db, p.id, _payload(name="改名", status="active", is_active=True))
    assert (out.name, out.status, out.is_active) == ("改名", "active", True)


def test_textarea_whitespace_normalisation_is_not_a_template_change(db):
    """网页 textarea 吞开头换行、\\r\\n 变 \\n：不能因此被判成改模板，也不改写原文。"""
    svc = PromptService()
    original = "\r\n分析 {symbol}\r\n{data_text}\r\n"
    p = svc.create_prompt(db, _payload(template=original))
    _with_report(db, p)
    out = svc.update_prompt(db, p.id, _payload(template="分析 {symbol}\n{data_text}", name="只改名"))
    assert out.name == "只改名"
    assert out.template == original


def test_delete_prompt_with_reports_or_batches_refused(db):
    svc = PromptService()
    p = svc.create_prompt(db, _payload())
    _with_report(db, p)
    with pytest.raises(ValueError, match="已关联分析报告"):
        svc.delete_prompt(db, p.id)
    assert svc.report_counts(db) == {p.id: 1}


def test_factory_upgrade_skips_v1_that_already_has_reports(db):
    from app.services.prompt_templates import DEFAULT_PROMPT_TEMPLATE, _LEGACY_UNALIGNED_MARKERS

    legacy = "旧稿 " + " ".join(_LEGACY_UNALIGNED_MARKERS) + " {stock_code}"
    v1 = PromptVersion(version="v1.0.0", name="旧", template=legacy, model_name="m", status="active", is_active=True)
    db.add(v1)
    db.commit()
    _with_report(db, v1)
    PromptService().ensure_default_prompt(db)
    db.refresh(v1)
    assert v1.template == legacy
    v11 = db.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0"))
    assert v11 is not None and v11.template == DEFAULT_PROMPT_TEMPLATE


def test_status_must_be_known_value():
    with pytest.raises(ValueError):
        _payload(status="<img src=x onerror=alert(1)>")
