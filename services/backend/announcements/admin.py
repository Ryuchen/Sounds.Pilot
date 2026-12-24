from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from unfold.admin import ModelAdmin

from common.compliance import (
    ANNOUNCEMENT_CONTENT, ANNOUNCEMENT_TITLE, ComplianceUnavailable, ComplianceViolation,
    check_content, record_content_receipt, store_actor_from_request,
)
from .models import Announcement


class AnnouncementChangelistForm(forms.ModelForm):
    """List-editable form exposes only the inline columns; surface content errors."""

    class Meta:
        model = Announcement
        fields = ()

    def add_error(self, field, error):
        if field is None and isinstance(error, ValidationError) and hasattr(error, 'error_dict'):
            field_errors = {}
            for name, messages in error.error_dict.items():
                if name in self.fields:
                    field_errors[name] = messages
                else:
                    super().add_error(None, messages)
            if field_errors:
                super().add_error(None, ValidationError(field_errors))
            return
        super().add_error(field, error)


@admin.register(Announcement)
class AnnouncementAdmin(ModelAdmin):
    list_display = ('id', 'title', 'is_pinned', 'is_active', 'sort_order', 'created_at')
    list_filter = ('is_pinned', 'is_active')
    search_fields = ('title', 'content')
    list_editable = ('is_pinned', 'is_active', 'sort_order')

    def get_changelist_form(self, request, **kwargs):
        return super().get_changelist_form(request, form=AnnouncementChangelistForm, **kwargs)

    def save_model(self, request, obj, form, change):
        results = []
        for name, field_name, value in (
            ('title', ANNOUNCEMENT_TITLE, obj.title),
            ('content', ANNOUNCEMENT_CONTENT, obj.content),
        ):
            if not value:
                continue
            try:
                result = check_content(field_name, value)
            except (ComplianceViolation, ComplianceUnavailable) as exc:
                raise ValidationError({name: str(exc.detail)}) from exc
            if result is not None:
                results.append((field_name, result))
        super().save_model(request, obj, form, change)
        actor_type, actor_id, actor_label = store_actor_from_request(request)
        for field_name, result in results:
            record_content_receipt(
                'announcement', obj.pk, field_name, result,
                actor_type=actor_type, actor_id=actor_id, actor_label=actor_label,
            )
