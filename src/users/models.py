from django.db import models, transaction
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin, UserManager
from phonenumber_field.modelfields import PhoneNumberField
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django.contrib.postgres.fields import ArrayField
from django.utils import timezone
from core.global_settings.config import COLOR_CHOICES, PaymentChoices
from users.validators import ImageValidator
import uuid
import random
from decimal import Decimal



class PermissionMixin(models.Model):
    is_superuser = models.BooleanField(
        _("superuser status"),
        default=False,
        help_text=_(
          "User has all permissions without explicitly assigning them."
        )
    )
    
    class Meta:
        abstract = True
    def has_perm(self, perm, obj=None):
        return self.is_active and self.is_superuser
    
    def has_perms(self, perm_list, obj=None):
        return self.is_active and self.is_superuser
    
    def has_module_perms(self, app_label):
        return self.is_active and self.is_superuser

def get_uuid():
    return uuid.uuid4().hex



def get_color():
    
    return random.choice(COLOR_CHOICES)[0]
    

class User(AbstractBaseUser, PermissionsMixin):
    class LanguageChoices(models.TextChoices):
        ENGLISH = "en-us", _("English")
        PERSIAN = "fa", _("Persian")

    class ThemeChoices(models.TextChoices):
        DARK  = "dark",  _("Dark")
        LIGHT = "light", _("Light")

    uuid = models.CharField(max_length=32, editable=False, null=False, blank=False, unique=True, default=get_uuid)
    username = models.CharField(_("username"), unique=True, max_length=32, 
        help_text=_("Required. 32 characters or fewer. Include numbers, letters and ./-/_ characters."),
    )
    # Required by Wagtail user forms (optional for our API)
    first_name = models.CharField(_("first name"), max_length=150, blank=True, default="")
    last_name = models.CharField(_("last name"), max_length=150, blank=True, default="")
    password = models.CharField(_("password"), max_length=128, blank=True, null=True)
    email = models.EmailField(_("email address"), max_length=255, null=True, blank=True, unique=True)
    email_verified = models.BooleanField(_("email verified"), default=False)
    phone_number = PhoneNumberField(_("phone number"), null=True, blank=True, unique=True)
    phone_number_verified = models.BooleanField(_("phone number verified"), default=False)
    theme = models.CharField(_("theme"), choices=ThemeChoices.choices, default=ThemeChoices.LIGHT, max_length=7)
    language = models.CharField(
        _("preferred language"), max_length=5,
        choices=LanguageChoices.choices, default=LanguageChoices.ENGLISH,
    )
    color = models.PositiveSmallIntegerField(_("color"), choices=COLOR_CHOICES, default=get_color)    
    birthdate = models.DateField(_("birth date"),null=True, blank=True)
    balance = models.DecimalField(max_digits=11, decimal_places=3, default=0)
    is_staff = models.BooleanField(
        _("staff status"),
        default=False,
        help_text=_("Designates whether the user can log into this admin site."),
    )
    deletion_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        db_index=True,
        help_text=_("Account deletion has been requested and is awaiting runtime convergence."),
    )
    is_active = models.BooleanField(
        _("active"),
        default=True,
        help_text=_(
            "Designates whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )
    date_joined = models.DateTimeField(_("date joined"), default=timezone.now)
    national_id = models.CharField(_("National Id"), max_length=11, blank=True, null=True)

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["email"]
    objects = UserManager()
    
    class Meta:
        ordering = ["username"]
        verbose_name = "user"
        verbose_name_plural = "users"



class AccountBalanceAdjustment(models.Model):
    """Auditable manual account-credit change performed by an administrator."""

    user = models.ForeignKey(
        "users.User",
        related_name="balance_adjustments",
        on_delete=models.CASCADE,
    )
    actor = models.ForeignKey(
        "users.User",
        related_name="balance_adjustments_performed",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    delta = models.DecimalField(max_digits=14, decimal_places=3)
    balance_before = models.DecimalField(max_digits=14, decimal_places=3)
    balance_after = models.DecimalField(max_digits=14, decimal_places=3)
    reason = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("user", "created_at"), name="user_balance_adj_time_idx"),
        ]

    def __str__(self):
        return f"Credit adjustment {self.delta} for user {self.user_id}"


class Receipt(models.Model):
    user = models.ForeignKey(User, verbose_name=_("User Receipt"),on_delete=models.CASCADE, related_name="receipts", related_query_name="receipt")
    amount = models.DecimalField(_("Amount"), max_digits=11, decimal_places=3)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(_("Payment Status"), max_length=10, choices=PaymentChoices.choices, default=PaymentChoices.NOT_PAYED)
    
    @classmethod
    def change_balance(cls, receipt):
        """Apply a receipt once, serialized with concurrent service debits."""
        with transaction.atomic():
            locked_receipt = (
                cls.objects.select_for_update().get(pk=receipt.pk)
                if receipt.pk
                else receipt
            )
            if locked_receipt.status == PaymentChoices.PAYED:
                receipt.status = locked_receipt.status
                return

            user = User.objects.select_for_update().get(pk=locked_receipt.user_id)
            # Locking the account row prevents a top-up from overwriting a
            # concurrent runtime debit.
            user.balance = (
                Decimal(str(user.balance or 0))
                + Decimal(str(locked_receipt.amount or 0))
            )
            user.save(update_fields=["balance"])
            try:
                from core.app_cache import invalidate_all_users_admin

                transaction.on_commit(invalidate_all_users_admin)
            except Exception:
                pass

            locked_receipt.status = PaymentChoices.PAYED
            if locked_receipt.pk:
                locked_receipt.save(update_fields=["status", "updated_at"])
            else:
                locked_receipt.save()
            receipt.status = PaymentChoices.PAYED
    

class Profile(models.Model):
    order = models.IntegerField(_("Order"), default=0)
    user = models.ForeignKey(User,verbose_name=_("User Profile"), on_delete=models.CASCADE)
    image = models.ImageField(upload_to="images",verbose_name=_("Profile Image"), validators=[ImageValidator(size_kb=2048, max_w=2560, max_h=1440)])
    created_at = models.DateTimeField(default=timezone.now)
    def clean(self):
        if self.pk is None:
            if Profile.objects.filter(user=self.user).count() >= 5:
                raise ValidationError(_("A user can have at most 5 profiles."))
            
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user}-{self.order}"


class Rule(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, verbose_name= _("user rule"), related_name="rule")
    rules = ArrayField(
        base_field=models.CharField(max_length=100),
        blank=True,
        default=list
    )
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(default=timezone.now)
    
    def __str__(self):
        return f"{self.user.username}"
    