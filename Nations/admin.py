from django import forms
from django.contrib import admin

from .models import Match, MatchPlayer, Tournament, NationsChat, NationsPreferences

class MatchPlayerAdmin(admin.ModelAdmin):
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == 'notes':
            kwargs['widget'] = forms.Textarea()
        return super().formfield_for_dbfield(db_field, request, **kwargs)

admin.site.register(Match)
admin.site.register(MatchPlayer, MatchPlayerAdmin)
admin.site.register(Tournament)
admin.site.register(NationsChat)
admin.site.register(NationsPreferences)
