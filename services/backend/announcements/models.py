from django.core.exceptions import ValidationError
from django.db import models


def announcement_compliance_fields():
    from common.compliance import ANNOUNCEMENT_CONTENT, ANNOUNCEMENT_TITLE
    return {'title': ANNOUNCEMENT_TITLE, 'content': ANNOUNCEMENT_CONTENT}


def check_announcement_field(name, value):
    from common.compliance import check_content
    if not value:
        return None
    return check_content(announcement_compliance_fields()[name], value)


class Announcement(models.Model):
    title = models.CharField(max_length=100, verbose_name='标题')
    content = models.TextField(blank=True, default='', verbose_name='内容')
    is_pinned = models.BooleanField(default=False, db_index=True, verbose_name='是否置顶')
    is_active = models.BooleanField(default=True, db_index=True, verbose_name='是否启用')
    sort_order = models.PositiveIntegerField(default=0, verbose_name='排序')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = '公告'
        verbose_name_plural = '公告'
        ordering = ['-is_pinned', 'sort_order', '-created_at']

    def clean(self):
        super().clean()
        from common.compliance import ComplianceUnavailable, ComplianceViolation
        errors = {}
        for name in announcement_compliance_fields():
            try:
                check_announcement_field(name, getattr(self, name))
            except (ComplianceViolation, ComplianceUnavailable) as exc:
                errors[name] = str(exc.detail)
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.title
