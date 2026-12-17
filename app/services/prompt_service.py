from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import BatchJob, PromptVersion, Report
from app.schemas import PromptVersionCreate
from app.services.prompt_templates import DEFAULT_PROMPT_TEMPLATE, is_factory_prompt_due_upgrade
from app.utils import PROMPT_PLACEHOLDERS, unknown_template_placeholders

# 已有报告的版本锁定这些字段：报告与成绩单按版本归档，改了模板就等于把两套提示词算成一个版本。
LOCKED_FIELDS: dict[str, str] = {
    "version": "版本号",
    "template": "模板",
    "model_name": "模型",
    "temperature": "temperature",
    "top_p": "top_p",
    "max_tokens": "max_tokens",
    "web_search": "web_search",
    "deep_think": "deep_think",
}


def _same_template(a: str | None, b: str | None) -> bool:
    """网页 textarea 会吞掉开头换行、把 \\r\\n 规范成 \\n；只差首尾空白与换行符不算改模板。"""
    norm = lambda t: (t or "").replace("\r\n", "\n").strip()  # noqa: E731
    return norm(a) == norm(b)


def _check_placeholders(template: str) -> None:
    """未知占位符会被替换成空串，笔误（如 ``{data_txt}``）等于不给模型数据还照样扣费：保存时就拦下。"""
    unknown = unknown_template_placeholders(template)
    if unknown:
        bad = "、".join("{" + n + "}" for n in unknown)
        allowed = "、".join("{" + n + "}" for n in PROMPT_PLACEHOLDERS)
        raise ValueError(f"模板里有不认识的占位符 {bad}（会被替换成空）；可用：{allowed}")


class PromptService:
    def list_prompts(self, db: Session) -> list[PromptVersion]:
        return list(db.scalars(select(PromptVersion).order_by(PromptVersion.created_at.desc())).all())

    def report_counts(self, db: Session) -> dict[int, int]:
        rows = db.execute(select(Report.prompt_version_id, func.count()).group_by(Report.prompt_version_id)).all()
        return {int(pid): int(n) for pid, n in rows}

    def report_count(self, db: Session, prompt_id: int) -> int:
        return int(db.scalar(select(func.count()).select_from(Report).where(Report.prompt_version_id == prompt_id)) or 0)

    def get_prompt(self, db: Session, prompt_id: int) -> PromptVersion | None:
        return db.get(PromptVersion, prompt_id)

    def create_prompt(self, db: Session, payload: PromptVersionCreate) -> PromptVersion:
        _check_placeholders(payload.template)
        prompt = PromptVersion(**payload.model_dump())
        if payload.is_active:
            self._deactivate_all(db)
        db.add(prompt)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise ValueError("提示词版本号已存在") from exc
        db.refresh(prompt)
        return prompt

    def update_prompt(self, db: Session, prompt_id: int, payload: PromptVersionCreate) -> PromptVersion:
        prompt = self.get_prompt(db, prompt_id)
        if prompt is None:
            raise ValueError("提示词版本不存在")
        values = payload.model_dump()
        n_reports = self.report_count(db, prompt_id)
        if n_reports:
            if _same_template(prompt.template, values["template"]):
                values["template"] = prompt.template
            changed = [label for field, label in LOCKED_FIELDS.items() if getattr(prompt, field) != values[field]]
            if changed:
                raise ValueError(
                    f"该版本已有 {n_reports} 份报告，{'、'.join(changed)} 不能再改（否则成绩单会把新旧提示词算成同一版本）；"
                    "请「复制为新版本」后修改"
                )
        # 只校验改过的模板：库里的老模板即便有怪占位符，也不能因此连改名都改不了
        if not _same_template(prompt.template, values["template"]):
            _check_placeholders(values["template"])
        if payload.is_active:
            self._deactivate_all(db)
        for key, value in values.items():
            setattr(prompt, key, value)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise ValueError("提示词版本号已存在") from exc
        db.refresh(prompt)
        return prompt

    def archive_prompt(self, db: Session, prompt_id: int) -> PromptVersion:
        prompt = self.get_prompt(db, prompt_id)
        if prompt is None:
            raise ValueError("提示词版本不存在")
        prompt.status = "archived"
        prompt.is_active = False
        db.commit()
        db.refresh(prompt)
        return prompt

    def delete_prompt(self, db: Session, prompt_id: int) -> None:
        prompt = self.get_prompt(db, prompt_id)
        if prompt is None:
            raise ValueError("提示词版本不存在")
        if prompt.is_active:
            raise ValueError("启用中的提示词不能删除，请先切换到其他版本")
        if self.report_count(db, prompt_id):
            raise ValueError("该提示词已关联分析报告，不能删除")
        if db.scalar(select(func.count()).select_from(BatchJob).where(BatchJob.prompt_version_id == prompt_id)):
            raise ValueError("该提示词已关联批量任务，不能删除")
        db.delete(prompt)
        db.commit()

    def ensure_default_prompt(self, db: Session) -> PromptVersion:
        existing = db.scalar(select(PromptVersion).where(PromptVersion.version == "v1.0.0"))
        if not existing:
            existing = PromptVersion(
                version="v1.0.0",
                name="默认数据约束对抗分析",
                template=DEFAULT_PROMPT_TEMPLATE,
                model_name="deepseek-v4-pro",
                temperature=0.1,
                top_p=1.0,
                max_tokens=128000,
                web_search=False,
                deep_think=True,
                status="active",
                is_active=True,
            )
            db.add(existing)
            db.commit()
            db.refresh(existing)
            return existing

        # 出厂旧稿就地换新只在还没出过报告时做；有报告就走下面「另建 v1.1.0」，不改已归档的版本。
        if is_factory_prompt_due_upgrade(existing.template or "") and not self.report_count(db, existing.id):
            existing.template = DEFAULT_PROMPT_TEMPLATE
            existing.web_search = False
            db.commit()
            db.refresh(existing)
            return existing

        if (existing.template or "") != DEFAULT_PROMPT_TEMPLATE:
            v11 = db.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0"))
            if v11 is None:
                v11 = PromptVersion(
                    version="v1.1.0",
                    name="结构化决策（无未来信息+信号契约）",
                    template=DEFAULT_PROMPT_TEMPLATE,
                    model_name="deepseek-v4-pro",
                    temperature=0.1,
                    top_p=1.0,
                    max_tokens=128000,
                    web_search=False,
                    deep_think=True,
                    status="draft",
                    is_active=False,
                )
                db.add(v11)
                db.commit()

        return existing

    def _deactivate_all(self, db: Session) -> None:
        for prompt in db.scalars(select(PromptVersion)).all():
            prompt.is_active = False
            if prompt.status == "active":
                prompt.status = "draft"
