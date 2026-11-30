"""
Configuration de l'interface d'administration Django pour le module SaaS Organisations.

Permet aux superadministrateurs de :
- Consulter et modérer les organisations clientes (activer/désactiver les accès).
- Visualiser les membres affiliés et leurs rôles (RBAC).
- Auditer l'historique des invitations générées et leurs états de consommation.
"""

from django.contrib import admin
from apps.organizations.models import Organization, OrganizationMembership, Invitation


class OrganizationMembershipInline(admin.TabularInline):
    """Permet de visualiser et gérer les collaborateurs directement depuis la fiche organisation."""
    model = OrganizationMembership
    extra = 1


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    """Administration des tenants / organisations clientes."""
    list_display = ("name", "slug", "owner", "plan_name", "is_active", "subscription_ends_at", "days_left", "created_at")
    search_fields = ("name", "slug", "owner__username", "owner__email")
    list_filter = ("is_active", "created_at")
    prepopulated_fields = {"slug": ("name",)}
    inlines = [OrganizationMembershipInline]
    readonly_fields = ("days_left",)
    actions = ["add_30_days", "add_90_days", "add_365_days", "suspend", "reactivate"]

    @admin.display(description="Jours restants")
    def days_left(self, obj):
        days = obj.days_remaining
        return "illimité" if days is None else days

    def _extend(self, request, queryset, days):
        for org in queryset:
            org.activate_days(days)
        self.message_user(request, f"{queryset.count()} organisation(s) prolongée(s) de {days} jours.")

    @admin.action(description="Prolonger de 30 jours")
    def add_30_days(self, request, queryset):
        self._extend(request, queryset, 30)

    @admin.action(description="Prolonger de 90 jours")
    def add_90_days(self, request, queryset):
        self._extend(request, queryset, 90)

    @admin.action(description="Prolonger de 365 jours")
    def add_365_days(self, request, queryset):
        self._extend(request, queryset, 365)

    @admin.action(description="Suspendre l'accès")
    def suspend(self, request, queryset):
        queryset.update(is_active=False)

    @admin.action(description="Réactiver l'accès")
    def reactivate(self, request, queryset):
        queryset.update(is_active=True)


@admin.register(OrganizationMembership)
class OrganizationMembershipAdmin(admin.ModelAdmin):
    """Administration des rôles des membres au sein des organisations."""
    list_display = ("user", "organization", "role", "created_at")
    list_filter = ("role", "created_at")
    search_fields = ("user__username", "user__email", "organization__name")


@admin.register(Invitation)
class InvitationAdmin(admin.ModelAdmin):
    """Surveillance des invitations et des liens de définition de mot de passe."""
    list_display = ("organization", "role", "email", "phone", "is_used", "expires_at", "created_at")
    list_filter = ("role", "is_used", "created_at")
    search_fields = ("email", "phone", "token", "organization__name")
